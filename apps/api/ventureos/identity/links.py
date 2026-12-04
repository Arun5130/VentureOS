"""Owner invites and audited password recovery."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID

from psycopg import Connection
from uuid6 import uuid7

from ventureos.identity.sessions import (
    InvalidCredentials,
    InvalidSession,
    MembershipRequired,
    Principal,
    current_principal,
    memberships,
)
from ventureos.identity.service import (
    audit_identity,
    hash_password,
    set_identity_context,
    token_digest,
    verify_password,
)


@dataclass(frozen=True)
class IssuedLink:
    id: UUID
    token: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class Verification:
    case_reference: str
    channels: tuple[str, str]

    def __post_init__(self) -> None:
        if len(set(self.channels)) != 2:
            raise VerificationRequired


class VerificationRequired(Exception):
    """Two distinct identity verification channels are required."""


class LinkUnavailable(Exception):
    """The link is unavailable for this operation."""


def issue_invite(conn: Connection, issuer: Principal, role: str) -> IssuedLink:
    with conn.transaction():
        _lock_accounts(conn, issuer.user_id)
        tenant_id = _require_owner(conn, issuer)
        link = _insert_link(conn, "invite", issuer.user_id, token_urlsafe(32), timedelta(days=7),
                            tenant_id=tenant_id, role=role)
        audit_identity(conn, issuer.user_id, tenant_id, "auth.invite.issue", "auth_link", link.id)
        return link


def revoke_invite(conn: Connection, issuer: Principal, link_id: UUID) -> None:
    with conn.transaction():
        _lock_accounts(conn, issuer.user_id)
        tenant_id = _require_owner(conn, issuer)
        updated = conn.execute(
            """
            UPDATE auth_links SET revoked_at = clock_timestamp()
            WHERE id = %s AND tenant_id = %s AND kind = 'invite'
              AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > clock_timestamp()
            """,
            (link_id, tenant_id),
        ).rowcount
        if not updated:
            raise LinkUnavailable
        audit_identity(conn, issuer.user_id, tenant_id, "auth.invite.revoke", "auth_link", link_id)


def issue_owner_reset(
    conn: Connection, tenant_conn: Connection, issuer: Principal, target_id: UUID
) -> IssuedLink:
    with conn.transaction():
        accounts = _lock_accounts(conn, issuer.user_id, target_id)
        tenant_id = _require_owner(conn, issuer)
        target_admin = accounts.get(target_id)
        if target_admin is None:
            raise MembershipRequired
        _require_tenant_local_account(tenant_conn, target_id, tenant_id, target_admin)
        # The tenant tag is covered by the stored digest of the entire token.
        token = f"tenant.{tenant_id}.{token_urlsafe(32)}"
        link = _insert_link(conn, "reset", issuer.user_id, token, timedelta(hours=24), target_id=target_id)
        _audit_reset_issue(conn, issuer, link.id, target_id)
        return link


def issue_admin_reset(
    conn: Connection, issuer: Principal, target_id: UUID, verification: Verification
) -> IssuedLink:
    with conn.transaction():
        accounts = _lock_accounts(conn, issuer.user_id, target_id)
        if issuer.tenant_id is not None:
            raise MembershipRequired
        _current_issuer(conn, issuer)
        if target_id not in accounts:
            raise LinkUnavailable
        token = f"admin.{token_urlsafe(32)}"
        link = _insert_link(conn, "reset", issuer.user_id, token, timedelta(hours=24), target_id=target_id)
        _audit_reset_issue(conn, issuer, link.id, target_id, verification)
        return link


def consume_reset(conn: Connection, tenant_conn: Connection, token: str, password: str) -> None:
    token_hash = token_digest(token)
    row = conn.execute(
        """
        SELECT id, created_by, target_user_id FROM auth_links
        WHERE kind = 'reset' AND token_hash = %s AND consumed_at IS NULL AND revoked_at IS NULL
          AND expires_at > clock_timestamp()
        """,
        (token_hash,),
    ).fetchone()
    if row is None:
        raise LinkUnavailable

    link_id, issuer_id, target_id = row
    password_hash = hash_password(password)
    with conn.transaction():
        accounts = _lock_accounts(conn, issuer_id, target_id)
        if issuer_id not in accounts or target_id not in accounts:
            raise LinkUnavailable

        tenant_id = _validate_reset_scope(conn, tenant_conn, token, issuer_id, target_id, accounts)
        updated = conn.execute(
            """
            UPDATE auth_links SET consumed_at = clock_timestamp(), consumed_by = %s
            WHERE id = %s AND consumed_at IS NULL AND revoked_at IS NULL
              AND expires_at > clock_timestamp()
            """,
            (target_id, link_id),
        ).rowcount
        if not updated:
            raise LinkUnavailable
        _replace_password(conn, target_id, password_hash)
        set_identity_context(conn, target_id, tenant_id)
        audit_identity(conn, target_id, tenant_id, "auth.reset.consume", "auth_link", link_id)


def change_password(conn: Connection, actor: Principal, current_password: str, new_password: str) -> None:
    row = conn.execute("SELECT password_hash FROM users WHERE id = %s", (actor.user_id,)).fetchone()
    if row is None or not verify_password(current_password, row[0]):
        raise InvalidCredentials
    replacement = hash_password(new_password)

    with conn.transaction():
        _lock_accounts(conn, actor.user_id)
        _current_issuer(conn, actor)
        _replace_password(conn, actor.user_id, replacement)
        audit_identity(conn, actor.user_id, actor.tenant_id, "auth.password.change", "user", actor.user_id)


def _current_issuer(conn: Connection, issuer: Principal) -> Principal:
    active = current_principal(conn, issuer.user_id, issuer.tenant_id)
    if active.password_changed_at != issuer.password_changed_at:
        raise InvalidSession
    return active


def _require_owner(conn: Connection, issuer: Principal) -> UUID:
    active = _current_issuer(conn, issuer)
    if active.tenant_id is None or active.role != "owner":
        raise MembershipRequired
    return active.tenant_id


def _require_tenant_local_account(conn: Connection, target: UUID, tenant: UUID, target_admin: bool) -> None:
    available = memberships(conn, target)
    if target_admin or len(available) != 1 or available[0][0] != tenant or available[0][1] == "owner":
        raise MembershipRequired


def _validate_reset_scope(
    conn: Connection, tenant_conn: Connection, token: str, issuer: UUID, target: UUID, accounts: dict[UUID, bool],
) -> UUID | None:
    if token.startswith("admin."):
        if not accounts[issuer]:
            raise LinkUnavailable
        return None

    try:
        prefix, tenant, _secret = token.split(".", 2)
        tenant_id = UUID(tenant)
        if prefix != "tenant" or current_principal(conn, issuer, tenant_id).role != "owner":
            raise LinkUnavailable
        _require_tenant_local_account(tenant_conn, target, tenant_id, accounts[target])
    except (ValueError, MembershipRequired) as exc:
        raise LinkUnavailable from exc
    return tenant_id


def _lock_accounts(conn: Connection, *user_ids: UUID) -> dict[UUID, bool]:
    return dict(conn.execute(
        "SELECT id, is_platform_admin FROM users WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
        (list(user_ids),),
    ).fetchall())


def _insert_link(
    conn: Connection, kind: str, issuer: UUID, token: str, lifetime: timedelta, *,
    tenant_id: UUID | None = None, target_id: UUID | None = None, role: str | None = None,
) -> IssuedLink:
    link_id = uuid7()
    expires_at, = conn.execute(
        """
        INSERT INTO auth_links
            (id, kind, tenant_id, target_user_id, role, token_hash, created_by, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, clock_timestamp() + %s)
        RETURNING expires_at
        """,
        (link_id, kind, tenant_id, target_id, role, token_digest(token), issuer, lifetime),
    ).fetchone()
    return IssuedLink(link_id, token, expires_at)


def _audit_reset_issue(
    conn: Connection, issuer: Principal, link_id: UUID, target_id: UUID, verification: Verification | None = None,
) -> None:
    payload: dict[str, object] = {"target_user_id": str(target_id)}
    action = "auth.reset.issue"
    if verification is not None:
        action = "auth.reset.admin_issue"
        payload.update(case_reference=verification.case_reference, channels=verification.channels)
    set_identity_context(conn, issuer.user_id, issuer.tenant_id)
    audit_identity(conn, issuer.user_id, issuer.tenant_id, action, "auth_link", link_id, payload=payload)


def _replace_password(conn: Connection, user_id: UUID, password_hash: str) -> None:
    conn.execute(
        """
        UPDATE users SET password_hash = %s, updated_at = clock_timestamp(),
            password_changed_at = GREATEST(clock_timestamp(), password_changed_at + interval '1 microsecond')
        WHERE id = %s
        """,
        (password_hash, user_id),
    )
    conn.execute(
        "UPDATE auth_refresh_tokens SET revoked_at = clock_timestamp() WHERE user_id = %s AND revoked_at IS NULL",
        (user_id,),
    )
    conn.execute(
        """
        UPDATE auth_links SET revoked_at = clock_timestamp()
        WHERE kind = 'reset' AND target_user_id = %s AND consumed_at IS NULL AND revoked_at IS NULL
        """,
        (user_id,),
    )
