"""Persist PO reminders, non-delivery expiry, and flagged-order resolution."""
from pathlib import Path

from alembic import op

revision = "0002_po_lifecycle"
down_revision = "0002_po_cancellation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM purchase_orders WHERE reminder_sent_at IS NOT NULL
                       OR flagged_at IS NOT NULL OR expired_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot remove purchase order lifecycle records after reminders, flags, or expiry';
            END IF;
        END;
        $$;
        DROP TRIGGER trg_po_requires_lifecycle_release ON purchase_orders;
        DROP TRIGGER trg_hold_requires_lifecycle_close ON stock_holds;
        DROP FUNCTION app_check_po_lifecycle_close();
        DROP FUNCTION app_advance_po_lifecycle(uuid, uuid, text, text);
        DROP POLICY po_buyer_flag ON purchase_orders;
        DROP POLICY po_lifecycle_worker_read ON purchase_orders;
        DROP POLICY po_lifecycle_owner_read ON purchase_orders;
        DROP POLICY po_lifecycle_owner_update ON purchase_orders;
        DROP POLICY membership_po_reminder_read ON memberships;
        DROP POLICY notification_po_reminder_insert ON notifications;
        DROP POLICY outbox_po_lifecycle_insert ON outbox_events;
        DROP INDEX idx_pos_open_delivery, idx_pos_flagged_sla;
        REVOKE SELECT (reminder_sent_at, admin_sla_deadline, lifecycle_event_id) ON purchase_orders FROM app_worker;
        REVOKE SELECT (delivery_deadline, reminder_sent_at, admin_sla_deadline),
            UPDATE (reminder_sent_at, resolved_by, resolved_at, resolution_reason, expired_at, lifecycle_event_id, updated_at)
            ON purchase_orders FROM procurement_cancellation_owner;
        REVOKE INSERT (id, tenant_id, user_id, kind, payload, created_at) ON notifications FROM procurement_cancellation_owner;
        REVOKE INSERT (id, aggregate_type, aggregate_id, event_type, tenant_id, payload, headers)
            ON outbox_events FROM procurement_cancellation_owner;
        REVOKE SELECT (non_delivery), INSERT (non_delivery), UPDATE (non_delivery) ON supplier_metrics FROM app_worker;
        ALTER TABLE purchase_orders
            DROP COLUMN reminder_sent_at, DROP COLUMN flagged_at, DROP COLUMN flag_reason,
            DROP COLUMN admin_sla_deadline, DROP COLUMN resolved_by, DROP COLUMN resolved_at,
            DROP COLUMN resolution_reason, DROP COLUMN expired_at, DROP COLUMN lifecycle_event_id;
    """)
