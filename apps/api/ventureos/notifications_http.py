"""List and acknowledge the active tenant's in-app notifications."""
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query
from psycopg import Connection
from psycopg.rows import dict_row
from pydantic import BaseModel

from ventureos.identity.http import ActivePrincipal, AdminDB, TenantDB
from ventureos.identity.service import set_identity_context
from ventureos.identity.sessions import MembershipRequired, Principal
from ventureos.identity.verification_http import PlatformAdmin
from ventureos.platform import idempotency

router = APIRouter(tags=["notifications"])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


class NotificationNotFound(Exception):
    """The notification is unavailable in the current tenant."""


class Notification(BaseModel):
    id: UUID
    kind: str
    payload: dict
    read_at: datetime | None
    created_at: datetime


@router.get("/notifications", response_model=list[Notification])
def list_notifications(
    actor: ActivePrincipal, conn: TenantDB, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    if actor.tenant_id is None:
        raise MembershipRequired
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        set_identity_context(conn, actor.user_id, actor.tenant_id)
        return cursor.execute("""
            SELECT id, kind, payload, read_at, created_at FROM notifications
            ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
        """, (limit, offset)).fetchall()


@router.post("/notifications/{notification_id}/read", response_model=Notification)
def mark_read(notification_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    if actor.tenant_id is None:
        raise MembershipRequired
    return _mark_read(notification_id, actor, conn, key, endpoint="/notifications")


def _mark_read(notification_id: UUID, actor: Principal, conn: Connection, key: str, *, endpoint: str) -> dict:
    with conn.transaction():
        set_identity_context(conn, actor.user_id, actor.tenant_id)

        def read() -> dict:
            with conn.cursor(row_factory=dict_row) as cursor:
                notification = cursor.execute("""
                    UPDATE notifications SET read_at = coalesce(read_at, statement_timestamp())
                    WHERE id = %s AND user_id = %s AND tenant_id IS NOT DISTINCT FROM %s
                    RETURNING id, kind, payload, read_at, created_at
                """, (notification_id, actor.user_id, actor.tenant_id)).fetchone()
            if notification is None:
                raise NotificationNotFound
            return Notification.model_validate(notification).model_dump(mode="json")

        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=actor.tenant_id, endpoint=f"POST {endpoint}/{notification_id}/read",
            key=key, body={}, status=200, operation=read,
        )


@router.get("/admin/notifications", response_model=list[Notification])
def list_admin_notifications(
    actor: PlatformAdmin, conn: AdminDB, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT id, kind, payload, read_at, created_at FROM notifications
            WHERE tenant_id IS NULL AND user_id = %s
            ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
        """, (actor.user_id, limit, offset)).fetchall()


@router.post("/admin/notifications/{notification_id}/read", response_model=Notification)
def mark_admin_read(notification_id: UUID, actor: PlatformAdmin, conn: AdminDB, key: IdempotencyKey) -> dict:
    return _mark_read(notification_id, actor, conn, key, endpoint="/admin/notifications")
