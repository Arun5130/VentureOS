from datetime import timedelta
import json
import os
import subprocess
import sys

import pytest
from psycopg import errors
from uuid6 import uuid7

FUNCTION = "public.app_prune_outbox(integer)"


def seed(conn, *jobs, dispatched=True):
    event_id = uuid7()
    conn.execute(
        """
        INSERT INTO outbox_events
            (id, aggregate_type, aggregate_id, event_type, payload, occurred_at, dispatched_at)
        VALUES (%s, 'test', %s, 'retention.test', '{}'::jsonb,
            now() - interval '200 days', CASE WHEN %s THEN now() ELSE NULL END)
        """,
        (event_id, event_id, dispatched),
    )
    for consumer, status, age_days in jobs:
        age = timedelta(days=age_days) if age_days is not None else None
        conn.execute(
            """
            INSERT INTO outbox_jobs (id, event_id, consumer_name, status, completed_at, dead_lettered_at)
            VALUES (%s, %s, %s, %s,
                CASE WHEN %s = 'succeeded' THEN now() - %s::interval END,
                CASE WHEN %s = 'dead' THEN now() - %s::interval END)
            """,
            (uuid7(), event_id, consumer, status, status, age, status, age),
        )
        if status == "succeeded":
            conn.execute(
                "INSERT INTO processed_events (event_id, consumer_name) VALUES (%s, %s)", (event_id, consumer)
            )
    return event_id


def prune(conn, limit=100):
    return conn.execute("SELECT * FROM public.app_prune_outbox(%s)", (limit,)).fetchone()


def test_retention_respects_job_windows_and_keeps_recoverable_events(connect_as):
    migrator = connect_as()
    maintenance = connect_as("outbox_maintenance")
    expired_success = seed(migrator, ("old", "succeeded", 31))
    expired_dead = seed(migrator, ("old", "dead", 91))
    mixed = seed(migrator, ("old", "succeeded", 31), ("recent", "dead", 89))
    pending = seed(migrator, ("old", "succeeded", 31), ("queued", "pending", None))
    running = seed(migrator, ("running", "running", None))
    recent = seed(migrator, ("recent", "succeeded", 29))
    missing_timestamp = seed(migrator, ("missing", "succeeded", None))
    undispatched = seed(migrator, ("unpublished", "succeeded", 31), dispatched=False)
    no_jobs = seed(migrator)

    assert prune(maintenance, 2) == (2, 2, 2, 1)
    assert prune(maintenance) == (2, 0, 2, 0)
    assert prune(maintenance) == (0, 0, 0, 0)
    tracked = [expired_success, expired_dead, mixed, pending, running, recent, missing_timestamp, undispatched, no_jobs]
    assert set(migrator.execute("SELECT id FROM outbox_events WHERE id = ANY(%s)", (tracked,))) == {
        (event_id,) for event_id in tracked[2:]
    }
    assert migrator.execute(
        "SELECT consumer_name FROM outbox_jobs WHERE event_id = %s", (pending,)
    ).fetchall() == [("queued",)]
    assert migrator.execute(
        "SELECT consumer_name FROM processed_events WHERE event_id = %s", (mixed,)
    ).fetchall() == [("old",)]

    migrator.execute(
        "UPDATE outbox_jobs SET dead_lettered_at = now() - interval '91 days' WHERE event_id = %s", (mixed,)
    )
    assert prune(maintenance) == (1, 1, 1, 1)
    assert migrator.execute("SELECT 1 FROM processed_events WHERE event_id = %s", (mixed,)).fetchone() is None


def test_retention_skips_a_job_an_admin_is_requeueing(connect_as):
    migrator = connect_as()
    admin = connect_as("app_admin")
    maintenance = connect_as("outbox_maintenance")
    maintenance.execute("SET statement_timeout = '2s'")
    event_id = seed(migrator, ("retry", "dead", 91))
    with admin.transaction():
        admin.execute(
            "UPDATE outbox_jobs SET status = 'pending', dead_lettered_at = NULL WHERE event_id = %s", (event_id,)
        )
        assert prune(maintenance) == (1, 0, 0, 0)
    assert prune(maintenance) == (0, 0, 0, 0)
    assert admin.execute("SELECT status FROM outbox_jobs WHERE event_id = %s", (event_id,)).fetchone() == ("pending",)


def test_only_maintenance_login_can_execute_prune_without_table_privileges(connect_as):
    migrator = connect_as()
    for role in ("app_auth", "app_tenant", "app_admin", "app_worker"):
        assert migrator.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, FUNCTION)
        ).fetchone() == (False,)
        assert migrator.execute(
            "SELECT has_table_privilege(%s, 'outbox_events', 'DELETE')", (role,)
        ).fetchone() == (False,)

    assert migrator.execute(
        "SELECT rolcanlogin, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'outbox_retention_owner'"
    ).fetchone() == (False, False, False)
    assert migrator.execute(
        "SELECT pg_has_role('outbox_maintenance', 'outbox_retention_owner', 'MEMBER')"
    ).fetchone() == (False,)

    maintenance = connect_as("outbox_maintenance")
    with pytest.raises(errors.InsufficientPrivilege):
        maintenance.execute("DELETE FROM outbox_events WHERE false")
    with pytest.raises(errors.InvalidParameterValue):
        prune(maintenance, 1001)


def test_retention_command_check_and_bounded_cleanup(connect_as, role_dsn):
    migrator = connect_as()
    event_id = seed(migrator, ("old", "succeeded", 31))
    env = {**os.environ, "VENTUREOS_MAINTENANCE_DSN": role_dsn("outbox_maintenance")}
    command = [sys.executable, "-m", "ventureos.platform.retention"]
    check = subprocess.run([*command, "--check"], env=env, capture_output=True, text=True, timeout=10, check=True)
    assert json.loads(check.stderr)["outcome"] == "ready"
    assert migrator.execute("SELECT 1 FROM outbox_events WHERE id = %s", (event_id,)).fetchone() == (1,)

    run = subprocess.run(
        [*command, "--batch-size", "1", "--max-batches", "1"],
        env=env, capture_output=True, text=True, timeout=10, check=True,
    )
    result = json.loads(run.stderr)
    assert (result["batches"], result["events_removed"], result["jobs_removed"], result["markers_removed"]) == (
        1, 1, 1, 1,
    )
    assert migrator.execute("SELECT 1 FROM outbox_events WHERE id = %s", (event_id,)).fetchone() is None
