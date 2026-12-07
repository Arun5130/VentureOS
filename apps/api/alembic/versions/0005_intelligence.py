"""Store tenant-scoped weekly forecasts and advisory reorders."""
from pathlib import Path

from alembic import op

revision = "0005_intelligence"
down_revision = "0004_fairmatch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM forecasts) OR EXISTS (SELECT 1 FROM reorder_recommendations) THEN
                RAISE EXCEPTION 'Cannot remove intelligence while forecasts or recommendations exist';
            END IF;
        END;
        $$;
        DROP POLICY intelligence_levels_worker ON inventory_levels;
        DROP POLICY intelligence_movements_worker ON stock_movements;
        DROP POLICY intelligence_orders_worker ON purchase_orders;
        DROP POLICY intelligence_budgets_worker ON rfqs;
        DROP POLICY intelligence_tiers_worker ON price_tiers;
        REVOKE SELECT (tenant_id, item_id, quantity) ON inventory_levels FROM app_worker;
        REVOKE SELECT (id, tenant_id, item_id, kind, quantity, occurred_at, created_at) ON stock_movements FROM app_worker;
        REVOKE SELECT (name) ON items FROM app_worker;
        REVOKE SELECT (timezone, can_buy) ON tenants FROM app_worker;
        REVOKE SELECT (buyer_item_id, quantity) ON purchase_orders FROM app_worker;
        REVOKE SELECT ON price_tiers FROM app_worker;
        DROP INDEX idx_planning_consumption, idx_planning_open_orders, idx_planning_budget;
        DROP TABLE reorder_recommendations, forecasts;
    """)
