"""Keep a domain result and its idempotency response in the same transaction."""
from collections.abc import Callable
from hashlib import sha256
import json
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb


class IdempotencyInFlight(Exception):
    """A request with this key is still running."""


class IdempotencyMismatch(Exception):
    """The key was previously used for a different request."""


def execute(
    conn: Connection, *, user_id: UUID, tenant_id: UUID | None, endpoint: str, key: str,
    body: dict, status: int, operation: Callable[[], dict],
    cache_when: Callable[[dict], bool] | None = None,
) -> dict:
    scope = json.dumps([str(user_id), str(tenant_id) if tenant_id is not None else None, endpoint, key])
    body_hash = sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    with conn.transaction():
        lock, = conn.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (scope,)
        ).fetchone()
        if not lock:
            raise IdempotencyInFlight

        row = conn.execute(
            """
            SELECT request_hash, status, response_body FROM idempotency_keys
            WHERE user_id = %s AND tenant_id IS NOT DISTINCT FROM %s AND endpoint = %s AND key = %s
            """,
            (user_id, tenant_id, endpoint, key),
        ).fetchone()
        if row is not None:
            previous_hash, previous_status, response = row
            if previous_hash != body_hash:
                raise IdempotencyMismatch
            if previous_status == "pending":
                raise IdempotencyInFlight
            return response

        response = operation()
        if cache_when is not None and not cache_when(response):
            return response
        conn.execute(
            """
            INSERT INTO idempotency_keys
                (user_id, tenant_id, endpoint, key, request_hash, status, response_status, response_body)
            VALUES (%s, %s, %s, %s, %s, 'completed', %s, %s)
            """,
            (user_id, tenant_id, endpoint, key, body_hash, status, Jsonb(response)),
        )
        return response
