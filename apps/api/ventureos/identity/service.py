"""Identity transactions executed through the app_auth database connection."""
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from psycopg import Connection, errors
from uuid6 import uuid7

from ventureos.platform import audit

_password_hasher = PasswordHasher()
_dummy_password_hash = _password_hasher.hash("unused login timing placeholder")


@dataclass(frozen=True)
class Registration:
    email: str
    password: str
    display_name: str


@dataclass(frozen=True)
class Membership:
    id: UUID
    user_id: UUID
    tenant_id: UUID
    role: str


class EmailAlreadyRegistered(Exception):
    """Registration requires an email that is not already registered."""


class InviteUnavailable(Exception):
    """The invite is expired, revoked, missing, or already consumed."""


class AlreadyMember(Exception):
    """The authenticated user already belongs to the invited tenant."""


def verify_password(password: str, password_hash: str | None) -> bool:
    try:
        _password_hasher.verify(password_hash or _dummy_password_hash, password)
    except VerifyMismatchError:
        return False
    return password_hash is not None


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def token_digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def set_identity_context(conn: Connection, user_id: UUID, tenant_id: UUID | None) -> None:
    conn.execute(
        "SELECT set_config('app.user_id', %s, true), set_config('app.tenant_id', %s, true)",
        (str(user_id), str(tenant_id) if tenant_id is not None else ""),
    )


def has_buyer_access(conn: Connection, user_id: UUID, tenant_id: UUID) -> bool:
    return conn.execute("""
        SELECT 1 FROM memberships m JOIN tenants t ON t.id = m.tenant_id
        WHERE m.user_id = %s AND m.tenant_id = %s AND m.role IN ('owner','buyer') AND t.can_buy
    """, (user_id, tenant_id)).fetchone() is not None


def _insert_user(
    conn: Connection, user_id: UUID, registration: Registration, password_hash: str
) -> None:
    conn.execute(
        "INSERT INTO users (id, email, password_hash, display_name) VALUES (%s, %s, %s, %s)",
        (user_id, registration.email, password_hash, registration.display_name),
    )


def _insert_membership(conn: Connection, membership: Membership) -> None:
    conn.execute(
        "INSERT INTO memberships (id, tenant_id, user_id, role) VALUES (%s, %s, %s, %s)",
        (membership.id, membership.tenant_id, membership.user_id, membership.role),
    )


def audit_identity(
    conn: Connection, user_id: UUID, tenant_id: UUID | None, action: str, entity_type: str, entity_id: UUID,
    *, payload: dict[str, object] | None = None,
) -> None:
    audit.record(conn, user_id, tenant_id, "auth_service", action, entity_type, entity_id, payload=payload)


def signup(
    conn: Connection, registration: Registration, *, can_buy: bool = True, can_supply: bool = False
) -> Membership:
    """Create an account and its first tenant in a single transaction."""
    membership = Membership(uuid7(), uuid7(), uuid7(), "owner")
    password_hash = hash_password(registration.password)
    try:
        with conn.transaction():
            set_identity_context(conn, membership.user_id, membership.tenant_id)
            _insert_user(conn, membership.user_id, registration, password_hash)
            conn.execute(
                "INSERT INTO tenants (id, name, can_buy, can_supply) VALUES (%s, %s, %s, %s)",
                (membership.tenant_id, registration.display_name, can_buy, can_supply),
            )
            _insert_membership(conn, membership)
            audit_identity(conn, membership.user_id, membership.tenant_id, "auth.signup", "tenant", membership.tenant_id)
    except errors.UniqueViolation as exc:
        if exc.diag.constraint_name == "users_email_key":
            raise EmailAlreadyRegistered from exc
        raise
    return membership


def consume_invite(
    conn: Connection, raw_token: str, *, recipient: Registration | UUID
) -> Membership:
    """Join the invited tenant. A UUID must come from a verified caller session."""
    new_user = None
    if isinstance(recipient, Registration):
        user_id = uuid7()
        new_user = (recipient, hash_password(recipient.password))
    else:
        user_id = recipient
    token_hash = token_digest(raw_token)

    try:
        with conn.transaction():
            link = conn.execute(
                """
                SELECT id, tenant_id, role FROM auth_links
                WHERE token_hash = %s AND kind = 'invite'
                  AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > clock_timestamp()
                FOR UPDATE
                """,
                (token_hash,),
            ).fetchone()
            if link is None:
                raise InviteUnavailable

            link_id, tenant_id, role = link
            membership = Membership(uuid7(), user_id, tenant_id, role)
            set_identity_context(conn, user_id, tenant_id)
            if new_user is not None:
                _insert_user(conn, user_id, *new_user)
            _insert_membership(conn, membership)
            result = conn.execute(
                """
                UPDATE auth_links SET consumed_at = clock_timestamp(), consumed_by = %s
                WHERE id = %s AND consumed_at IS NULL AND revoked_at IS NULL
                  AND expires_at > clock_timestamp()
                """,
                (user_id, link_id),
            )
            if result.rowcount != 1:
                raise InviteUnavailable
            audit_identity(conn, user_id, tenant_id, "auth.invite.consume", "membership", membership.id)
    except errors.UniqueViolation as exc:
        if exc.diag.constraint_name == "users_email_key":
            raise EmailAlreadyRegistered from exc
        if exc.diag.constraint_name == "memberships_tenant_id_user_id_key":
            raise AlreadyMember from exc
        raise
    return membership
