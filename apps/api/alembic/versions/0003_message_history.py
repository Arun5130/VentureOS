"""Index messages for paginated Copilot session history."""

from alembic import op

revision = "0003_message_history"
down_revision = "0003_copilot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("idx_copilot_messages_history", "copilot_messages", ["session_id", "created_at", "id"])


def downgrade() -> None:
    op.drop_index("idx_copilot_messages_history", table_name="copilot_messages")
