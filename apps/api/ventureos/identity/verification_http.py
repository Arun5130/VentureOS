"""HTTP entry points for supplier verification."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, StringConstraints

from ventureos.identity import verification
from ventureos.identity.http import ActivePrincipal, AdminDB, TenantDB
from ventureos.identity.service import set_identity_context
from ventureos.identity.sessions import MembershipRequired, Principal
from ventureos.platform import idempotency

router = APIRouter(tags=["verification"])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


class Decision(BaseModel):
    status: Literal["approved", "rejected"]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class VerificationRequest(BaseModel):
    id: UUID
    supplier_tenant_id: UUID
    status: Literal["pending", "approved", "rejected"]
    requested_by: UUID
    reviewed_by: UUID | None
    reason: str | None
    created_at: datetime
    reviewed_at: datetime | None


def require_platform_admin(actor: ActivePrincipal) -> Principal:
    if actor.tenant_id is not None or actor.role != "platform_admin":
        raise MembershipRequired
    return actor


PlatformAdmin = Annotated[Principal, Depends(require_platform_admin)]


@router.post("/supplier/verification-request", status_code=201, response_model=VerificationRequest)
def submit(actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    tenant_id = actor.tenant_id
    if tenant_id is None or actor.role not in ("owner", "supplier"):
        raise MembershipRequired
    with conn.transaction():
        set_identity_context(conn, actor.user_id, tenant_id)
        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=tenant_id, endpoint="/supplier/verification-request",
            key=key, body={}, status=201,
            operation=lambda: jsonable_encoder(verification.submit(conn, tenant_id, actor.user_id)),
        )


@router.get("/admin/verification-requests/{request_id}/decide", response_model=VerificationRequest)
def read_decision(request_id: UUID, actor: PlatformAdmin, conn: AdminDB) -> dict:
    return verification.get_request(conn, request_id)


@router.post("/admin/verification-requests/{request_id}/decide", response_model=VerificationRequest)
def decide(request_id: UUID, body: Decision, actor: PlatformAdmin, conn: AdminDB, key: IdempotencyKey) -> dict:
    with conn.transaction():
        set_identity_context(conn, actor.user_id, None)
        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=None, endpoint=f"/admin/verification-requests/{request_id}/decide",
            key=key, body=body.model_dump(), status=200,
            operation=lambda: jsonable_encoder(
                verification.decide(conn, request_id, actor.user_id, body.status, body.reason),
            ),
        )
