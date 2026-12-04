"""Supplier verification operations under the tenant and admin database roles."""
from uuid import UUID

from psycopg import Connection, errors
from psycopg.rows import dict_row
from uuid6 import uuid7

from ventureos.identity.sessions import MembershipRequired
from ventureos.identity.service import audit_identity
from ventureos.platform.observability import trace_id


class VerificationNotFound(Exception):
    """The verification request does not exist."""


class VerificationConflict(Exception):
    """The request already has a pending submission or a decision."""


def submit(conn: Connection, tenant_id: UUID, user_id: UUID) -> dict:
    if conn.execute("SELECT 1 FROM tenants WHERE id = %s AND can_supply", (tenant_id,)).fetchone() is None:
        raise MembershipRequired
    try:
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                INSERT INTO verification_requests (id, supplier_tenant_id, requested_by)
                VALUES (%s, %s, %s) RETURNING *
                """,
                (uuid7(), tenant_id, user_id),
            )
            request = cursor.fetchone()
    except errors.UniqueViolation as exc:
        if exc.diag.constraint_name == "uq_verification_pending":
            raise VerificationConflict from exc
        raise
    audit_identity(conn, user_id, tenant_id, "verification.requested", "verification_request", request["id"])
    return request


def get_request(conn: Connection, request_id: UUID) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SELECT * FROM verification_requests WHERE id = %s", (request_id,))
        request = cursor.fetchone()
    if request is None:
        raise VerificationNotFound
    return request


def decide(conn: Connection, request_id: UUID, reviewer_id: UUID, status: str, reason: str) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            UPDATE verification_requests SET status = %s, reviewed_by = %s, reason = %s, reviewed_at = clock_timestamp()
            WHERE id = %s AND status = 'pending'
            RETURNING *
            """,
            (status, reviewer_id, reason, request_id),
        )
        request = cursor.fetchone()
    if request is None:
        get_request(conn, request_id)
        raise VerificationConflict

    audit_identity(conn, reviewer_id, request["supplier_tenant_id"], "verification.decided",
                   "verification_request", request_id, payload={"status": status, "reason": reason})
    conn.execute("SELECT set_config('app.trace_id', %s, true)", (trace_id.get() or "",))
    conn.execute(
        "SELECT app_enqueue_verification_result(%s, %s, %s, %s, %s, %s)",
        (uuid7(), request_id, request["supplier_tenant_id"], request["requested_by"], status, reason),
    )
    return request
