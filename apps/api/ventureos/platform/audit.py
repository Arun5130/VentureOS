"""Append audit records in the caller's transaction."""
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.platform.observability import trace_id


def record(
    conn: Connection, user_id: UUID, tenant_id: UUID | None, actor_kind: str, action: str,
    entity_type: str, entity_id: UUID, *, payload: dict[str, object] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_log
            (id, tenant_id, actor_user_id, actor_kind, action, entity_type, entity_id, payload, trace_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (uuid7(), tenant_id, user_id, actor_kind, action, entity_type, entity_id, Jsonb(payload or {}), trace_id.get()),
    )
