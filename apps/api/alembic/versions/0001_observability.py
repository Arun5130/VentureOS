"""Carry the request trace from verification to the existing outbox header."""
from alembic import op

revision = "0001_observability"
down_revision = "0001_outbox"
branch_labels = None
depends_on = None


def _install_enqueue(*, include_trace: bool) -> None:
    header = "jsonb_strip_nulls(jsonb_build_object('trace_id', nullif(current_setting('app.trace_id', true), '')))"
    headers = header if include_trace else "'{}'::jsonb"
    # Replacement preserves the existing owner and EXECUTE grants.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION public.app_enqueue_verification_result(
            event_id uuid, request_id uuid, supplier_tenant uuid, recipient uuid,
            decision text, decision_reason text
        ) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF public.app_current_user_id() IS NULL OR supplier_tenant IS NULL OR recipient IS NULL
                OR decision NOT IN ('approved', 'rejected') OR decision IS NULL
                OR nullif(btrim(decision_reason), '') IS NULL THEN
                RAISE EXCEPTION 'invalid verification result' USING ERRCODE = '22023';
            END IF;
            INSERT INTO public.outbox_events
                (id, aggregate_type, aggregate_id, event_type, event_version, tenant_id, payload, headers)
            VALUES (event_id, 'verification_request', request_id, 'verification.decided', 1,
                supplier_tenant, jsonb_build_object('user_id', recipient, 'status', decision,
                'reason', decision_reason), {headers});
        END;
        $$;
    """)


def upgrade() -> None:
    _install_enqueue(include_trace=True)


def downgrade() -> None:
    _install_enqueue(include_trace=False)
