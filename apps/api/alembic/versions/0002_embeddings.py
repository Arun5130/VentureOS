"""Track catalog embedding generations and restrict worker writes."""
from alembic import op

revision = "0002_embeddings"
down_revision = "0002_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE catalog_products ADD COLUMN embedding_revision uuid;
        ALTER TABLE catalog_products ADD COLUMN embedding_model text;

        -- Existing catalog events were kept undispatched until a consumer was configured.
        WITH latest AS (
            SELECT DISTINCT ON (p.id) p.id AS product_id, e.id AS event_id
            FROM catalog_products p JOIN outbox_events e ON e.aggregate_id = p.id
            WHERE p.archived_at IS NULL AND e.tenant_id = p.supplier_tenant_id AND e.aggregate_type = 'product'
              AND e.event_type IN ('catalog.product_created', 'catalog.product_updated')
              AND e.payload ->> 'search_text' = p.search_text
            ORDER BY p.id, e.id DESC
        )
        UPDATE catalog_products p SET embedding_revision = latest.event_id
        FROM latest WHERE p.id = latest.product_id;

        GRANT INSERT (embedding_revision) ON catalog_products TO app_tenant;
        GRANT UPDATE (embedding_revision) ON catalog_products TO app_tenant;
        GRANT SELECT (id, supplier_tenant_id, search_text, archived_at, embedding_revision, embedding_status)
            ON catalog_products TO app_worker;
        GRANT UPDATE (embedding, embedding_model, embedding_status) ON catalog_products TO app_worker;
        CREATE POLICY catalog_embedding_worker_read ON catalog_products FOR SELECT TO app_worker
            USING (archived_at IS NULL);
        CREATE POLICY catalog_embedding_worker_update ON catalog_products FOR UPDATE TO app_worker
            USING (archived_at IS NULL) WITH CHECK (archived_at IS NULL);

        CREATE OR REPLACE FUNCTION public.app_reset_catalog_embedding() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            NEW.embedding := NULL;
            NEW.embedding_model := NULL;
            NEW.embedding_status := 'pending';
            RETURN NEW;
        END;
        $$;

        CREATE FUNCTION public.app_mark_catalog_embedding_failed() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            UPDATE public.catalog_products p SET embedding_status = 'failed'
            FROM public.outbox_events e
            WHERE e.id = NEW.event_id AND e.event_type IN ('catalog.product_created', 'catalog.product_updated')
              AND (p.id, p.supplier_tenant_id, p.embedding_revision) = (e.aggregate_id, e.tenant_id, e.id)
              AND p.archived_at IS NULL AND p.embedding_status = 'pending';
            RETURN NULL;
        END;
        $$;
        REVOKE ALL ON FUNCTION public.app_mark_catalog_embedding_failed() FROM PUBLIC;
        ALTER FUNCTION public.app_mark_catalog_embedding_failed() OWNER TO app_worker;
        CREATE TRIGGER trg_mark_catalog_embedding_failed
            AFTER UPDATE OF status ON outbox_jobs
            FOR EACH ROW WHEN (
                NEW.consumer_name = 'catalog_embedding' AND NEW.status = 'dead' AND OLD.status <> 'dead'
            ) EXECUTE FUNCTION public.app_mark_catalog_embedding_failed();
    """)


def downgrade() -> None:
    op.execute("""
        DROP TRIGGER trg_mark_catalog_embedding_failed ON outbox_jobs;
        DROP FUNCTION public.app_mark_catalog_embedding_failed();
        DROP POLICY catalog_embedding_worker_read ON catalog_products;
        DROP POLICY catalog_embedding_worker_update ON catalog_products;
        REVOKE SELECT (id, supplier_tenant_id, search_text, archived_at, embedding_status)
            ON catalog_products FROM app_worker;
        REVOKE UPDATE (embedding, embedding_status) ON catalog_products FROM app_worker;

        CREATE OR REPLACE FUNCTION public.app_reset_catalog_embedding() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            NEW.embedding := NULL;
            NEW.embedding_status := 'pending';
            RETURN NEW;
        END;
        $$;
        ALTER TABLE catalog_products DROP COLUMN embedding_model, DROP COLUMN embedding_revision;
    """)
