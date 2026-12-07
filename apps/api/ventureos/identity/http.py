"""HTTP delivery for the identity service."""
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hmac import compare_digest, digest
from typing import Annotated, Literal
from uuid import UUID

import jwt
import psycopg
from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field
from uuid6 import uuid7

from ventureos.identity import sessions
from ventureos.identity.service import Registration, set_identity_context, signup
from ventureos.identity.throttle import check, client_limit

REFRESH_COOKIE = "ventureos_refresh"
CSRF_COOKIE = "ventureos_csrf"
REFRESH_PATH = "/api/auth"
ACCESS_LIFETIME = timedelta(minutes=10)
MAX_ISSUED_AT_SKEW = timedelta(seconds=30)
ISSUER = "ventureos"
AUDIENCE = "ventureos-api"

router = APIRouter(prefix="/auth", tags=["auth"])
bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthSettings:
    auth_dsn: str = field(repr=False)
    tenant_dsn: str = field(repr=False)
    jwt_secret: str = field(repr=False)
    admin_dsn: str | None = field(default=None, repr=False)
    redis_url: str | None = field(default=None, repr=False)
    redis_namespace: str = "ventureos:auth"

    def __post_init__(self) -> None:
        if len(self.jwt_secret.encode("utf-8")) < 32:
            raise ValueError("VENTUREOS_JWT_SECRET must contain at least 32 bytes")


class CsrfRejected(Exception):
    """The refresh cookie and CSRF value could not be verified."""


class InvalidLoginScope(Exception):
    """The request selected incompatible login scopes."""


class AdminConnectionUnavailable(Exception):
    """The platform admin database connection has not been configured."""


def _connection(request: Request, role: str):
    settings: AuthSettings = request.app.state.auth_settings
    dsn = {"app_auth": settings.auth_dsn, "app_tenant": settings.tenant_dsn, "app_admin": settings.admin_dsn}[role]
    if dsn is None:
        raise AdminConnectionUnavailable
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.info.user != role:
            raise RuntimeError(f"The configured connection must use {role}")
        yield conn


def auth_connection(request: Request):
    yield from _connection(request, "app_auth")


def tenant_connection(request: Request):
    yield from _connection(request, "app_tenant")


def admin_connection(request: Request):
    yield from _connection(request, "app_admin")


AuthDB = Annotated[psycopg.Connection, Depends(auth_connection)]
TenantDB = Annotated[psycopg.Connection, Depends(tenant_connection)]
AdminDB = Annotated[psycopg.Connection, Depends(admin_connection)]
NewPassword = Annotated[str, Field(min_length=12, max_length=1024)]
CurrentPassword = Annotated[str, Field(min_length=1, max_length=1024)]


class RegistrationBody(BaseModel):
    email: EmailStr
    password: NewPassword
    display_name: str = Field(min_length=1, max_length=120)


class SignupBody(RegistrationBody):
    can_buy: bool = True
    can_supply: bool = False


class LoginBody(BaseModel):
    email: EmailStr
    password: CurrentPassword
    tenant_id: UUID | None = None
    platform_admin: bool = False


def limited_login(body: LoginBody, request: Request) -> LoginBody:
    check(request, "login", email=body.email)
    return body


class SwitchBody(BaseModel):
    tenant_id: UUID


class Identity(BaseModel):
    user_id: UUID
    tenant_id: UUID | None
    role: str


class AccessResponse(Identity):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = int(ACCESS_LIFETIME.total_seconds())


class MembershipResponse(BaseModel):
    tenant_id: UUID
    role: str


class Profile(Identity):
    memberships: list[MembershipResponse]


def _csrf_value(settings: AuthSettings, raw_token: str) -> str:
    return digest(settings.jwt_secret.encode(), b"csrf:" + raw_token.encode(), "sha256").hex()


def _cookie_token(request: Request) -> str:
    raw_token = request.cookies.get(REFRESH_COOKIE)
    csrf_cookie = request.cookies.get(CSRF_COOKIE)
    csrf_header = request.headers.get("X-CSRF-Token")
    if raw_token is None or csrf_cookie is None or csrf_header is None:
        raise CsrfRejected
    expected = _csrf_value(request.app.state.auth_settings, raw_token).encode()
    if not compare_digest(expected, csrf_cookie.encode()) or not compare_digest(expected, csrf_header.encode()):
        raise CsrfRejected
    return raw_token


def _session_response(request: Request, response: Response, session: sessions.Session) -> AccessResponse:
    settings: AuthSettings = request.app.state.auth_settings
    principal = session.principal
    now = datetime.now(UTC)
    access = jwt.encode(
        {
            "sub": str(principal.user_id),
            "tenant_id": str(principal.tenant_id) if principal.tenant_id is not None else None,
            "role": principal.role,
            "exp": now + ACCESS_LIFETIME,
            "iat": now,
            "pwd": principal.password_changed_at.astimezone(UTC).isoformat(),
            "jti": str(uuid7()),
            "iss": ISSUER,
            "aud": AUDIENCE,
        },
        settings.jwt_secret,
        algorithm="HS256",
    )
    max_age = max(0, int((session.expires_at - now).total_seconds()))
    response.set_cookie(
        REFRESH_COOKIE, session.refresh_token, max_age=max_age, path=REFRESH_PATH,
        secure=True, httponly=True, samesite="strict",
    )
    response.set_cookie(
        CSRF_COOKIE, _csrf_value(settings, session.refresh_token), max_age=max_age,
        secure=True, samesite="strict",
    )
    return AccessResponse(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        role=principal.role,
        access_token=access,
    )


def access_principal(
    request: Request,
    conn: AuthDB,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> sessions.Principal:
    if credentials is None:
        raise sessions.InvalidSession
    try:
        payload = jwt.decode(
            credentials.credentials,
            request.app.state.auth_settings.jwt_secret,
            algorithms=["HS256"],
            audience=AUDIENCE,
            issuer=ISSUER,
            # Check iat separately so clock skew cannot extend exp or advance nbf.
            options={"require": ["sub", "exp", "iat", "role", "jti", "iss", "aud"], "verify_iat": False},
        )
        issued_at = payload["iat"]
        latest_issued_at = (datetime.now(UTC) + MAX_ISSUED_AT_SKEW).timestamp()
        if type(issued_at) is not int or issued_at > latest_issued_at:
            raise sessions.InvalidSession
        user_id = UUID(payload["sub"])
        tenant = payload["tenant_id"]
        tenant_id = UUID(tenant) if tenant is not None else None
    except (jwt.InvalidTokenError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise sessions.InvalidSession from exc
    return sessions.current_principal(conn, user_id, tenant_id, from_access_token=True, password_version=payload.get("pwd"))


ActivePrincipal = Annotated[sessions.Principal, Depends(access_principal)]


@router.post("/signup", status_code=201, dependencies=[Depends(client_limit("signup"))])
def signup_route(body: SignupBody, request: Request, response: Response, conn: AuthDB) -> AccessResponse:
    with conn.transaction():
        membership = signup(
            conn, Registration(body.email, body.password, body.display_name),
            can_buy=body.can_buy, can_supply=body.can_supply,
        )
        principal = sessions.current_principal(conn, membership.user_id, membership.tenant_id)
        session = sessions.new_session(conn, principal, action="auth.session.start")
    return _session_response(request, response, session)


@router.post("/login")
def login_route(
    body: Annotated[LoginBody, Depends(limited_login)], request: Request, response: Response,
    conn: AuthDB, tenant_conn: TenantDB,
) -> AccessResponse:
    if body.platform_admin and body.tenant_id is not None:
        raise InvalidLoginScope
    session = sessions.login(
        conn, tenant_conn, email=body.email, password=body.password,
        tenant_id=body.tenant_id, platform_admin=body.platform_admin,
    )
    return _session_response(request, response, session)


@router.post("/refresh", dependencies=[Depends(client_limit("refresh"))])
def refresh_route(request: Request, response: Response, conn: AuthDB) -> AccessResponse:
    return _session_response(request, response, sessions.rotate(conn, _cookie_token(request)))


@router.post("/switch-tenant", dependencies=[Depends(client_limit("session"))])
def switch_route(
    body: SwitchBody, request: Request, response: Response, conn: AuthDB, principal: ActivePrincipal
) -> AccessResponse:
    session = sessions.rotate(
        conn, _cookie_token(request), original=principal, target_tenant=body.tenant_id,
    )
    return _session_response(request, response, session)


@router.post("/logout", status_code=204)
def logout_route(request: Request, response: Response, conn: AuthDB) -> None:
    sessions.logout(conn, _cookie_token(request))
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_PATH, secure=True, httponly=True, samesite="strict")
    response.delete_cookie(CSRF_COOKIE, secure=True, samesite="strict")


@router.get("/me")
def profile_route(principal: ActivePrincipal, tenant_conn: TenantDB) -> Profile:
    return Profile(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        role=principal.role,
        memberships=[
            MembershipResponse(tenant_id=tenant_id, role=role)
            for tenant_id, role in sessions.memberships(tenant_conn, principal.user_id)
        ],
    )


class WorkspaceCapabilities(BaseModel):
    name: str
    can_buy: bool
    can_supply: bool


@router.get("/workspace", response_model=WorkspaceCapabilities)
def workspace_route(actor: ActivePrincipal, conn: TenantDB) -> WorkspaceCapabilities:
    if actor.tenant_id is None:
        raise sessions.MembershipRequired
    with conn.transaction():
        set_identity_context(conn, actor.user_id, actor.tenant_id)
        row = conn.execute("SELECT name, can_buy, can_supply FROM tenants WHERE id = %s", (actor.tenant_id,)).fetchone()
        if row is None:
            raise sessions.MembershipRequired
        name, can_buy, can_supply = row
        return WorkspaceCapabilities(
            name=name, can_buy=can_buy and actor.role in ("owner", "buyer"),
            can_supply=can_supply and actor.role in ("owner", "supplier"),
        )
