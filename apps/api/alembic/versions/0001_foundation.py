"""Create the identity and platform foundation."""
from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    for filename in ("0001_schema.sql", "0001_access.sql"):
        op.execute(Path(__file__).with_name(filename).read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION public.app_enqueue_outbox_event(uuid, text, uuid, text, integer, jsonb, jsonb);
        DROP TABLE notifications, idempotency_keys, processed_events, outbox_jobs,
            outbox_events, audit_log, verification_requests, auth_links, auth_refresh_tokens,
            memberships, users, tenants;
        DROP FUNCTION prevent_append_only_mutation(), app_current_tenant(), app_current_user_id(),
            app_haversine_km(double precision, double precision, double precision, double precision);
    """)
