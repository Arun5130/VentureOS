"""Persist FairMatch pools, private commitments and allocations, and pooled procurement."""
from pathlib import Path

from alembic import op

revision = "0004_fairmatch"
down_revision = "0003_copilot_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute(Path(__file__).with_name("0004_fairmatch_down.sql").read_text(encoding="utf-8"))
