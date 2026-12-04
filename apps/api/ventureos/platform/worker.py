"""Run the PostgreSQL dispatcher and consumer loop as app_worker."""
from collections.abc import Callable
from contextlib import closing
import logging
import os
import signal
from threading import Event as StopEvent
from time import monotonic
from uuid import UUID

import psycopg
from prometheus_client import start_http_server
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.platform import outbox
from ventureos.platform.metrics import WorkerMetrics
from ventureos.platform.observability import configure_logging, log_event

logger = logging.getLogger(__name__)


def prepare_verification_notification(event: outbox.Event) -> outbox.Effect:
    user_id = UUID(event.payload["user_id"])
    status = event.payload["status"]
    reason = event.payload["reason"]
    if event.tenant_id is None or status not in ("approved", "rejected") or not isinstance(reason, str):
        raise ValueError("Invalid verification notification")
    payload = {"request_id": str(event.aggregate_id), "status": status, "reason": reason}

    def save(conn: psycopg.Connection) -> None:
        conn.execute(
            """
            INSERT INTO notifications (id, tenant_id, user_id, kind, payload)
            VALUES (%s, %s, %s, 'verification.decided', %s)
            """,
            (uuid7(), event.tenant_id, user_id, Jsonb(payload)),
        )

    return save


SUBSCRIPTIONS: outbox.Subscriptions = {
    ("verification.decided", 1): {"verification_notification": prepare_verification_notification},
}


def run(
    dsn: str, stop: StopEvent, *, metrics: WorkerMetrics | None = None,
    subscriptions: outbox.Subscriptions = SUBSCRIPTIONS,
    sweep: Callable[[psycopg.Connection], None] | None = None,
) -> None:
    worker_id = str(uuid7())
    with psycopg.connect(dsn, autocommit=True) as work, psycopg.connect(dsn, autocommit=True) as listener:
        if work.info.user != "app_worker":
            raise RuntimeError("The outbox connection must use app_worker")
        listener.execute("LISTEN ventureos_outbox")
        next_sample = 0.0
        next_sweep = 0.0
        while not stop.is_set():
            if sweep is not None and monotonic() >= next_sweep:
                sweep(work)
                next_sweep = monotonic() + 5
            outbox.reclaim_stale(work, metrics=metrics)
            count = outbox.dispatch(work, subscriptions)
            if metrics is not None:
                metrics.dispatched.inc(count)
                if monotonic() >= next_sample:
                    outbox.sample_backlog(work, metrics)
                    next_sample = monotonic() + 15
            for _ in range(100):
                if stop.is_set() or not outbox.run_one(work, subscriptions, worker_id, metrics=metrics):
                    break
            else:
                continue
            if count < 100 and not stop.is_set():
                with closing(listener.notifies(timeout=1, stop_after=1)) as notifications:
                    next(notifications, None)


def main(
    *, subscriptions: outbox.Subscriptions = SUBSCRIPTIONS,
    sweep: Callable[[psycopg.Connection], None] | None = None,
) -> None:
    configure_logging()
    stop = StopEvent()

    def request_stop(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    metrics = WorkerMetrics()
    try:
        server, thread = start_http_server(
            int(os.environ.get("VENTUREOS_WORKER_METRICS_PORT", "9101")),
            addr=os.environ.get("VENTUREOS_WORKER_METRICS_HOST", "127.0.0.1"),
            registry=metrics.registry,
        )
        try:
            run(os.environ["VENTUREOS_WORKER_DSN"], stop, metrics=metrics, subscriptions=subscriptions, sweep=sweep)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    except Exception as exc:
        log_event(logger, "outbox.worker_failed", level=logging.ERROR, exception_type=type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
