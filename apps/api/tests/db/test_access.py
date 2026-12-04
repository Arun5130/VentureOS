from pathlib import Path

import pytest
from psycopg import errors, sql
from uuid6 import uuid7

from conftest import set_context
from ventureos.identity.service import Registration, signup

ROLES = ("app_tenant", "app_auth", "app_admin", "app_worker")
PRIVILEGES = {"R": "SELECT", "C": "INSERT", "U": "UPDATE", "D": "DELETE"}
GRANTS_DOC = Path(__file__).resolve().parents[4] / "docs" / "GRANTS.md"


def test_grants_match_specification(connect_as):
    db = connect_as()
    matrix = [
        line.split("|")[1:-1]
        for line in GRANTS_DOC.read_text().splitlines()
        if line.startswith("| `")
    ]
    assert len(matrix) == 12
    for table_cell, *role_cells in matrix:
        table = table_cell.strip().strip("`")
        owner, rls, forced = db.execute(
            """
            SELECT pg_get_userbyid(relowner), relrowsecurity, relforcerowsecurity
            FROM pg_class WHERE oid = %s::regclass
            """,
            (table,),
        ).fetchone()
        assert owner not in ROLES
        assert rls and forced
        for role, cell in zip(ROLES, role_cells, strict=True):
            for code, privilege in PRIVILEGES.items():
                granted, = db.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)
                ).fetchone()
                assert granted == (code in cell.strip().split(", ")), (
                    role, table, privilege
                )

    for role in ROLES:
        flags = db.execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = %s", (role,)
        ).fetchone()
        assert flags == (False, False)
        for other in set(ROLES) - {role}:
            assert db.execute(
                "SELECT pg_has_role(%s, %s, 'MEMBER')", (role, other)
            ).fetchone() == (False,)

    columns = db.execute("""
        SELECT attname FROM pg_attribute
        WHERE attrelid = 'outbox_events'::regclass AND attnum > 0 AND NOT attisdropped
          AND has_column_privilege('app_worker', attrelid, attnum, 'UPDATE')
        """)
    assert {name for (name,) in columns} == {"dispatched_at", "dispatch_attempts", "last_error"}


def make_member(conn):
    return signup(conn, Registration(f"{uuid7()}@example.test", "test password", "Cafe"))


def test_tenant_boundaries(connect_as):
    auth = connect_as("app_auth")
    member, other = make_member(auth), make_member(auth)
    tenant = connect_as("app_tenant")

    with tenant.transaction():
        set_context(tenant, user_id=member.user_id, tenant_id=member.tenant_id)
        assert tenant.execute("SELECT id FROM tenants").fetchall() == [(member.tenant_id,)]
        assert tenant.execute("SELECT user_id FROM memberships").fetchall() == [(member.user_id,)]

    for table in ("users", "auth_refresh_tokens", "auth_links", "outbox_events", "outbox_jobs", "processed_events"):
        with pytest.raises(errors.InsufficientPrivilege):
            tenant.execute(sql.SQL("SELECT 1 FROM {}").format(sql.Identifier(table)))
    for role in ("app_auth", "app_admin", "app_worker"):
        with pytest.raises(errors.InsufficientPrivilege):
            tenant.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))

    admin = connect_as("app_admin")
    key = str(uuid7())
    insert = """
        INSERT INTO idempotency_keys (tenant_id, user_id, endpoint, key, request_hash)
        VALUES (%s, %s, '/test', %s, 'digest')
        """
    with tenant.transaction():
        set_context(tenant, user_id=member.user_id, tenant_id=member.tenant_id)
        tenant.execute(insert, (member.tenant_id, member.user_id, key))
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute(insert, (other.tenant_id, member.user_id, key))

    with admin.transaction():
        set_context(admin, user_id=member.user_id)
        admin.execute(insert, (None, member.user_id, key))
        with pytest.raises(errors.UniqueViolation), admin.transaction():
            admin.execute(insert, (None, member.user_id, key))

    with admin.transaction():
        set_context(admin, user_id=other.user_id)
        assert admin.execute(
            "SELECT 1 FROM idempotency_keys WHERE key = %s", (key,)
        ).fetchone() is None
        admin.execute(insert, (None, other.user_id, key))


def test_tenant_outbox_enqueues_in_callers_transaction(connect_as):
    auth = connect_as("app_auth")
    member = make_member(auth)
    tenant = connect_as("app_tenant")
    worker = connect_as("app_worker")

    def enqueue(event_id):
        tenant.execute(
            "SELECT app_enqueue_outbox_event(%s, 'tenant', %s, 'test.enqueued', 1, '{}'::jsonb)",
            (event_id, member.tenant_id),
        )

    with pytest.raises(errors.InsufficientPrivilege):
        enqueue(uuid7())

    rolled_back_id = uuid7()
    with tenant.transaction(force_rollback=True):
        set_context(tenant, user_id=member.user_id, tenant_id=member.tenant_id)
        enqueue(rolled_back_id)
        assert worker.execute("SELECT 1 FROM outbox_events WHERE id = %s", (rolled_back_id,)).fetchone() is None
    assert worker.execute("SELECT 1 FROM outbox_events WHERE id = %s", (rolled_back_id,)).fetchone() is None

    event_id = uuid7()
    with tenant.transaction():
        set_context(tenant, user_id=member.user_id, tenant_id=member.tenant_id)
        enqueue(event_id)
    assert worker.execute(
        "SELECT tenant_id FROM outbox_events WHERE id = %s", (event_id,)
    ).fetchone() == (member.tenant_id,)
    worker.execute("UPDATE outbox_events SET dispatched_at = now() WHERE id = %s", (event_id,))
    with pytest.raises(errors.InsufficientPrivilege):
        worker.execute("UPDATE outbox_events SET payload = '{}'::jsonb WHERE id = %s", (event_id,))


def test_tenant_notifications_verification_and_audit_access(connect_as):
    auth = connect_as("app_auth")
    member, other = make_member(auth), make_member(auth)
    worker = connect_as("app_worker")
    own_notification, other_notification = uuid7(), uuid7()
    for notification, recipient in [(own_notification, member), (other_notification, other)]:
        worker.execute(
            "INSERT INTO notifications (id, tenant_id, user_id, kind) VALUES (%s, %s, %s, 'status')",
            (notification, recipient.tenant_id, recipient.user_id),
        )

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=member.user_id, tenant_id=member.tenant_id)
        assert tenant.execute("SELECT id FROM notifications").fetchall() == [(own_notification,)]
        assert tenant.execute(
            "UPDATE notifications SET read_at = now() WHERE id = %s", (other_notification,)
        ).rowcount == 0

        request = "INSERT INTO verification_requests (id, supplier_tenant_id, requested_by) VALUES (%s, %s, %s)"
        tenant.execute(request, (uuid7(), member.tenant_id, member.user_id))
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute(request, (uuid7(), other.tenant_id, member.user_id))
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute("SELECT id FROM audit_log")

    migrator = connect_as()
    with pytest.raises(errors.RaiseException, match="append-only table"):
        migrator.execute("UPDATE audit_log SET action = 'changed' WHERE entity_id = %s", (member.tenant_id,))
