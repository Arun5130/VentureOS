"""Transactional dispatcher, job leases, and database finalization."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
import logging
from time import perf_counter, time
from uuid import UUID

from psycopg import Connection
from uuid6 import uuid7

from ventureos.platform.metrics import WorkerMetrics
from ventureos.platform.observability import log_event, parse_trace_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    id: UUID
    aggregate_id: UUID
    tenant_id: UUID | None
    payload: dict
    trace_id: str | None = None


@dataclass(frozen=True)
class Claim:
    id: UUID
    event: Event
    contract: tuple[str, int]
    consumer: str
    attempt: int
    worker_id: str


Effect = Callable[[Connection], None]
Prepare = Callable[[Event], Effect]
Subscriptions = Mapping[tuple[str, int], Mapping[str, Prepare]]


def dispatch(conn: Connection, subscriptions: Subscriptions, *, limit: int = 100) -> int:
    """Fan out subscribed events. Keep unknown versions undispatched."""
    contracts = [contract for contract, consumers in subscriptions.items() if consumers]
    if not contracts:
        return 0
    types, versions = zip(*contracts)
    with conn.transaction():
        events = conn.execute(
            """
            SELECT id, event_type, event_version FROM outbox_events
            WHERE dispatched_at IS NULL
              AND (event_type, event_version) IN (SELECT * FROM unnest(%s::text[], %s::integer[]))
            ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED
            """,
            (list(types), list(versions), limit),
        ).fetchall()
        for event_id, event_type, version in events:
            for consumer in subscriptions[event_type, version]:
                conn.execute(
                    """
                    INSERT INTO outbox_jobs (id, event_id, consumer_name)
                    VALUES (%s, %s, %s) ON CONFLICT (event_id, consumer_name) DO NOTHING
                    """,
                    (uuid7(), event_id, consumer),
                )
            conn.execute(
                """
                UPDATE outbox_events SET dispatched_at = clock_timestamp(),
                    dispatch_attempts = dispatch_attempts + 1, last_error = NULL
                WHERE id = %s
                """,
                (event_id,),
            )
    return len(events)


def claim(conn: Connection, subscriptions: Subscriptions, worker_id: str) -> Claim | None:
    bindings = [(kind, version, name) for (kind, version), consumers in subscriptions.items() for name in consumers]
    if not bindings:
        return None
    types, versions, consumers = zip(*bindings)
    with conn.transaction():
        row = conn.execute(
            """
            WITH next_job AS (
                SELECT j.id, e.id AS event_id, e.aggregate_id, e.tenant_id, e.payload, e.event_type, e.event_version,
                    e.headers ->> 'trace_id' AS trace_id
                FROM outbox_jobs j JOIN outbox_events e ON e.id = j.event_id
                WHERE j.status = 'pending' AND j.available_at <= now() AND j.attempts < j.max_attempts
                  AND (e.event_type, e.event_version, j.consumer_name) IN (
                      SELECT * FROM unnest(%s::text[], %s::integer[], %s::text[])
                  )
                ORDER BY j.available_at, j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
            )
            UPDATE outbox_jobs j SET status = 'running', locked_by = %s, locked_at = clock_timestamp(),
                started_at = clock_timestamp(), attempts = attempts + 1
            FROM next_job n WHERE j.id = n.id
            RETURNING j.id, n.event_id, n.aggregate_id, n.tenant_id, n.payload, n.event_type, n.event_version,
                j.consumer_name, j.attempts, n.trace_id
            """,
            (list(types), list(versions), list(consumers), worker_id),
        ).fetchone()
    if row is None:
        return None
    job_id, event_id, aggregate_id, tenant_id, payload, event_type, version, consumer, attempt, event_trace = row
    return Claim(job_id, Event(event_id, aggregate_id, tenant_id, payload, parse_trace_id(event_trace)), (event_type, version),
                 consumer, attempt, worker_id)


def finalize(conn: Connection, job: Claim, apply: Effect) -> bool:
    with conn.transaction():
        active = conn.execute(
            """
            SELECT 1 FROM outbox_jobs WHERE id = %s AND status = 'running'
              AND attempts = %s AND locked_by = %s FOR UPDATE
            """,
            (job.id, job.attempt, job.worker_id),
        ).fetchone()
        if active is None:
            return False

        inserted = conn.execute(
            """
            INSERT INTO processed_events (consumer_name, event_id) VALUES (%s, %s)
            ON CONFLICT (consumer_name, event_id) DO NOTHING
            """,
            (job.consumer, job.event.id),
        ).rowcount
        if inserted:
            apply(conn)
        conn.execute(
            """
            UPDATE outbox_jobs SET status = 'succeeded', completed_at = clock_timestamp(),
                locked_by = NULL, locked_at = NULL, last_error = NULL WHERE id = %s
            """,
            (job.id,),
        )
    return True


def record_failure(conn: Connection, job: Claim, error_code: str) -> str:
    delay = timedelta(minutes=2 ** min(job.attempt, 20))
    with conn.transaction():
        row = conn.execute(
            """
            UPDATE outbox_jobs SET
                status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'pending' END,
                available_at = clock_timestamp() + %s, locked_by = NULL, locked_at = NULL, last_error = %s,
                dead_lettered_at = CASE WHEN attempts >= max_attempts THEN clock_timestamp() ELSE NULL END
            WHERE id = %s AND status = 'running' AND attempts = %s AND locked_by = %s
            RETURNING status
            """,
            (delay, error_code, job.id, job.attempt, job.worker_id),
        ).fetchone()
    if row is None:
        return "lost_lease"
    return "dead" if row[0] == "dead" else "retry"


def reclaim_stale(conn: Connection, *, limit: int = 100, metrics: WorkerMetrics | None = None) -> None:
    with conn.transaction():
        jobs = conn.execute(
            """
            WITH stale AS (
                SELECT j.id, e.headers ->> 'trace_id' AS trace_id
                FROM outbox_jobs j JOIN outbox_events e ON e.id = j.event_id
                WHERE j.status = 'running' AND j.locked_at < now() - interval '10 minutes'
                ORDER BY j.locked_at, j.id LIMIT %s FOR UPDATE OF j SKIP LOCKED
            )
            UPDATE outbox_jobs j SET
                status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'pending' END,
                available_at = clock_timestamp(), locked_by = NULL, locked_at = NULL, last_error = 'lease_expired',
                dead_lettered_at = CASE WHEN attempts >= max_attempts THEN clock_timestamp() ELSE NULL END
            FROM stale WHERE j.id = stale.id
            RETURNING j.id, j.event_id, j.consumer_name, j.attempts, j.status, stale.trace_id
            """,
            (limit,),
        ).fetchall()
    for job_id, event_id, consumer, attempts, status, event_trace in jobs:
        outcome = "dead" if status == "dead" else "reclaimed"
        if metrics is not None:
            metrics.jobs.labels(consumer, outcome).inc()
        log_event(
            logger, "outbox.job", level=logging.WARNING, trace_id=parse_trace_id(event_trace),
            job_id=str(job_id), event_id=str(event_id), consumer=consumer, attempt=attempts,
            outcome=outcome, reason="lease_expired",
        )


def run_one(
    conn: Connection, subscriptions: Subscriptions, worker_id: str, *, metrics: WorkerMetrics | None = None,
) -> bool:
    job = claim(conn, subscriptions, worker_id)
    if job is None:
        return False
    started_at = perf_counter()
    error_code = None
    try:
        # Preparation (including future provider I/O) runs after the claim commits.
        effect = subscriptions[job.contract][job.consumer](job.event)
        outcome = "succeeded" if finalize(conn, job, effect) else "lost_lease"
    except Exception as exc:
        # Exception messages can contain provider data. Record only a class name.
        error_code = type(exc).__name__
        outcome = record_failure(conn, job, error_code)
    elapsed = perf_counter() - started_at
    if metrics is not None:
        metrics.jobs.labels(job.consumer, outcome).inc()
        metrics.duration.labels(job.consumer).observe(elapsed)
    log_event(
        logger, "outbox.job", level=logging.INFO if outcome == "succeeded" else logging.WARNING,
        trace_id=job.event.trace_id, job_id=str(job.id), event_id=str(job.event.id), consumer=job.consumer,
        attempt=job.attempt, outcome=outcome, duration_ms=round(elapsed * 1000, 3),
        **({"exception_type": error_code} if error_code else {}),
    )
    return True


def sample_backlog(conn: Connection, metrics: WorkerMetrics) -> None:
    rows = conn.execute("""
        SELECT 'undispatched', count(*) FROM outbox_events WHERE dispatched_at IS NULL
        UNION ALL
        SELECT status, count(*) FROM outbox_jobs WHERE status IN ('pending', 'running', 'dead') GROUP BY status
    """).fetchall()
    metrics.publish_backlog(dict(rows), time())
