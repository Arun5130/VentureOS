"""Create supplier profiles, the catalog, price tiers, and the hold schema."""
from pathlib import Path

from alembic import op

revision = "0002_catalog"
down_revision = "0002_consumption"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DROP TRIGGER trg_supplier_badge_on_review ON verification_requests;
        DROP TABLE stock_holds, price_tiers, catalog_products, supplier_profiles;
        DROP FUNCTION app_reset_catalog_embedding(), app_sync_supplier_badge();
    """)
