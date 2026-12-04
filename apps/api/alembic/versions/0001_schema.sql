CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS citext;
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
-- PostGIS deliberately absent (ADR-0013). vector arrives in 0002.

CREATE FUNCTION app_current_tenant() RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid
$$;
CREATE FUNCTION app_current_user_id() RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('app.user_id', true), '')::uuid
$$;

CREATE FUNCTION app_haversine_km(
    lat1 double precision, lng1 double precision,
    lat2 double precision, lng2 double precision
) RETURNS double precision
LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS $$
SELECT 6371.0088 * 2 * asin(sqrt(least(1.0, greatest(0.0,
    pow(sin(radians(lat2 - lat1) / 2.0), 2)
    + cos(radians(lat1)) * cos(radians(lat2)) * pow(sin(radians(lng2 - lng1) / 2.0), 2)
))));
$$;

CREATE FUNCTION prevent_append_only_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'append-only table: % cannot be modified', TG_TABLE_NAME;
END;
$$;

-- tenants: private; supplier address/location/GSTIN live on supplier_profiles (0002)
CREATE TABLE tenants (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    can_buy boolean NOT NULL DEFAULT true,
    can_supply boolean NOT NULL DEFAULT false,
    currency char(3) NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
    timezone text NOT NULL DEFAULT 'Asia/Kolkata',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id uuid PRIMARY KEY,
    email citext NOT NULL UNIQUE,
    password_hash text NOT NULL,
    display_name text NOT NULL,
    is_platform_admin boolean NOT NULL DEFAULT false,
    password_changed_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE memberships (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('owner','buyer','supplier')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, user_id)
);

CREATE TABLE auth_refresh_tokens (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tenant_id uuid REFERENCES tenants(id) ON DELETE CASCADE,  -- NULL for platform admin sessions
    family_id uuid NOT NULL,
    token_hash text NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    replaced_by_id uuid REFERENCES auth_refresh_tokens(id),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_refresh_family ON auth_refresh_tokens(family_id);

CREATE TABLE auth_links (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('invite','reset')),
    tenant_id uuid REFERENCES tenants(id) ON DELETE CASCADE,
    target_user_id uuid REFERENCES users(id) ON DELETE CASCADE,
    role text CHECK (role IN ('owner','buyer','supplier')),
    token_hash text NOT NULL UNIQUE,
    created_by uuid NOT NULL REFERENCES users(id),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    consumed_by uuid REFERENCES users(id),
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (
        (kind = 'invite' AND tenant_id IS NOT NULL AND role IS NOT NULL AND target_user_id IS NULL)
        OR (kind = 'reset' AND target_user_id IS NOT NULL AND tenant_id IS NULL AND role IS NULL)
    )
);

CREATE TABLE verification_requests (
    id uuid PRIMARY KEY,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
    requested_by uuid NOT NULL REFERENCES users(id),
    reviewed_by uuid REFERENCES users(id),
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    reviewed_at timestamptz
);
CREATE UNIQUE INDEX uq_verification_pending ON verification_requests(supplier_tenant_id) WHERE status = 'pending';

CREATE TABLE audit_log (
    id uuid PRIMARY KEY,
    tenant_id uuid,
    actor_user_id uuid,
    actor_kind text NOT NULL,
    action text NOT NULL,
    entity_type text NOT NULL,
    entity_id uuid,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    trace_id text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_audit_entity ON audit_log(entity_type, entity_id);
CREATE TRIGGER trg_audit_log_append_only
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION prevent_append_only_mutation();

-- Outbox: immutable event log + per-consumer jobs (ADR-0014)
CREATE TABLE outbox_events (
    id uuid PRIMARY KEY,
    aggregate_type text NOT NULL,
    aggregate_id uuid NOT NULL,
    event_type text NOT NULL,
    event_version int NOT NULL DEFAULT 1,
    tenant_id uuid,
    payload jsonb NOT NULL,
    headers jsonb NOT NULL DEFAULT '{}'::jsonb,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    dispatched_at timestamptz,
    dispatch_attempts int NOT NULL DEFAULT 0,
    last_error text
);
CREATE INDEX idx_outbox_undispatched ON outbox_events(id) WHERE dispatched_at IS NULL;

CREATE TABLE outbox_jobs (
    id uuid PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES outbox_events(id) ON DELETE CASCADE,
    consumer_name text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','succeeded','dead')),
    attempts int NOT NULL DEFAULT 0,
    max_attempts int NOT NULL DEFAULT 5,
    available_at timestamptz NOT NULL DEFAULT now(),
    locked_by text,
    locked_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    completed_at timestamptz,
    dead_lettered_at timestamptz,
    UNIQUE (event_id, consumer_name)
);
CREATE INDEX idx_outbox_jobs_claim ON outbox_jobs(status, available_at, id) WHERE status = 'pending';
CREATE INDEX idx_outbox_jobs_stale_running ON outbox_jobs(locked_at) WHERE status = 'running';
CREATE INDEX idx_outbox_jobs_dead ON outbox_jobs(dead_lettered_at) WHERE status = 'dead';

CREATE TABLE processed_events (
    consumer_name text NOT NULL,
    event_id uuid NOT NULL,
    processed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer_name, event_id)
);

CREATE TABLE idempotency_keys (
    tenant_id uuid REFERENCES tenants(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint text NOT NULL,
    key text NOT NULL,
    request_hash text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','completed')),
    response_status int,
    response_body jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE NULLS NOT DISTINCT (user_id, tenant_id, endpoint, key)
);

CREATE TABLE notifications (
    id uuid PRIMARY KEY,
    tenant_id uuid,
    user_id uuid,
    kind text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    read_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_notifications_user ON notifications(user_id, created_at) WHERE read_at IS NULL;
