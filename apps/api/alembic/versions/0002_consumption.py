"""Preserve the business timestamp on manual and imported stock movements."""
from alembic import op

revision = "0002_consumption"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE stock_movements ADD COLUMN occurred_at timestamptz;
        -- The migration holds the table lock while it backfills existing rows.
        ALTER TABLE stock_movements DISABLE TRIGGER trg_stock_movements_append_only;
        UPDATE stock_movements SET occurred_at = created_at;
        ALTER TABLE stock_movements ENABLE TRIGGER trg_stock_movements_append_only;
        ALTER TABLE stock_movements ALTER COLUMN occurred_at SET DEFAULT now();
        ALTER TABLE stock_movements ALTER COLUMN occurred_at SET NOT NULL;
        CREATE INDEX idx_movements_item_occurred_at ON stock_movements(item_id, occurred_at);
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX idx_movements_item_occurred_at;
        ALTER TABLE stock_movements DROP COLUMN occurred_at;
    """)
