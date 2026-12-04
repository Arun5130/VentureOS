"""Create individual RFQs, invitations, and quote revisions."""
from pathlib import Path

from alembic import op

revision = "0002_rfq"
down_revision = "0002_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DROP TABLE quotes;
        DROP POLICY rfq_tenant_read ON rfqs;
        DROP POLICY invitation_buyer_insert ON rfq_invitations;
        DROP FUNCTION app_is_rfq_supplier(uuid), app_can_invite_supplier(uuid);
        DROP TABLE rfq_invitations, rfqs;
    """)
