from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest
from argon2 import PasswordHasher
from psycopg import errors, sql
from uuid6 import uuid7

from conftest import set_context
from ventureos.identity.service import (
    AlreadyMember,
    EmailAlreadyRegistered,
    InviteUnavailable,
    Registration,
    consume_invite,
    signup,
)


def register():
    return Registration(f"{uuid7()}@example.test", "a test-only password", "Test cafe")


def issue_fixture_invite(auth, owner):
    token = str(uuid7())
    token_hash = sha256(token.encode()).hexdigest()
    auth.execute(
        """
        INSERT INTO auth_links (id, kind, tenant_id, role, token_hash, created_by, expires_at)
        VALUES (%s, 'invite', %s, 'buyer', %s, %s, now() + interval '7 days')
        """,
        (uuid7(), owner.tenant_id, token_hash, owner.user_id),
    )
    return token, token_hash


def test_signup_transaction_as_app_auth(connect_as):
    auth = connect_as("app_auth")
    assert auth.execute("SELECT current_user").fetchone() == ("app_auth",)
    registration = register()
    membership = signup(auth, registration)

    with auth.transaction():
        set_context(auth, user_id=membership.user_id, tenant_id=membership.tenant_id)
        assert auth.execute("SELECT name FROM tenants").fetchone() == ("Test cafe",)
        assert auth.execute("SELECT role FROM memberships").fetchone() == ("owner",)
    password_hash, = auth.execute(
        "SELECT password_hash FROM users WHERE id = %s", (membership.user_id,)
    ).fetchone()
    assert password_hash.startswith("$argon2id$")
    assert PasswordHasher().verify(password_hash, registration.password)

    # Force a tenant insert failure after the user insert.
    invalid = Registration(register().email, registration.password, "Test cafe")
    with auth.transaction():
        auth.execute("""
            CREATE TEMP TABLE tenants (
                id uuid PRIMARY KEY, name text CHECK (false), can_buy boolean, can_supply boolean
            )
            ON COMMIT DROP
        """)
        with pytest.raises(errors.CheckViolation):
            signup(auth, invalid)
        assert auth.execute("SELECT 1 FROM users WHERE email = %s", (invalid.email,)).fetchone() is None
    with pytest.raises(EmailAlreadyRegistered):
        signup(auth, registration)

    admin = connect_as("app_admin")
    assert admin.execute(
        "SELECT action FROM audit_log WHERE entity_id = %s", (membership.tenant_id,)
    ).fetchall() == [("auth.signup",)]


def test_invite_consume_transaction_as_app_auth(connect_as):
    auth = connect_as("app_auth")
    assert auth.execute("SELECT current_user").fetchone() == ("app_auth",)
    owner = signup(auth, register())
    registration = register()
    token, token_hash = issue_fixture_invite(auth, owner)
    invited = consume_invite(auth, token, recipient=registration)
    assert invited.tenant_id == owner.tenant_id
    assert invited.role == "buyer"
    assert auth.execute(
        "SELECT consumed_by FROM auth_links WHERE token_hash = %s", (token_hash,)
    ).fetchone() == (invited.user_id,)

    with pytest.raises(InviteUnavailable):
        consume_invite(auth, token, recipient=register())

    existing_registration = register()
    existing = signup(auth, existing_registration)
    token, token_hash = issue_fixture_invite(auth, owner)
    with pytest.raises(EmailAlreadyRegistered):
        consume_invite(auth, token, recipient=existing_registration)
    joined = consume_invite(auth, token, recipient=existing.user_id)
    assert joined.user_id == existing.user_id
    assert joined.tenant_id == owner.tenant_id

    with auth.transaction():
        set_context(auth, user_id=joined.user_id, tenant_id=joined.tenant_id)
        assert auth.execute("SELECT role FROM memberships").fetchall() == [("buyer",)]

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=joined.user_id, tenant_id=joined.tenant_id)
        assert set(tenant.execute("SELECT tenant_id, role FROM memberships")) == {
            (existing.tenant_id, "owner"),
            (joined.tenant_id, "buyer"),
        }

    token, token_hash = issue_fixture_invite(auth, owner)
    with pytest.raises(AlreadyMember):
        consume_invite(auth, token, recipient=existing.user_id)
    assert auth.execute(
        "SELECT consumed_by FROM auth_links WHERE token_hash = %s", (token_hash,)
    ).fetchone() == (None,)


@pytest.mark.parametrize("field", ["expires_at", "revoked_at"])
def test_unavailable_invite_preserves_user_table(connect_as, field):
    auth = connect_as("app_auth")
    owner = signup(auth, register())
    token, token_hash = issue_fixture_invite(auth, owner)
    auth.execute(
        sql.SQL("UPDATE auth_links SET {} = now() WHERE token_hash = %s").format(sql.Identifier(field)),
        (token_hash,),
    )
    registration = register()
    with pytest.raises(InviteUnavailable):
        consume_invite(auth, token, recipient=registration)
    assert auth.execute(
        "SELECT 1 FROM users WHERE email = %s", (registration.email,)
    ).fetchone() is None


def test_concurrent_invite_consume_commits_once(connect_as):
    auth = connect_as("app_auth")
    owner = signup(auth, register())
    token, _ = issue_fixture_invite(auth, owner)
    recipients = [signup(auth, register()).user_id for _ in range(2)]
    connections = [auth, connect_as("app_auth")]

    def claim(conn, recipient):
        try:
            return consume_invite(conn, token, recipient=recipient)
        except InviteUnavailable:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(claim, connections, recipients))
    assert sum(outcome is not None for outcome in outcomes) == 1
    admin = connect_as("app_admin")
    assert admin.execute(
        "SELECT count(*) FROM memberships WHERE tenant_id = %s AND role = 'buyer'",
        (owner.tenant_id,),
    ).fetchone() == (1,)
