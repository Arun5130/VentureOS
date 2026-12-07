"""Verify the restored copy of an isolated, quiescent VentureOS snapshot."""
import json
import os

from psycopg import Connection, connect, sql


_TABLES = (
    "tenants", "users", "memberships", "items", "inventory_levels", "stock_movements", "catalog_products",
    "price_tiers", "rfqs", "quotes", "purchase_orders", "goods_receipts", "stock_holds", "audit_log",
    "outbox_events", "outbox_jobs", "processed_events", "demand_pools", "pool_commitments", "pool_allocations",
    "copilot_sessions", "action_approvals", "forecasts", "reorder_recommendations",
)
_PRIVATE = ("items", "inventory_levels", "stock_movements", "forecasts", "reorder_recommendations")


def counts(conn: Connection) -> dict[str, int]:
    return {
        table: conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()[0]
        for table in _TABLES
    }


def verify_invariants(conn: Connection) -> None:
    ledger, = conn.execute("""
        WITH ledger AS (SELECT item_id, sum(quantity) AS quantity FROM stock_movements GROUP BY item_id)
        SELECT count(*) FROM inventory_levels l FULL JOIN ledger m USING (item_id)
        WHERE l.item_id IS NULL OR l.quantity <> coalesce(m.quantity, 0)
    """).fetchone()
    holds, = conn.execute("""
        WITH active AS (SELECT product_id, sum(quantity) AS quantity FROM stock_holds WHERE status = 'active' GROUP BY product_id)
        SELECT count(*) FROM catalog_products p LEFT JOIN active h ON h.product_id = p.id
        WHERE p.reserved_qty <> coalesce(h.quantity, 0) OR p.reserved_qty > p.on_hand
    """).fetchone()
    if ledger or holds:
        raise RuntimeError(f"Restored stock mismatch: {ledger} ledger rows and {holds} reservation rows")


def verify_rls(admin: Connection, tenant: Connection) -> list[str]:
    role, privileged = tenant.execute("""
        SELECT session_user, rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = session_user
    """).fetchone()
    if role != "app_tenant" or privileged:
        raise RuntimeError("Restore RLS probe requires the real unprivileged app_tenant login")
    protected = {
        name for name, in admin.execute("""
            SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = ANY(%s) AND c.relrowsecurity AND c.relforcerowsecurity
        """, (list(_PRIVATE),))
    }
    if protected != set(_PRIVATE):
        raise RuntimeError("The restored database is missing an expected forced RLS policy")
    members = admin.execute("""
        SELECT picked.tenant_id, picked.user_id FROM (
            SELECT DISTINCT ON (tenant_id) tenant_id, user_id FROM memberships m
            WHERE EXISTS (SELECT 1 FROM items i WHERE i.tenant_id = m.tenant_id)
              AND role IN ('owner','buyer')
            ORDER BY tenant_id, user_id
        ) picked
        ORDER BY EXISTS (SELECT 1 FROM forecasts f WHERE f.tenant_id = picked.tenant_id) DESC, picked.tenant_id LIMIT 2
    """).fetchall()
    if len(members) != 2:
        raise RuntimeError("The restore drill needs two buyer tenants with inventory")
    for tenant_id, user_id in members:
        with tenant.transaction():
            tenant.execute("SELECT set_config('app.tenant_id', %s, true), set_config('app.user_id', %s, true)",
                           (str(tenant_id), str(user_id)))
            for table in _PRIVATE:
                own_query = sql.SQL("SELECT count(*) FROM {} WHERE tenant_id = %s").format(sql.Identifier(table))
                foreign_query = sql.SQL("SELECT count(*) FROM {} WHERE tenant_id <> %s").format(sql.Identifier(table))
                if tenant.execute(own_query, (tenant_id,)).fetchone() != admin.execute(own_query, (tenant_id,)).fetchone():
                    raise RuntimeError(f"Tenant could not read its own restored {table} rows")
                if tenant.execute(foreign_query, (tenant_id,)).fetchone() != (0,):
                    raise RuntimeError(f"Cross-tenant data visible after restore in {table}")
    return sorted(protected)


def main() -> None:
    with (
        connect(os.environ["VENTUREOS_RESTORE_SOURCE_DSN"], autocommit=True) as source,
        connect(os.environ["VENTUREOS_RESTORE_TARGET_DSN"], autocommit=True) as target,
        connect(os.environ["VENTUREOS_RESTORE_TENANT_DSN"], autocommit=True) as tenant,
    ):
        expected, actual = counts(source), counts(target)
        if expected != actual:
            raise RuntimeError(f"Row counts differ: {[table for table in _TABLES if expected[table] != actual[table]]}")
        verify_invariants(target)
        protected = verify_rls(target, tenant)
        print(json.dumps({"counts": actual, "ledger_and_reservations": "pass", "forced_rls": protected}, indent=2))


if __name__ == "__main__":
    main()
