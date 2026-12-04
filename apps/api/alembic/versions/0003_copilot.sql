CREATE TABLE copilot_sessions (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','closed')),
    token_budget int NOT NULL DEFAULT 20000,
    tokens_used int NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    UNIQUE (id, tenant_id, user_id)
);

CREATE TABLE copilot_messages (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    role text NOT NULL CHECK (role IN ('user','assistant','tool')),
    content text,
    payload jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, session_id, tenant_id, user_id),
    FOREIGN KEY (session_id, tenant_id, user_id) REFERENCES copilot_sessions(id, tenant_id, user_id) ON DELETE CASCADE
);

CREATE TABLE tool_calls (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    message_id uuid NOT NULL,
    tool_name text NOT NULL,
    tool_class text NOT NULL CHECK (tool_class IN ('read','compute','mutate')),
    args jsonb NOT NULL,
    result jsonb,
    status text NOT NULL CHECK (status IN ('success','error','denied')),
    error text,
    latency_ms int NOT NULL,
    trace_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (message_id, session_id, tenant_id, user_id)
        REFERENCES copilot_messages(id, session_id, tenant_id, user_id) ON DELETE CASCADE
);

CREATE TABLE action_approvals (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    action text NOT NULL,
    payload jsonb NOT NULL,
    payload_hash text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','executed','rejected','expired')),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    expires_at timestamptz NOT NULL DEFAULT statement_timestamp() + interval '10 minutes',
    approved_at timestamptz,
    executed_at timestamptz,
    idempotency_key text,
    FOREIGN KEY (session_id, tenant_id, user_id) REFERENCES copilot_sessions(id, tenant_id, user_id) ON DELETE CASCADE
);
CREATE INDEX idx_approvals_pending ON action_approvals(tenant_id, status) WHERE status = 'pending';

DO $$
DECLARE
    tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['copilot_sessions','copilot_messages','tool_calls','action_approvals'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', tbl);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', tbl);
        EXECUTE format('CREATE POLICY actor_rows ON %I TO app_tenant
            USING (tenant_id = app_current_tenant() AND user_id = app_current_user_id())
            WITH CHECK (tenant_id = app_current_tenant() AND user_id = app_current_user_id())', tbl);
        EXECUTE format('CREATE POLICY admin_read ON %I FOR SELECT TO app_admin USING (true)', tbl);
        EXECUTE format('GRANT SELECT ON %I TO app_tenant, app_admin', tbl);
    END LOOP;
END $$;
GRANT INSERT (id, tenant_id, user_id) ON copilot_sessions TO app_tenant;
GRANT INSERT ON copilot_messages, tool_calls TO app_tenant;
GRANT INSERT (id, session_id, tenant_id, user_id, action, payload, payload_hash),
      UPDATE (status, approved_at, executed_at, idempotency_key) ON action_approvals TO app_tenant;

-- A decided approval stays consumed, including for direct writes by the tenant role.
CREATE FUNCTION app_guard_approval_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'pending' OR NEW.status = 'pending' THEN
        RAISE EXCEPTION 'Approval has already been decided or decision is missing' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_approval_transition BEFORE UPDATE OF status ON action_approvals
    FOR EACH ROW EXECUTE FUNCTION app_guard_approval_transition();
