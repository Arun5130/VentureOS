"""Commit full PO receipts with their stock and ledger effects."""
from pathlib import Path

from alembic import op

revision = "0002_receipts"
down_revision = "0002_orders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM goods_receipts) THEN
                RAISE EXCEPTION 'Cannot remove the receipt schema while completed receipts exist';
            END IF;
        END;
        $$;
        DROP FUNCTION app_consume_order_hold(uuid);
        DROP TRIGGER trg_po_requires_receipt ON purchase_orders;
        DROP TRIGGER trg_consumed_hold_requires_receipt ON stock_holds;
        DROP TABLE goods_receipts;
        DROP FUNCTION app_check_order_receipt();
        DROP INDEX uq_stock_movements_order_receipt;
        DROP POLICY hold_receipt_read ON stock_holds;
        DROP POLICY hold_receipt_update ON stock_holds;
        DROP POLICY catalog_receipt_read ON catalog_products;
        DROP POLICY catalog_receipt_update ON catalog_products;
        DROP POLICY po_receipt_owner_read ON purchase_orders;
        DROP POLICY po_receipt_owner_lock ON purchase_orders;
        DROP POLICY po_buyer_receive ON purchase_orders;
        DROP POLICY po_receipt_worker_read ON purchase_orders;
        DROP POLICY metrics_receipt_worker ON supplier_metrics;
        REVOKE SELECT (id, kind, supplier_tenant_id, product_id, reference_id, status, quantity),
            UPDATE (status, released_at, release_reason) ON stock_holds FROM procurement_reservation_owner;
        REVOKE UPDATE (on_hand, updated_at) ON catalog_products FROM procurement_reservation_owner;
        REVOKE SELECT (id, buyer_tenant_id, supplier_tenant_id, product_id, status, quantity),
            UPDATE (status) ON purchase_orders FROM procurement_reservation_owner;
        REVOKE UPDATE (status, updated_at) ON purchase_orders FROM app_tenant;
        REVOKE SELECT (id, buyer_tenant_id, supplier_tenant_id, status, delivery_deadline, created_at)
            ON purchase_orders FROM app_worker;
        REVOKE SELECT (supplier_tenant_id, terminal_outcomes, on_time_full_receipts, lead_time_sum_days, lead_time_count),
            INSERT (supplier_tenant_id, terminal_outcomes, on_time_full_receipts, lead_time_sum_days, lead_time_count),
            UPDATE (terminal_outcomes, on_time_full_receipts, lead_time_sum_days, lead_time_count, updated_at)
            ON supplier_metrics FROM app_worker;
        ALTER TABLE purchase_orders DROP COLUMN received_at;
    """)
