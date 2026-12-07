"""Allow the tenant role to account for usage in its own Copilot sessions."""

from alembic import op

revision = "0003_copilot_budget"
down_revision = "0003_message_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_copilot_session_usage",
        "copilot_sessions",
        "tokens_used >= 0 AND tokens_used <= token_budget",
    )
    op.execute("GRANT UPDATE (tokens_used) ON copilot_sessions TO app_tenant")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (tokens_used) ON copilot_sessions FROM app_tenant")
    op.drop_constraint("ck_copilot_session_usage", "copilot_sessions", type_="check")
