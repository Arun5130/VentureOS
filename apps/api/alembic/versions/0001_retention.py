"""Allow the dedicated maintenance login to prune expired outbox records."""
from alembic import op

revision = "0001_retention"
down_revision = "0001_observability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        GRANT USAGE ON SCHEMA public TO outbox_maintenance, outbox_retention_owner;
        GRANT SELECT, DELETE ON public.outbox_events, public.outbox_jobs, public.processed_events
            TO outbox_retention_owner;
        -- PostgreSQL row locks require UPDATE privileges. The RLS checks deny writes.
        GRANT UPDATE (dispatched_at) ON public.outbox_events TO outbox_retention_owner;
        GRANT UPDATE (locked_at) ON public.outbox_jobs TO outbox_retention_owner;
        CREATE POLICY outbox_events_retention_select ON public.outbox_events
            FOR SELECT TO outbox_retention_owner USING (true);
        CREATE POLICY outbox_events_retention_lock ON public.outbox_events
            FOR UPDATE TO outbox_retention_owner USING (true) WITH CHECK (false);
        CREATE POLICY outbox_events_retention_delete ON public.outbox_events
            FOR DELETE TO outbox_retention_owner USING (true);
        CREATE POLICY outbox_jobs_retention_select ON public.outbox_jobs
            FOR SELECT TO outbox_retention_owner USING (true);
        CREATE POLICY outbox_jobs_retention_lock ON public.outbox_jobs
            FOR UPDATE TO outbox_retention_owner USING (true) WITH CHECK (false);
        CREATE POLICY outbox_jobs_retention_delete ON public.outbox_jobs
            FOR DELETE TO outbox_retention_owner USING (true);
        CREATE POLICY processed_events_retention_select ON public.processed_events
            FOR SELECT TO outbox_retention_owner USING (true);
        CREATE POLICY processed_events_retention_delete ON public.processed_events
            FOR DELETE TO outbox_retention_owner USING (true);
        CREATE INDEX idx_processed_events_event_id ON public.processed_events(event_id);

        CREATE FUNCTION public.app_prune_outbox(p_limit integer)
        RETURNS TABLE (events_examined bigint, events_removed bigint, jobs_removed bigint, markers_removed bigint)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            candidate_id uuid;
            removed bigint;
            succeeded_cutoff timestamptz := statement_timestamp() - 30 * interval '24 hours';
            dead_cutoff timestamptz := statement_timestamp() - 90 * interval '24 hours';
        BEGIN
            IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
                RAISE EXCEPTION 'batch size must be between 1 and 1000' USING ERRCODE = '22023';
            END IF;
            events_examined := 0;
            events_removed := 0;
            jobs_removed := 0;
            markers_removed := 0;

            FOR candidate_id IN
                SELECT e.id FROM public.outbox_events e
                WHERE e.dispatched_at IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM public.outbox_jobs j WHERE j.event_id = e.id AND (
                          (j.status = 'succeeded' AND j.completed_at <= succeeded_cutoff)
                          OR (j.status = 'dead' AND j.dead_lettered_at <= dead_cutoff)
                      )
                  )
                ORDER BY e.id LIMIT p_limit FOR UPDATE OF e SKIP LOCKED
            LOOP
                events_examined := events_examined + 1;

                WITH expired_jobs AS (
                    SELECT id FROM public.outbox_jobs WHERE event_id = candidate_id AND (
                        (status = 'succeeded' AND completed_at <= succeeded_cutoff)
                        OR (status = 'dead' AND dead_lettered_at <= dead_cutoff)
                    )
                    FOR UPDATE SKIP LOCKED
                )
                DELETE FROM public.outbox_jobs j USING expired_jobs expired WHERE j.id = expired.id;
                GET DIAGNOSTICS removed = ROW_COUNT;
                jobs_removed := jobs_removed + removed;

                IF removed > 0 AND NOT EXISTS (
                    SELECT 1 FROM public.outbox_jobs WHERE event_id = candidate_id
                ) THEN
                    DELETE FROM public.processed_events WHERE event_id = candidate_id;
                    GET DIAGNOSTICS removed = ROW_COUNT;
                    markers_removed := markers_removed + removed;
                    DELETE FROM public.outbox_events WHERE id = candidate_id;
                    events_removed := events_removed + 1;
                END IF;
            END LOOP;

            RETURN NEXT;
        END;
        $$;
        REVOKE ALL ON FUNCTION public.app_prune_outbox(integer) FROM PUBLIC;
        ALTER FUNCTION public.app_prune_outbox(integer) OWNER TO outbox_retention_owner;
        GRANT EXECUTE ON FUNCTION public.app_prune_outbox(integer) TO outbox_maintenance;
    """)


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION public.app_prune_outbox(integer);
        DROP INDEX public.idx_processed_events_event_id;
        DROP POLICY processed_events_retention_delete ON public.processed_events;
        DROP POLICY processed_events_retention_select ON public.processed_events;
        DROP POLICY outbox_jobs_retention_delete ON public.outbox_jobs;
        DROP POLICY outbox_jobs_retention_lock ON public.outbox_jobs;
        DROP POLICY outbox_jobs_retention_select ON public.outbox_jobs;
        DROP POLICY outbox_events_retention_delete ON public.outbox_events;
        DROP POLICY outbox_events_retention_lock ON public.outbox_events;
        DROP POLICY outbox_events_retention_select ON public.outbox_events;
        REVOKE UPDATE (locked_at) ON public.outbox_jobs FROM outbox_retention_owner;
        REVOKE UPDATE (dispatched_at) ON public.outbox_events FROM outbox_retention_owner;
        REVOKE SELECT, DELETE ON public.outbox_events, public.outbox_jobs, public.processed_events
            FROM outbox_retention_owner;
        REVOKE USAGE ON SCHEMA public FROM outbox_maintenance, outbox_retention_owner;
    """)
