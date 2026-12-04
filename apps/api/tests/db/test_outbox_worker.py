import json
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic, sleep

import pytest
from prometheus_client import generate_latest
from psycopg.pq import TransactionStatus
from uuid6 import uuid7

from conftest import set_context
from test_auth_http import AUTH, PASSWORD, auth_header, register
from ventureos.platform import outbox, worker
from ventureos.platform.metrics import WorkerMetrics

SUBMIT = "/api/supplier/verification-request"
APPROVAL = {"status": "approved", "reason": "Supplier records confirmed."}


def create_decision(browser, connect_as):
    _, supplier = register(browser)
    principal = supplier.json()
    supplier_headers = auth_header(supplier)
    assert browser.post(SUBMIT, headers=supplier_headers).status_code == 422

    key = str(uuid7())
    headers = {**supplier_headers, "Idempotency-Key": key}
    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=principal["user_id"], tenant_id=principal["tenant_id"])
        scope = json.dumps([principal["user_id"], principal["tenant_id"], "/supplier/verification-request", key])
        tenant.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (scope,))
        in_flight = browser.post(SUBMIT, headers=headers)
        assert in_flight.status_code == 409
        assert in_flight.json()["error"]["code"] == "IDEMPOTENCY_IN_FLIGHT"

    request = browser.post(SUBMIT, headers=headers)
    assert request.status_code == 201
    assert browser.post(SUBMIT, headers=headers).json() == request.json()
    assert browser.post(SUBMIT, headers={**headers, "Idempotency-Key": str(uuid7())}).status_code == 409

    review = f"/api/admin/verification-requests/{request.json()['id']}/decide"
    assert browser.get(review, headers=supplier_headers).status_code == 403
    email, reviewer = register(browser)
    auth = connect_as("app_auth")
    auth.execute("UPDATE users SET is_platform_admin = true WHERE id = %s", (reviewer.json()["user_id"],))
    admin = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD, "platform_admin": True})
    assert admin.status_code == 200
    assert browser.get(review, headers=auth_header(admin)).json() == request.json()

    trace = str(uuid7())
    admin_headers = {**auth_header(admin), "Idempotency-Key": str(uuid7()), "X-Trace-Id": trace}
    decision = browser.post(review, headers=admin_headers, json=APPROVAL)
    assert decision.status_code == 200
    assert browser.post(review, headers=admin_headers, json=APPROVAL).json() == decision.json()
    mismatch = browser.post(review, headers=admin_headers, json={**APPROVAL, "status": "rejected"})
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "IDEMPOTENCY_MISMATCH"
    assert browser.post(review, headers={**admin_headers, "Idempotency-Key": str(uuid7())}, json=APPROVAL).status_code == 409
    return principal, decision.json(), trace


def test_worker_recovers_crashed_claim_and_replays_once(browser, connect_as, role_dsn, caplog):
    principal, decision, trace = create_decision(browser, connect_as)
    reader = connect_as("app_admin")
    event_id, event_trace = reader.execute(
        "SELECT id, headers ->> 'trace_id' FROM outbox_events WHERE aggregate_id = %s", (decision["id"],)
    ).fetchone()
    assert event_trace == trace
    assert reader.execute(
        "SELECT trace_id FROM audit_log WHERE entity_id = %s AND action = 'verification.decided'", (decision["id"],)
    ).fetchone() == (trace,)
    assert reader.execute("""
        SELECT has_function_privilege('app_tenant',
            'app_enqueue_verification_result(uuid, uuid, uuid, uuid, text, text)', 'EXECUTE')
    """).fetchone() == (False,)

    script = """
import os
import psycopg
from ventureos.platform import outbox, worker
with psycopg.connect(os.environ["VENTUREOS_WORKER_DSN"], autocommit=True) as conn:
    outbox.dispatch(conn, worker.SUBSCRIPTIONS)
    job = outbox.claim(conn, worker.SUBSCRIPTIONS, "crashed-worker")
    if job is None:
        raise SystemExit(1)
    os._exit(23)
"""
    dsn = role_dsn("app_worker")
    exited = subprocess.run(
        [sys.executable, "-c", script], env={**os.environ, "VENTUREOS_WORKER_DSN": dsn}, timeout=10, check=False
    )
    assert exited.returncode == 23
    job_id, status, attempts = reader.execute(
        "SELECT id, status, attempts FROM outbox_jobs WHERE event_id = %s", (event_id,)
    ).fetchone()
    assert (status, attempts) == ("running", 1)
    assert reader.execute("SELECT 1 FROM processed_events WHERE event_id = %s", (event_id,)).fetchone() is None

    reader.execute("UPDATE outbox_jobs SET locked_at = now() - interval '11 minutes' WHERE id = %s", (job_id,))
    stop = Event()
    metrics = WorkerMetrics()
    caplog.set_level(logging.INFO, logger="ventureos.platform.outbox")
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(worker.run, dsn, stop, metrics=metrics)
        try:
            deadline = monotonic() + 5
            while reader.execute("SELECT status FROM outbox_jobs WHERE id = %s", (job_id,)).fetchone() != ("succeeded",):
                if running.done():
                    running.result()
                assert monotonic() < deadline
                sleep(0.02)
        finally:
            stop.set()
        running.result(timeout=5)

    entries = [json.loads(record.message) for record in caplog.records if record.name == "ventureos.platform.outbox"]
    assert {entry["outcome"] for entry in entries if entry["trace_id"] == trace} == {"reclaimed", "succeeded"}
    samples = generate_latest(metrics.registry).decode()
    assert 'ventureos_outbox_job_outcomes_total{consumer="verification_notification",outcome="succeeded"} 1.0' in samples
    assert 'ventureos_outbox_backlog{state="pending"}' in samples

    # An admin replay is permitted by the documented job grants.
    reader.execute("UPDATE outbox_jobs SET status = 'pending' WHERE id = %s", (job_id,))
    conn = connect_as("app_worker")
    assert outbox.run_one(conn, worker.SUBSCRIPTIONS, "replay-worker")
    assert reader.execute("SELECT status, attempts FROM outbox_jobs WHERE id = %s", (job_id,)).fetchone() == ("succeeded", 3)
    assert reader.execute(
        "SELECT count(*) FROM processed_events WHERE event_id = %s", (event_id,)
    ).fetchone() == (1,)

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=principal["user_id"], tenant_id=principal["tenant_id"])
        notices = tenant.execute("SELECT kind, payload FROM notifications").fetchall()
    assert notices == [("verification.decided", {"request_id": decision["id"], **APPROVAL})]


def test_stale_claim_cannot_finalize_after_reclaim(connect_as):
    conn = connect_as("app_worker")
    admin = connect_as("app_admin")
    make_test_event(conn, "test.lease")
    subscriptions = {("test.lease", 1): {"lease_check": lambda event: lambda db: None}}
    assert outbox.dispatch(conn, subscriptions) == 1
    stale = outbox.claim(conn, subscriptions, "first")
    admin.execute("UPDATE outbox_jobs SET locked_at = now() - interval '11 minutes' WHERE id = %s", (stale.id,))
    outbox.reclaim_stale(conn)
    fresh = outbox.claim(conn, subscriptions, "second")
    assert fresh.attempt == stale.attempt + 1
    assert not outbox.finalize(conn, stale, lambda db: pytest.fail("stale lease applied its effect"))
    assert outbox.finalize(conn, fresh, lambda db: None)


def make_test_event(conn, event_type, version=1):
    event_id = uuid7()
    conn.execute(
        """
        INSERT INTO outbox_events (id, aggregate_type, aggregate_id, event_type, event_version, payload)
        VALUES (%s, 'test', %s, %s, %s, '{}'::jsonb)
        """,
        (event_id, event_id, event_type, version),
    )
    return event_id


def test_failed_effect_rolls_back_and_job_reaches_dead_letter(connect_as):
    conn = connect_as("app_worker")
    reader = connect_as("app_admin")
    event_id = make_test_event(conn, "test.failed-effect")
    unknown_event = make_test_event(conn, "test.failed-effect", version=2)
    notification_id = uuid7()

    def prepare(_event):
        assert conn.info.transaction_status == TransactionStatus.IDLE

        def save(db):
            db.execute("INSERT INTO notifications (id, kind) VALUES (%s, 'test.failure')", (notification_id,))
            raise RuntimeError("details should stay out of the job record")

        return save

    subscriptions = {("test.failed-effect", 1): {"failing_consumer": prepare, "other_consumer": lambda _: lambda db: None}}
    assert outbox.dispatch(conn, subscriptions) == 1
    assert reader.execute("SELECT dispatched_at FROM outbox_events WHERE id = %s", (unknown_event,)).fetchone() == (None,)
    jobs = dict(reader.execute("SELECT consumer_name, id FROM outbox_jobs WHERE event_id = %s", (event_id,)))
    assert set(jobs) == {"failing_consumer", "other_consumer"}
    failing = {("test.failed-effect", 1): {"failing_consumer": prepare}}
    job_id = jobs["failing_consumer"]
    for number in range(1, 6):
        assert outbox.run_one(conn, failing, "worker-retry")
        state = reader.execute(
            """
            SELECT attempts, status, last_error, available_at > now(), dead_lettered_at IS NOT NULL
            FROM outbox_jobs WHERE id = %s
            """,
            (job_id,),
        ).fetchone()
        assert state == (number, "pending" if number < 5 else "dead", "RuntimeError", True, number == 5)
        assert not outbox.run_one(conn, failing, "worker-retry")
        reader.execute("UPDATE outbox_jobs SET available_at = now() WHERE id = %s", (job_id,))
    assert reader.execute("SELECT 1 FROM notifications WHERE id = %s", (notification_id,)).fetchone() is None
    assert reader.execute("SELECT 1 FROM processed_events WHERE event_id = %s", (event_id,)).fetchone() is None


def test_outbox_wakeup_follows_commit(connect_as):
    writer, listener = connect_as("app_worker"), connect_as("app_worker")
    listener.execute("LISTEN ventureos_outbox")
    with writer.transaction():
        make_test_event(writer, "test.wakeup")
        with closing(listener.notifies(timeout=0.05, stop_after=1)) as pending:
            assert next(pending, None) is None
    with closing(listener.notifies(timeout=1, stop_after=1)) as pending:
        assert next(pending).channel == "ventureos_outbox"
