"""Store actor-bound Copilot conversations and approvals."""
from pathlib import Path

from alembic import op

revision = "0003_copilot"
down_revision = "0002_counters"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM copilot_sessions) THEN
                RAISE EXCEPTION 'Cannot remove Copilot schema while sessions exist';
            END IF;
        END $$;
        DROP TABLE tool_calls, action_approvals, copilot_messages, copilot_sessions;
        DROP FUNCTION app_guard_approval_transition();
    """)
