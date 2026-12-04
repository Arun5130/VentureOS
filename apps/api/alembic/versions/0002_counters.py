"""Persist non-binding counter-offer recommendations."""
from pathlib import Path

from alembic import op

revision = "0002_counters"
down_revision = "0002_po_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM counter_recommendations) THEN
                RAISE EXCEPTION 'Cannot remove the counter-offer schema while recommendations exist';
            END IF;
        END;
        $$;
        DROP FUNCTION app_sent_counter_offers(uuid[]);
        DROP TABLE counter_recommendations;
        ALTER TABLE quotes DROP CONSTRAINT uq_quotes_rfq_supplier_id;
    """)
