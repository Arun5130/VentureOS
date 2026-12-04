"""Authenticate users and rotate database-backed refresh sessions."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID

from psycopg import Connection
from uuid6 import uuid7

from ventureos.identity.service import audit_identity, set_identity_context, token_digest, verify_password

REFRESH_LIFETIME = timedelta(days=30)


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    tenant_id: UUID | None
    role: str
    password_changed_at: datetime


@dataclass(frozen=True)
class Session:
    principal: Principal
    refresh_token: str
    expires_at: datetime


class InvalidCredentials(Exception):
    """The login credentials are invalid."""


class InvalidSession(Exception):
    """The refresh or access session is invalid."""


class RefreshReuse(InvalidSession):
    """A previously rotated refresh token was presented."""


class MembershipRequired(Exception):
    """The user lacks an active membership or platform admin access."""


def memberships(conn: Connection, user_id: UUID) -> list[tuple[UUID, str]]:
    """List memberships through the app_tenant role's user-scoped policy."""
    with conn.transaction():
        set_identity_context(conn, user_id, None)
        return conn.execute(
            "SELECT tenant_id, role FROM memberships ORDER BY created_at, tenant_id"
        ).fetchall()


def current_principal(
    conn: Connection, user_id: UUID, tenant_id: UUID | None, *,
    from_access_token: bool = False, password_version: str | None = None,
) -> Principal:
    with conn.transaction():
        set_identity_context(conn, user_id, tenant_id)
        account = conn.execute(
            "SELECT password_changed_at, created_at, is_platform_admin FROM users WHERE id = %s", (user_id,)
        ).fetchone()
        if account is None:
            raise InvalidSession
        changed_at, created_at, is_platform_admin = account
        if from_access_token:
            if password_version is None and changed_at != created_at:
                raise InvalidSession
            if password_version is not None and password_version != changed_at.astimezone(UTC).isoformat():
                raise InvalidSession

        if tenant_id is None:
            if is_platform_admin:
                return Principal(user_id, None, "platform_admin", changed_at)
        else:
            row = conn.execute(
                "SELECT role FROM memberships WHERE user_id = %s AND tenant_id = %s",
                (user_id, tenant_id),
            ).fetchone()
            if row is not None:
                return Principal(user_id, tenant_id, row[0], changed_at)
        raise MembershipRequired


def new_session(conn: Connection, principal: Principal, *, action: str) -> Session:
    """Create the first token in a family inside the caller's transaction."""
    family_id = uuid7()
    expires_at = datetime.now(UTC) + REFRESH_LIFETIME
    _, session = _insert_token(conn, principal, family_id, expires_at)
    _audit_session(conn, principal.user_id, principal.tenant_id, action, family_id)
    return session


def login(
    conn: Connection,
    tenant_conn: Connection,
    *,
    email: str,
    password: str,
    tenant_id: UUID | None,
    platform_admin: bool,
) -> Session:
    row = conn.execute("SELECT id, password_hash FROM users WHERE email = %s", (email,)).fetchone()
    if not verify_password(password, row[1] if row else None) or row is None:
        raise InvalidCredentials

    user_id, password_hash = row
    if tenant_id is None and not platform_admin:
        available = memberships(tenant_conn, user_id)
        if not available:
            raise MembershipRequired
        tenant_id = available[0][0]

    with conn.transaction():
        locked = _lock_user(conn, user_id)
        if locked is None or locked[0] != password_hash:
            raise InvalidCredentials
        principal = current_principal(conn, user_id, tenant_id)
        return new_session(conn, principal, action="auth.login")


def rotate(
    conn: Connection,
    token: str,
    *,
    original: Principal | None = None,
    target_tenant: UUID | None = None,
) -> Session:
    with conn.transaction():
        row = _locked_token(conn, token)
        if row is None:
            raise InvalidSession
        token_id, user_id, tenant_id, family_id, expires_at, revoked_at, replaced_by_id = row
        if original is not None and (original.user_id, original.tenant_id) != (user_id, tenant_id):
            raise InvalidSession

        if replaced_by_id is not None:
            if _revoke_family(conn, user_id, family_id):
                _audit_session(conn, user_id, tenant_id, "auth.refresh.reuse", family_id)
        else:
            if revoked_at is not None:
                raise InvalidSession
            # Confirm the existing scope before accepting a switch to a different one.
            principal = current_principal(conn, user_id, tenant_id)
            action = "auth.refresh"
            if target_tenant is not None:
                principal = current_principal(conn, user_id, target_tenant)
                action = "auth.switch_tenant"
            replacement_id, replacement = _insert_token(conn, principal, family_id, expires_at)
            conn.execute(
                "UPDATE auth_refresh_tokens SET revoked_at = now(), replaced_by_id = %s WHERE id = %s",
                (replacement_id, token_id),
            )
            _audit_session(conn, user_id, principal.tenant_id, action, family_id)
            return replacement

    # Reuse revocation must commit before returning an authentication error.
    raise RefreshReuse


def logout(conn: Connection, token: str) -> None:
    with conn.transaction():
        row = _locked_token(conn, token)
        if row is not None:
            _, user_id, tenant_id, family_id, _, _, _ = row
            if _revoke_family(conn, user_id, family_id):
                _audit_session(conn, user_id, tenant_id, "auth.logout", family_id)


def _insert_token(conn: Connection, principal: Principal, family_id: UUID, expires_at: datetime) -> tuple[UUID, Session]:
    raw_token = token_urlsafe(32)
    token_id = uuid7()
    conn.execute(
        """
        INSERT INTO auth_refresh_tokens (id, user_id, tenant_id, family_id, token_hash, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (token_id, principal.user_id, principal.tenant_id, family_id, token_digest(raw_token), expires_at),
    )
    return token_id, Session(principal, raw_token, expires_at)


def _lock_user(conn: Connection, user_id: UUID) -> tuple[str] | None:
    return conn.execute("SELECT password_hash FROM users WHERE id = %s FOR UPDATE", (user_id,)).fetchone()


def _locked_token(conn: Connection, token: str):
    digest = token_digest(token)
    owner = conn.execute(
        "SELECT user_id FROM auth_refresh_tokens WHERE token_hash = %s", (digest,)
    ).fetchone()
    if owner is None or _lock_user(conn, owner[0]) is None:
        return None
    # Read after the lock so concurrent rotations see the committed replacement.
    return conn.execute(
        """
        SELECT id, user_id, tenant_id, family_id, expires_at, revoked_at, replaced_by_id
        FROM auth_refresh_tokens WHERE token_hash = %s AND expires_at > clock_timestamp()
        """,
        (digest,),
    ).fetchone()


def _revoke_family(conn: Connection, user_id: UUID, family_id: UUID) -> bool:
    return conn.execute(
        """
        UPDATE auth_refresh_tokens SET revoked_at = now()
        WHERE user_id = %s AND family_id = %s AND revoked_at IS NULL
        """,
        (user_id, family_id),
    ).rowcount > 0


def _audit_session(
    conn: Connection, user_id: UUID, tenant_id: UUID | None, action: str, family_id: UUID
) -> None:
    set_identity_context(conn, user_id, tenant_id)
    audit_identity(conn, user_id, tenant_id, action, "auth_session", family_id)
