"""HTTP routes for invite and password operations."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from ventureos.identity import links
from ventureos.identity.http import (
    ActivePrincipal,
    AuthDB,
    CurrentPassword,
    NewPassword,
    RegistrationBody,
    TenantDB,
    access_principal,
    bearer,
)
from ventureos.identity.service import Registration, consume_invite
from ventureos.identity.throttle import client_limit

router = APIRouter(prefix="/auth", tags=["auth"])
admin_router = APIRouter(prefix="/admin", tags=["admin"])


class InvalidRecipient(Exception):
    """Registration and an authenticated invite recipient are mutually exclusive."""


class InviteIssueBody(BaseModel):
    role: Literal["owner", "buyer", "supplier"]


class ResetIssueBody(BaseModel):
    user_id: UUID


VerificationChannel = Literal["registered_phone", "verified_business_contact", "in_person"]


class AdminResetBody(BaseModel):
    case_reference: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    channels: tuple[VerificationChannel, VerificationChannel]


class PasswordChangeBody(BaseModel):
    current_password: CurrentPassword
    new_password: NewPassword


class InviteConsumeBody(BaseModel):
    kind: Literal["invite"]
    token: str = Field(min_length=1, max_length=200)
    registration: RegistrationBody | None = None


class ResetConsumeBody(BaseModel):
    kind: Literal["reset"]
    token: str = Field(min_length=1, max_length=200)
    new_password: NewPassword


class LinkResponse(BaseModel):
    id: UUID
    token: str
    expires_at: datetime


class JoinedMembership(BaseModel):
    id: UUID
    user_id: UUID
    tenant_id: UUID
    role: str


def _issued_response(link: links.IssuedLink) -> LinkResponse:
    return LinkResponse(id=link.id, token=link.token, expires_at=link.expires_at)


@router.post("/invite-links", status_code=201, dependencies=[Depends(client_limit("invite"))])
def issue_invite(body: InviteIssueBody, conn: AuthDB, issuer: ActivePrincipal) -> LinkResponse:
    return _issued_response(links.issue_invite(conn, issuer, body.role))


@router.delete("/invite-links/{link_id}", status_code=204, dependencies=[Depends(client_limit("invite"))])
def revoke_invite(link_id: UUID, conn: AuthDB, issuer: ActivePrincipal) -> None:
    links.revoke_invite(conn, issuer, link_id)


@router.post("/reset-links", status_code=201, dependencies=[Depends(client_limit("recovery-issue"))])
def issue_reset(
    body: ResetIssueBody, conn: AuthDB, tenant_conn: TenantDB, issuer: ActivePrincipal,
) -> LinkResponse:
    return _issued_response(links.issue_owner_reset(conn, tenant_conn, issuer, body.user_id))


@admin_router.post("/users/{user_id}/reset-link", status_code=201, dependencies=[Depends(client_limit("recovery-issue"))])
def admin_reset(
    user_id: UUID, body: AdminResetBody, conn: AuthDB, issuer: ActivePrincipal,
) -> LinkResponse:
    verification = links.Verification(body.case_reference, body.channels)
    return _issued_response(links.issue_admin_reset(conn, issuer, user_id, verification))


@router.post("/password/change", status_code=204, dependencies=[Depends(client_limit("password"))])
def change_password(body: PasswordChangeBody, conn: AuthDB, actor: ActivePrincipal) -> None:
    links.change_password(conn, actor, body.current_password, body.new_password)


@router.post(
    "/links/consume", response_model=JoinedMembership, responses={204: {"description": "Password reset"}},
    dependencies=[Depends(client_limit("link-consume"))],
)
def consume_link(
    body: Annotated[InviteConsumeBody | ResetConsumeBody, Field(discriminator="kind")],
    request: Request,
    conn: AuthDB,
    tenant_conn: TenantDB,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> JoinedMembership | Response:
    if isinstance(body, ResetConsumeBody):
        links.consume_reset(conn, tenant_conn, body.token, body.new_password)
        return Response(status_code=204)

    if body.registration is None:
        recipient = access_principal(request, conn, credentials).user_id
    else:
        if credentials is not None:
            raise InvalidRecipient
        registration = body.registration
        recipient = Registration(registration.email, registration.password, registration.display_name)

    joined = consume_invite(conn, body.token, recipient=recipient)
    return JoinedMembership(id=joined.id, user_id=joined.user_id, tenant_id=joined.tenant_id, role=joined.role)
