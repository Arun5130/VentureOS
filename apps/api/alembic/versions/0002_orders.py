"""Persist RFQ expiry and add atomic individual purchase orders."""
from pathlib import Path

from alembic import op

revision = "0002_orders"
down_revision = "0002_rfq"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION app_reserve_individual_quote(uuid, uuid);
        DROP TRIGGER trg_hold_requires_order ON stock_holds;
        DROP TRIGGER trg_rfq_accept_requires_order ON rfqs;
        DROP TRIGGER trg_quote_accept_requires_order ON quotes;
        DROP TABLE purchase_orders, supplier_metrics;
        DROP FUNCTION app_check_individual_hold();
        DROP POLICY rfq_reservation_read ON rfqs;
        DROP POLICY rfq_reservation_lock ON rfqs;
        DROP POLICY quote_reservation_read ON quotes;
        DROP POLICY quote_reservation_lock ON quotes;
        DROP POLICY catalog_reservation_read ON catalog_products;
        DROP POLICY catalog_reservation_write ON catalog_products;
        DROP POLICY hold_reservation_insert ON stock_holds;
        DROP POLICY membership_reservation_read ON memberships;
        DROP POLICY tenant_reservation_read ON tenants;
        REVOKE SELECT (id, can_buy) ON tenants FROM procurement_reservation_owner;
        REVOKE SELECT (tenant_id, user_id, role) ON memberships FROM procurement_reservation_owner;
        REVOKE SELECT (id, kind, tenant_id, status, response_deadline),
            UPDATE (status) ON rfqs FROM procurement_reservation_owner;
        REVOKE SELECT (id, rfq_id, supplier_tenant_id, product_id, status, quantity, valid_until), UPDATE (status) ON quotes FROM procurement_reservation_owner;
        REVOKE SELECT (id, supplier_tenant_id, archived_at, on_hand, reserved_qty),
            UPDATE (reserved_qty) ON catalog_products FROM procurement_reservation_owner;
        REVOKE INSERT (id, kind, supplier_tenant_id, product_id, reference_id, quantity)
            ON stock_holds FROM procurement_reservation_owner;
        REVOKE USAGE ON SCHEMA public FROM procurement_reservation_owner;
        DROP POLICY rfq_worker_read ON rfqs;
        DROP POLICY rfq_worker_expire ON rfqs;
        REVOKE SELECT (id, tenant_id, status, response_deadline), UPDATE (status, closed_at, updated_at) ON rfqs FROM app_worker;
        DROP POLICY quote_buyer_finalize ON quotes;
        ALTER POLICY rfq_buyer_update ON rfqs
            WITH CHECK (tenant_id = app_current_tenant() AND status IN ('open','cancelled'));
        DROP INDEX uq_quotes_accepted;
        ALTER TABLE rfqs DROP COLUMN accepted_quote_id, DROP COLUMN scoring_weights;
    """)
