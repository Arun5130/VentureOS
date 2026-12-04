"""Create the P1 categories, buyer items, and stock ledger."""
from pathlib import Path

from alembic import op

revision = "0002"
down_revision = "0001_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DROP TABLE stock_movements, inventory_levels, items, category_spec_keys, categories;
        DROP EXTENSION vector;
    """)
