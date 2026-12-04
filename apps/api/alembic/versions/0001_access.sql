-- The deployment provisions these four isolated login roles before migrations.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO app_auth, app_tenant, app_admin, app_worker;

DO $$
DECLARE
    table_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'tenants', 'users', 'memberships', 'auth_refresh_tokens', 'auth_links',
        'verification_requests', 'audit_log', 'outbox_events', 'outbox_jobs',
        'processed_events', 'idempotency_keys', 'notifications'
    ] LOOP
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', table_name);
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', table_name);
    END LOOP;
END;
$$;

GRANT SELECT ON tenants, memberships TO app_tenant;
GRANT SELECT, INSERT ON verification_requests TO app_tenant;
GRANT INSERT ON audit_log TO app_tenant;
GRANT SELECT, INSERT, UPDATE ON idempotency_keys TO app_tenant;
GRANT SELECT, UPDATE ON notifications TO app_tenant;

GRANT SELECT, INSERT ON tenants, memberships TO app_auth;
GRANT SELECT, INSERT, UPDATE ON users, auth_links, auth_refresh_tokens TO app_auth;
GRANT INSERT ON audit_log TO app_auth;

GRANT SELECT, INSERT, UPDATE, DELETE ON tenants, memberships TO app_admin;
GRANT SELECT, UPDATE ON verification_requests, outbox_jobs TO app_admin;
GRANT SELECT, INSERT ON audit_log TO app_admin;
GRANT SELECT ON outbox_events, processed_events TO app_admin;
GRANT SELECT, INSERT, UPDATE ON notifications, idempotency_keys TO app_admin;

GRANT INSERT ON audit_log, notifications TO app_worker;
GRANT SELECT, INSERT ON outbox_events, processed_events TO app_worker;
GRANT UPDATE (dispatched_at, dispatch_attempts, last_error) ON outbox_events TO app_worker;
GRANT SELECT, INSERT, UPDATE ON outbox_jobs TO app_worker;

CREATE POLICY tenant_self_select ON tenants FOR SELECT TO app_tenant
    USING (id = app_current_tenant());
CREATE POLICY tenant_auth_select ON tenants FOR SELECT TO app_auth
    USING (id = app_current_tenant());
CREATE POLICY tenant_auth_signup ON tenants FOR INSERT TO app_auth
    WITH CHECK (id = app_current_tenant());
CREATE POLICY tenant_admin_all ON tenants FOR ALL TO app_admin
    USING (true) WITH CHECK (true);

CREATE POLICY membership_self_select ON memberships FOR SELECT TO app_tenant
    USING (user_id = app_current_user_id());
CREATE POLICY membership_auth_select ON memberships FOR SELECT TO app_auth
    USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id());
CREATE POLICY membership_auth_insert ON memberships FOR INSERT TO app_auth
    WITH CHECK (tenant_id = app_current_tenant() AND user_id = app_current_user_id());
CREATE POLICY membership_admin_all ON memberships FOR ALL TO app_admin
    USING (true) WITH CHECK (true);

-- The auth service must find a login or a token before setting tenant context.
CREATE POLICY users_auth_rw ON users FOR ALL TO app_auth
    USING (true) WITH CHECK (true);
CREATE POLICY refresh_tokens_auth_rw ON auth_refresh_tokens FOR ALL TO app_auth
    USING (true) WITH CHECK (true);
CREATE POLICY auth_links_auth_rw ON auth_links FOR ALL TO app_auth
    USING (true) WITH CHECK (true);

CREATE POLICY verification_tenant_read ON verification_requests FOR SELECT TO app_tenant
    USING (supplier_tenant_id = app_current_tenant());
CREATE POLICY verification_tenant_submit ON verification_requests FOR INSERT TO app_tenant
    WITH CHECK (supplier_tenant_id = app_current_tenant() AND requested_by = app_current_user_id()
                AND status = 'pending' AND reviewed_by IS NULL AND reviewed_at IS NULL AND reason IS NULL);
CREATE POLICY verification_admin_read ON verification_requests FOR SELECT TO app_admin
    USING (true);
CREATE POLICY verification_admin_review ON verification_requests FOR UPDATE TO app_admin
    USING (true) WITH CHECK (true);

CREATE POLICY audit_tenant_insert ON audit_log FOR INSERT TO app_tenant
    WITH CHECK (tenant_id = app_current_tenant() AND actor_user_id = app_current_user_id());
CREATE POLICY audit_auth_insert ON audit_log FOR INSERT TO app_auth
    WITH CHECK (tenant_id IS NOT DISTINCT FROM app_current_tenant()
                AND actor_user_id IS NOT DISTINCT FROM app_current_user_id());
CREATE POLICY audit_admin_read ON audit_log FOR SELECT TO app_admin USING (true);
CREATE POLICY audit_admin_insert ON audit_log FOR INSERT TO app_admin
    WITH CHECK (actor_user_id = app_current_user_id());
CREATE POLICY audit_worker_insert ON audit_log FOR INSERT TO app_worker WITH CHECK (true);

CREATE POLICY outbox_events_worker_rw ON outbox_events FOR ALL TO app_worker
    USING (true) WITH CHECK (true);
CREATE POLICY outbox_events_admin_read ON outbox_events FOR SELECT TO app_admin USING (true);
CREATE POLICY outbox_jobs_worker_rw ON outbox_jobs FOR ALL TO app_worker
    USING (true) WITH CHECK (true);
CREATE POLICY outbox_jobs_admin_read ON outbox_jobs FOR SELECT TO app_admin USING (true);
CREATE POLICY outbox_jobs_admin_update ON outbox_jobs FOR UPDATE TO app_admin
    USING (true) WITH CHECK (true);
CREATE POLICY processed_events_worker_rw ON processed_events FOR ALL TO app_worker
    USING (true) WITH CHECK (true);
CREATE POLICY processed_events_admin_read ON processed_events FOR SELECT TO app_admin USING (true);

CREATE POLICY idempotency_tenant_rw ON idempotency_keys FOR ALL TO app_tenant
    USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id())
    WITH CHECK (tenant_id = app_current_tenant() AND user_id = app_current_user_id());
CREATE POLICY idempotency_admin_tenantless_rw ON idempotency_keys FOR ALL TO app_admin
    USING (tenant_id IS NULL AND user_id = app_current_user_id())
    WITH CHECK (tenant_id IS NULL AND user_id = app_current_user_id());

CREATE POLICY notifications_tenant_read ON notifications FOR SELECT TO app_tenant
    USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id());
CREATE POLICY notifications_tenant_update ON notifications FOR UPDATE TO app_tenant
    USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id())
    WITH CHECK (tenant_id = app_current_tenant() AND user_id = app_current_user_id());
CREATE POLICY notifications_admin_rw ON notifications FOR ALL TO app_admin
    USING (true) WITH CHECK (true);
CREATE POLICY notifications_worker_create ON notifications FOR INSERT TO app_worker
    WITH CHECK (true);

CREATE FUNCTION public.app_enqueue_outbox_event(
    event_id uuid,
    event_aggregate_type text,
    event_aggregate_id uuid,
    event_name text,
    version integer,
    event_payload jsonb,
    event_headers jsonb DEFAULT '{}'::jsonb
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant uuid := public.app_current_tenant();
BEGIN
    IF tenant IS NULL OR public.app_current_user_id() IS NULL THEN
        RAISE EXCEPTION 'tenant and user context required' USING ERRCODE = '42501';
    END IF;

    INSERT INTO public.outbox_events (
        id, aggregate_type, aggregate_id, event_type, event_version, tenant_id, payload, headers
    ) VALUES (
        event_id, event_aggregate_type, event_aggregate_id, event_name, version, tenant,
        event_payload, event_headers
    );
END;
$$;
REVOKE ALL ON FUNCTION public.app_enqueue_outbox_event(uuid, text, uuid, text, integer, jsonb, jsonb)
    FROM PUBLIC;
ALTER FUNCTION public.app_enqueue_outbox_event(uuid, text, uuid, text, integer, jsonb, jsonb)
    OWNER TO app_worker;
GRANT EXECUTE ON FUNCTION public.app_enqueue_outbox_event(uuid, text, uuid, text, integer, jsonb, jsonb)
    TO app_tenant;
