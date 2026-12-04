"""Structured logs and request trace context."""
from contextvars import ContextVar
from datetime import UTC, datetime
import json
import logging
from uuid import UUID

trace_id: ContextVar[str | None] = ContextVar("trace_id", default=None)


def parse_trace_id(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def configure_logging() -> None:
    logger = logging.getLogger("ventureos")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def log_event(logger: logging.Logger, event: str, *, level: int = logging.INFO, **fields: object) -> None:
    if logger.isEnabledFor(level):
        entry = {
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": logging.getLevelName(level),
            "event": event,
            **fields,
        }
        logger.log(level, json.dumps(entry, separators=(",", ":")))
