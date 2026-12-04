"""Scheduled, bounded outbox cleanup under its own database login."""
import argparse
import logging
import os

import psycopg

from ventureos.platform.observability import configure_logging, log_event

logger = logging.getLogger("ventureos.platform.retention")
FUNCTION = "public.app_prune_outbox(integer)"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check the database role and function grant without pruning.")
    parser.add_argument("--batch-size", type=int, default=100, help="Maximum events to inspect per transaction (1–1000).")
    parser.add_argument("--max-batches", type=int, default=20, help="Maximum transactions per run.")
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 1000 or args.max_batches < 1:
        parser.error("batch size must be 1–1000 and max batches must be positive")

    configure_logging()
    dsn = os.environ.get("VENTUREOS_MAINTENANCE_DSN")
    if not dsn:
        parser.error("set VENTUREOS_MAINTENANCE_DSN to the outbox_maintenance database credential")

    batches = examined = events = jobs = markers = 0
    try:
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
            if conn.info.user != "outbox_maintenance":
                parser.error("the retention connection must use the outbox_maintenance role")
            if args.check:
                allowed, = conn.execute("SELECT has_function_privilege(%s, 'EXECUTE')", (FUNCTION,)).fetchone()
                if not allowed:
                    parser.error("the retention function is not executable by outbox_maintenance")
                log_event(logger, "outbox.retention_check", outcome="ready")
                return
            for _ in range(args.max_batches):
                scanned, removed_events, removed_jobs, removed_markers = conn.execute(
                    "SELECT * FROM public.app_prune_outbox(%s)", (args.batch_size,)
                ).fetchone()
                batches += 1
                examined += scanned
                events += removed_events
                jobs += removed_jobs
                markers += removed_markers
                if scanned < args.batch_size or not removed_jobs:
                    break
    except psycopg.Error as exc:
        log_event(logger, "outbox.retention_failed", level=logging.ERROR, exception_type=type(exc).__name__,
                  committed_batches=batches, events_removed=events, jobs_removed=jobs, markers_removed=markers)
        raise SystemExit(1) from None
    log_event(logger, "outbox.retention", outcome="completed", batches=batches, events_examined=examined,
              events_removed=events, jobs_removed=jobs, markers_removed=markers)


if __name__ == "__main__":
    main()
