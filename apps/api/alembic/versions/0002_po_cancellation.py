"""Add buyer and supplier cancellation with atomic hold release."""
from pathlib import Path

from alembic import op

revision = "0002_po_cancellation"
down_revision = "0002_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM purchase_orders WHERE cancelled_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot remove cancellation metadata while cancelled purchase orders exist';
            END IF;
        END;
        $$;
        DROP TRIGGER trg_cancelled_po_requires_release ON purchase_orders;
        DROP TRIGGER trg_released_po_hold_requires_cancellation ON stock_holds;
        DROP FUNCTION app_check_order_cancellation();
        DROP FUNCTION app_release_order_hold(uuid, boolean);
        DROP POLICY po_buyer_cancel ON purchase_orders;
        DROP POLICY po_supplier_cancel ON purchase_orders;
        DROP POLICY po_cancellation_worker_read ON purchase_orders;
        DROP POLICY tenant_cancellation_read ON tenants;
        DROP POLICY membership_cancellation_read ON memberships;
        DROP POLICY po_cancellation_owner_read ON purchase_orders;
        DROP POLICY po_cancellation_owner_lock ON purchase_orders;
        DROP POLICY hold_cancellation_read ON stock_holds;
        DROP POLICY hold_cancellation_release ON stock_holds;
        DROP POLICY product_cancellation_read ON catalog_products;
        DROP POLICY product_cancellation_release ON catalog_products;
        REVOKE SELECT (id, can_buy, can_supply) ON tenants FROM procurement_cancellation_owner;
        REVOKE SELECT (tenant_id, user_id, role) ON memberships FROM procurement_cancellation_owner;
        REVOKE SELECT (id, buyer_tenant_id, supplier_tenant_id, product_id, status, quantity), UPDATE (status)
            ON purchase_orders FROM procurement_cancellation_owner;
        REVOKE SELECT (id, kind, supplier_tenant_id, product_id, reference_id, status, quantity),
            UPDATE (status, released_at, release_reason) ON stock_holds FROM procurement_cancellation_owner;
        REVOKE SELECT (id, supplier_tenant_id, reserved_qty), UPDATE (reserved_qty, updated_at)
            ON catalog_products FROM procurement_cancellation_owner;
        REVOKE USAGE ON SCHEMA public FROM procurement_cancellation_owner;
        REVOKE SELECT (supplier_cancels), INSERT (supplier_cancels), UPDATE (supplier_cancels)
            ON supplier_metrics FROM app_worker;
        ALTER TABLE purchase_orders
            DROP COLUMN cancelled_at, DROP COLUMN cancel_reason, DROP COLUMN cancellation_event_id;
    """)
