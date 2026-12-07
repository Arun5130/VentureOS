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


def _digest(body: dict) -> str:
    return sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def replay(
    conn: Connection, *, user_id: UUID, tenant_id: UUID | None, endpoint: str, key: str, body: dict,
) -> dict | None:
    row = conn.execute(
        """
        SELECT request_hash, status, response_body FROM idempotency_keys
        WHERE user_id = %s AND tenant_id IS NOT DISTINCT FROM %s AND endpoint = %s AND key = %s
        """,
        (user_id, tenant_id, endpoint, key),
    ).fetchone()
    if row is None:
        return None
    previous_hash, previous_status, response = row
    if previous_hash != _digest(body):
        raise IdempotencyMismatch
    if previous_status == "pending":
        raise IdempotencyInFlight
    return response


def execute(
    conn: Connection, *, user_id: UUID, tenant_id: UUID | None, endpoint: str, key: str,
    body: dict, status: int | Callable[[dict], int], operation: Callable[[], dict],
    cache_when: Callable[[dict], bool] | None = None,
) -> dict:
    scope = json.dumps([str(user_id), str(tenant_id) if tenant_id is not None else None, endpoint, key])

    with conn.transaction():
        lock, = conn.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (scope,)
        ).fetchone()
        if not lock:
            raise IdempotencyInFlight

        previous = replay(conn, user_id=user_id, tenant_id=tenant_id, endpoint=endpoint, key=key, body=body)
        if previous is not None:
            return previous

        response = operation()
        if cache_when is not None and not cache_when(response):
            return response
        response_status = status(response) if callable(status) else status
        conn.execute(
            """
            INSERT INTO idempotency_keys
                (user_id, tenant_id, endpoint, key, request_hash, status, response_status, response_body)
            VALUES (%s, %s, %s, %s, %s, 'completed', %s, %s)
            """,
            (user_id, tenant_id, endpoint, key, _digest(body), response_status, Jsonb(response)),
        )
        return response
