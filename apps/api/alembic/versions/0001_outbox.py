"""Add the PostgreSQL wake-up and the admin verification enqueue path."""
from alembic import op

revision = "0001_outbox"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION public.app_notify_outbox() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            PERFORM pg_notify('ventureos_outbox', '');
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_outbox_notify
        AFTER INSERT ON public.outbox_events FOR EACH ROW
        EXECUTE FUNCTION public.app_notify_outbox();

        CREATE FUNCTION public.app_enqueue_verification_result(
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
                (id, aggregate_type, aggregate_id, event_type, event_version, tenant_id, payload)
            VALUES (event_id, 'verification_request', request_id, 'verification.decided', 1,
                supplier_tenant, jsonb_build_object('user_id', recipient, 'status', decision,
                'reason', decision_reason));
        END;
        $$;

        REVOKE ALL ON FUNCTION public.app_enqueue_verification_result(uuid, uuid, uuid, uuid, text, text)
            FROM PUBLIC;
        ALTER FUNCTION public.app_enqueue_verification_result(uuid, uuid, uuid, uuid, text, text)
            OWNER TO app_worker;
        GRANT EXECUTE ON FUNCTION public.app_enqueue_verification_result(uuid, uuid, uuid, uuid, text, text)
            TO app_admin;
    """)


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION public.app_enqueue_verification_result(uuid, uuid, uuid, uuid, text, text);
        DROP TRIGGER trg_outbox_notify ON public.outbox_events;
        DROP FUNCTION public.app_notify_outbox();
    """)
