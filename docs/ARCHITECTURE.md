# VentureOS — ARCHITECTURE.md v1.0.1 (Consolidated)

**Status:** consolidated baseline against REQUIREMENTS v1.2.1. Merges Architecture v1.0 with the v1.0.1 corrections; where they conflict, v1.0.1 wins. Changelog in §12. Freeze rule active.

## 1. System shape

**Modular monolith + transactional outbox + polling workers.** One FastAPI deployment, one Next.js app, one Postgres, one Redis. No Kafka in MVP. No PostGIS (ADR-0013).

```
Next.js (same-origin /api rewrite)
        │  Bearer access JWT + CSRF cookie on refresh
        ▼
FastAPI ── auth/tenancy middleware ── module routers
        │                                │
        │                     service functions (only cross-module door)
        ▼                                ▼
Postgres (RLS, outbox in same tx)   Redis (cache, rate limit, session locks)
        │
        ▼  LISTEN/NOTIFY wake-up + polling SKIP LOCKED
Workers: dispatcher · embeddings · pool matcher · expiry sweeps · notifications · forecasting
```

**Module law (ADR-0001/0010):** a module owns its tables. Other modules call its `service.py` or consume its events. FairMatch creates pool RFQs **only** via `procurement.create_pool_rfq()` and solo fallbacks via `procurement.create_solo_rfqs_from_commitments()`. Import-linter enforces this in CI (FR-OPS-04).

| Module | Owns | May call |
|---|---|---|
| identity | tenants/users/memberships/auth_links/refresh/verification | audit |
| business | categories/items/levels/movements | — |
| suppliers | profiles/catalog/tiers/holds/metrics | business (read), audit |
| procurement | rfqs/quotes/counters/POs/receipts | suppliers (hold/receive), business (ledger), audit |
| fairmatch | pools/commitments/allocations | **procurement service**, suppliers (read), audit |
| intelligence | forecasts/reorder recs | business (read), suppliers (metrics read) |
| copilot | sessions/messages/tool_calls/approvals | **all services via registered tools only** |
| platform | outbox/jobs/processed/idempotency/audit/notifications | — |

The Import Linter contracts check the direct imports in this table. Domain calls enter through the destination's `service.py`. Copilot makes those calls from `copilot.tools`. The contracts also list the shared platform facilities used by identity. Database grants and integration tests enforce ownership and write permissions at runtime.

## 2. ADR register

**ADR-0001 — Modular monolith + module law.** *Accepted.* Context: solo dev, 100-tenant MVP. Decision: one deployment, one DB, module-owned tables, service/event boundaries. Consequence: no distributed transactions; extraction later possible. FR: NFR-12, OPS-04.

**ADR-0002 — Copilot orchestrator + tool registry.** *Accepted.* Decision: one orchestration layer owns LLM calls; tools wrap permission-checked service functions; read/compute/mutate classes; two-phase hash-bound approvals; ≤10 calls/turn; numbers only from payloads. Consequence: no engine calls LLM directly; manual fallback mandatory. FR: COP-01…09.

**ADR-0003 — Tenancy + RLS classes.** *Accepted.* Decision: tenant-private, marketplace-readable, and document/pool-scoped policies; non-owner DB roles; `FORCE ROW LEVEL SECURITY`; tenant/user context via `SET LOCAL app.tenant_id` and `app.user_id`. Privileged policies are explicitly `TO app_auth`, `TO app_admin`, or `TO app_worker`; no session-variable actor bypass exists, and `app_tenant` is never a member of a privileged role. Party checks use `SECURITY DEFINER` helpers that query only join tables (no policy recursion). Consequence: service-layer authz primary, RLS defense-in-depth. FR: FND-07, FM-10.

**ADR-0004 — Same-origin auth + CSRF.** *Accepted.* Decision: refresh cookie `SameSite=Strict; Secure; httpOnly`; CSRF double-submit cookie + `X-CSRF-Token` on refresh/cookie-auth mutations; access JWT in memory; Idempotency-Key exempt on auth. FR: FND-02/03, LD-12.

**ADR-0005 — Postgres outbox, no Kafka MVP.** *Accepted.* Decision: outbox row in same tx; polling worker `FOR UPDATE SKIP LOCKED`; LISTEN/NOTIFY wake-up only; `processed_events` idempotency; versioned contracts allow later Kafka adapter. Removal: Kafka infra. FR: FND-09, NFR-05. Superseded in mechanics by ADR-0014 (per-consumer jobs); decision unchanged.

**ADR-0006 — Stock holds, quotes never hold.** *Accepted.* Decision: `available = on_hand − reserved_qty`; `reserved_qty` is an atomic cache of active `stock_holds`; individual accept = conditional UPDATE + hold + PO in one tx; insufficient stock → 409; pool hold only for selected quote with TTL. FR: SUP-05, PRC-05, FM-06.

**ADR-0007 — Deterministic scoring v1 + reliability prior.** *Accepted.* Decision: hard filters → weighted normalized score; ex-GST per-base-unit price; reliability `(on_time + 3.5)/(terminal + 5)`; per-factor explanation; LTR deferred. FR: PRC-03, INT-04.

**ADR-0008 — FairMatch all-or-nothing + N POs.** *Accepted.* Decision: pool quote may cover ≤ pooled total; tier on quoted qty; pro-rata + largest remainder + min_qty gate; all buyers approve → N POs; buyer cancel of pool POs disabled. FR: FM-03…09.

**ADR-0009 — Minimal GST + precision; equal removal.** *Accepted.* Decision: unit_price `NUMERIC(14,4)`, qty `(14,3)`, totals 2 dp ROUND_HALF_UP; ex-GST; rate enum; GSTIN optional; no filing. **Removal: 3 Grafana dashboards → 1.** FR: PRC-08, OPS-01, LD-19/22.

**ADR-0010 — FairMatch→procurement service call.** *Accepted.* Decision: FM never writes PRC tables; pool RFQs created by procurement service; import-linter rule. FR: FM-04, OPS-04.

**ADR-0011 — Pool lifecycle corrections.** *Accepted.* Decision: lock = ≥2 buyers AND Σ desired ≥ min compatible MOQ; 72 h is deadline not trigger; pool RFQ 48 h; no eligible/holdable quote → expire + solo fallback; hold fail → next-best; flagged PO 7 d admin SLA → `closed_unresolved`, hold released, no penalty. FR: FM-03/04/06, PRC-07.

**ADR-0012 — Admin reset safeguards.** *Accepted.* Decision: platform_admin reset requires audit entry + out-of-band identity verification runbook (two-channel confirmation before link issuance); single-use 24 h link. FR: FND-06/10.

**ADR-0013 — Haversine over PostGIS.** *Accepted.* Context: 25 km radius matching at MVP scale (≤5k products). Decision: `app_haversine_km(lat1,lng1,lat2,lng2)` SQL IMMUTABLE + lat/lng CHECKs + btree(lat,lng) prefilter. **Removal: PostGIS extension + GiST geo indexes.** Consequence: exact scan fine at 5k rows; bounding-box/H3 later if scale demands. FR: FM-02.

**ADR-0014 — Per-consumer outbox jobs.** *Accepted.* Decision: `outbox_events` immutable log; dispatcher fans out to `outbox_jobs`; workers claim via short `SKIP LOCKED` tx, commit, then call providers; finalize in separate tx. Dead-letter `status='dead'` after `max_attempts=5`, exponential backoff; stale `running` reclaimed after 10 min. Retention: succeeded jobs/events 30 d, dead 90 d. FR: FND-09, NFR-05.

**ADR-0015 — Unit families, allocation step, item archive.** *Accepted.* Decision: base units kg/L/unit (g/ml/bag are input units converted at write; bag via pack_size); `allocation_step` per category/product recorded on allocations; items soft-delete (`archived_at`), no hard-delete endpoint; movement sign CHECK (receipt > 0, consumption < 0, adjustment ≠ 0). **Removal: g/ml as base units + hard-delete endpoint.** FR: CTX-01/02, FM-05.

## 3. Auth, tenancy, CSRF

**Tokens.** Access JWT 10 min, claims `sub, tenant_id, role, exp, jti`, held in memory. Refresh 30 d, rotating, httpOnly `ventureos_refresh`, `SameSite=Strict; Secure; Path=/api/auth`. CSRF cookie `ventureos_csrf` (readable) + `X-CSRF-Token` header required on `/auth/refresh`, logout, and any cookie-auth mutation. Token-family reuse detection revokes family.

Each opaque refresh token records its active tenant and is stored as a SHA-256 digest. Replacements retain the family's original 30-day expiry. On rotation, verify current membership and issue the access token with the stored tenant and current role. Reject refresh if membership has been removed. A tenant switch requires a bearer token and CSRF-protected refresh cookie for the same user and current tenant. It verifies the target membership and binds the replacement to that tenant. Refresh, switch, and logout serialize session writes on the user row. Tenantless sessions require current platform-admin authorization.

The CSRF value is a keyed digest of the current refresh token. The browser sends the readable cookie value in the CSRF header. Login can select a membership by tenant ID or request platform administration explicitly. When neither is supplied, the API uses the user's earliest membership, with tenant ID breaking ties. Logout revokes the refresh family and clears its cookies. Previously issued access tokens retain their 10-minute expiry and still require a current role on every request.

Redis enforces one-minute request budgets for credential and recovery endpoints. Login checks both the client-address budget and a case-normalized account budget in one atomic operation. The API takes client addresses from the ASGI server, which accepts forwarded addresses only from configured trusted proxies. Redis keys use keyed digests for account and address identifiers. Exhausted budgets return 429 and `Retry-After`. If Redis is unavailable, limited operations return 503, logout remains available, and readiness fails.

**Tenant resolution.** Never trust a client tenant header. Active tenant comes from the access claim, **re-verified against memberships every request**. `POST /auth/switch-tenant` reissues tokens. Tenant transactions set `SET LOCAL app.tenant_id` and `app.user_id`; these settings select tenant/user rows only and never grant a role bypass. Auth transactions use `app_auth`; platform administration uses the separately credentialed `app_admin`; workers use `app_worker`. The API's `app_tenant` login is not granted membership in any of these roles.

**DB roles.** `app_auth` (restricted signup/login/invite/reset identity work), `app_tenant` (RLS-enforced tenant/marketplace/document access), `app_admin` (platform administration), and `app_worker` (outbox + job context). Each role has explicit table grants and role-targeted RLS policies; `app_tenant` cannot `SET ROLE` to a privileged role. Tables are owned by the migrator role and use `FORCE ROW LEVEL SECURITY`. App code never connects as superuser or table owner. See [GRANTS.md](./GRANTS.md) for all 0001 table grants.

Tenant mutations still emit transactional outbox events without table access: `app_tenant` may execute only the narrow `app_enqueue_outbox_event(...)` SECURITY DEFINER function, owned by `app_worker`, with a fixed `search_path`. It derives the event tenant from the transaction context and inserts the event in the caller's transaction; `app_tenant` receives no direct outbox-table privileges.

**RLS classes.**

| Class | Tables | Rule |
|---|---|---|
| Tenant-private | tenants, items, inventory_levels, stock_movements, forecasts, reorder_recommendations, copilot_*, action_approvals, idempotency_keys | `TO app_tenant`: tenant/user predicate; `TO app_admin`: separate admin policy |
| Identity | users, memberships, auth_refresh_tokens, auth_links | restricted policies `TO app_auth`; memberships additionally self-readable by `app_tenant`; no `app_tenant` access to users, refresh tokens, or auth links |
| Marketplace-readable | supplier_profiles, catalog_products, price_tiers | `TO app_tenant` reads profiles and active products and tiers. Suppliers write their own catalog. The owning supplier and admin can read archived rows. |
| Document/pool-scoped | rfqs, rfq_invitations, quotes, purchase_orders, goods_receipts, stock_holds, demand_pools, pool_commitments, pool_allocations | `TO app_tenant` party checks via `SECURITY DEFINER` helpers; separate `TO app_admin` policy; pool RFQs visible to committed buyers + invited suppliers; **supplier projection strips buyer identities** (FR-FM-10) |
| Platform | outbox_events, outbox_jobs, processed_events, audit_log, notifications, verification_requests | explicit `TO app_tenant` / `TO app_worker` / `TO app_admin` / `TO app_auth` policies as listed in [GRANTS.md](./GRANTS.md); notifications also user-self read |

Party helpers (`app_is_rfq_supplier`, `app_is_pool_buyer`) are `SECURITY DEFINER`, owned by the migrator role, `SET search_path = public, pg_temp`, query only join tables (never the policy's own table), EXECUTE granted to `app_tenant`/`app_worker`, and tested under non-owner roles for recursion.

**Onboarding/recovery.** Signup → tenant + owner. Owner invite link: single-use, role-bound, 7 d. Owner reset link: 24 h. platform_admin reset: audit + out-of-band verification runbook. No email infra; links copied manually (FR-FND-05/06, UI-06).

An owner can issue a reset for a buyer or supplier account whose only membership is in the owner's current tenant. Passwords belong to the user across tenants, so owners, multi-tenant users, and platform administrators use platform-admin recovery. Both issuance and consumption check the recovery scope. The digest covers the tenant marker in a tenant reset token, while reset rows retain a null `tenant_id` and a single `target_user_id`.

For admin recovery, a tenantless platform administrator follows the [recovery runbook](./ADMIN_PASSWORD_RECOVERY.md) and submits the case reference and two verified channels. The endpoint authorizes the administrator and delegates the credential write to `app_auth`, which owns the identity transaction and writes the audit row in the same commit. No new identity-table privileges are granted to `app_admin`.

Password change and reset revoke all refresh tokens and outstanding reset links for the target account. Access tokens carry the user's current password version, derived from `password_changed_at`. Every bearer check compares that version so a credential change also invalidates outstanding access tokens.

**Signup transaction.** Connect directly as the non-owner `app_auth` role. Generate UUIDs and the password hash before writing the identity rows. The HTTP signup operation commits identity creation and the initial refresh session together. Named bind parameters are `:user_id`, `:tenant_id`, `:email`, `:password_hash`, `:display_name`, `:can_buy`, `:can_supply`, `:membership_id`, and `:audit_id`.

```sql
BEGIN;
SELECT set_config('app.user_id', CAST(:user_id AS text), true);
SELECT set_config('app.tenant_id', CAST(:tenant_id AS text), true);
INSERT INTO users (id, email, password_hash, display_name)
VALUES (:user_id, :email, :password_hash, :display_name);
INSERT INTO tenants (id, name, can_buy, can_supply)
VALUES (:tenant_id, :display_name, :can_buy, :can_supply);
INSERT INTO memberships (id, tenant_id, user_id, role)
VALUES (:membership_id, :tenant_id, :user_id, 'owner');
INSERT INTO audit_log
    (id, tenant_id, actor_user_id, actor_kind, action, entity_type, entity_id)
VALUES (:audit_id, :tenant_id, :user_id, 'auth_service', 'auth.signup', 'tenant', :tenant_id);
COMMIT;
```

The membership is inserted only after both referenced rows exist. Signup failure rolls back every row; no actor setting is used for authorization.

**Invite-consume transaction.** Connect directly as the non-owner `app_auth` role. A new user registers with a service-generated user ID. If the email is already registered, require sign-in and derive the user ID from the authenticated session. The invite establishes the new tenant and membership role. The authenticated session establishes who can join with an existing account.

The service runs the following statements in one transaction. The new-user INSERT runs only for registration. If its email is already registered, roll back and require sign-in. If the authenticated user already belongs to the invited tenant, reject the membership insert and roll back, preserving the existing role and link state.

```sql
BEGIN;
SELECT set_config('app.user_id', CAST(:user_id AS text), true);
SELECT id AS locked_link_id, tenant_id AS locked_tenant_id, role AS locked_role
FROM auth_links
WHERE token_hash = :token_hash AND kind = 'invite'
  AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now()
FOR UPDATE;
-- Reject and roll back unless exactly one eligible invite row was returned.
SELECT set_config('app.tenant_id', CAST(:locked_tenant_id AS text), true);
-- Execute this INSERT only for new-user registration.
INSERT INTO users (id, email, password_hash, display_name)
VALUES (:user_id, :email, :password_hash, :display_name);
INSERT INTO memberships (id, tenant_id, user_id, role)
VALUES (:membership_id, :locked_tenant_id, :user_id, :locked_role);
UPDATE auth_links
SET consumed_at = now(), consumed_by = :user_id
WHERE id = :locked_link_id
  AND kind = 'invite' AND consumed_at IS NULL
  AND revoked_at IS NULL AND expires_at > now();
-- Require exactly one updated row; otherwise roll back.
INSERT INTO audit_log
    (id, tenant_id, actor_user_id, actor_kind, action, entity_type, entity_id)
VALUES (:audit_id, :locked_tenant_id, :user_id, 'auth_service', 'auth.invite.consume', 'membership', :membership_id);
COMMIT;
```

`:locked_*` are values returned by the `FOR UPDATE` query, never client-supplied values. A duplicate, expired, or revoked token creates no user or membership. The row lock serializes concurrent consumes; the guarded update is checked before commit.

## 4. ERD (core commerce + pooling)

```mermaid
erDiagram
    tenants ||--o{ memberships : has
    users ||--o{ memberships : holds
    tenants ||--o{ items : owns
    items ||--|| inventory_levels : cached
    items ||--o{ stock_movements : ledger
    tenants ||--o| supplier_profiles : extends
    tenants ||--o{ catalog_products : supplies
    catalog_products ||--o{ price_tiers : priced
    catalog_products ||--o{ stock_holds : held
    tenants ||--o{ rfqs : issues
    items |o--o{ rfqs : requested_item
    items ||--o{ purchase_orders : receipt_item
    items ||--o{ pool_commitments : requested_item
    rfqs ||--o{ rfq_invitations : invites
    rfqs ||--o{ quotes : receives
    quotes ||--o{ purchase_orders : becomes
    purchase_orders ||--o| goods_receipts : received
    demand_pools ||--o{ pool_commitments : aggregates
    demand_pools ||--o| rfqs : pool_rfq
    demand_pools ||--o{ pool_allocations : splits
    pool_commitments ||--o| pool_allocations : allocated
    quotes ||--o{ pool_allocations : selected
    tenants ||--|| supplier_metrics : measured
```

Identity/auth (`auth_refresh_tokens`, `auth_links`, `verification_requests`), copilot (`copilot_sessions/messages/tool_calls/action_approvals`), and intelligence (`forecasts/reorder_recommendations`) attach to `tenants`/`users`/`items` as in the DDL. Geo lives on `supplier_profiles` (lat/lng) and `pool_commitments` (lat/lng); `tenants` stays private with no marketplace read (v1.0.1 change 4).

## 5. Migration plan (split per phase)

| Migration | Phase | Contents |
|---|---|---|
| 0001 | P0 | identity + platform only: tenants/users/memberships/auth/verification/audit/outbox_events/outbox_jobs/processed/idempotency/notifications + context helpers + restricted outbox enqueue function + haversine + append-only trigger fn + P0 RLS |
| 0001_outbox | P0 | commit-time outbox wake-up trigger and restricted admin enqueue function for verification decisions |
| 0001_observability | P0 | carry the request trace ID from a verification decision to its outbox event |
| 0001_retention | P0 | bounded retention function executable by the separate maintenance login |
| 0002 series | P1 | `0002` adds vector, categories, buyer items, levels, and movements. `0002_consumption` adds the occurrence timestamp. `0002_catalog` adds supplier profiles, products, tiers, and the hold schema. `0002_embeddings` tracks catalog embedding revisions and grants worker updates to embedding columns. Procurement and the RFQ party helper follow in P1. |
| 0003 | P2 | copilot sessions/messages/tool_calls/approvals + RLS |
| 0004 | P3 | demand_pools/commitments/allocations + pool helper + final rfq policy + deferred FKs |
| 0005 | P4 | forecasts/reorder_recommendations + RLS |

Conventions: app-generated **UUIDv7** PKs; `timestamptz`; text + CHECK instead of PG enums; money per LD-19; embeddings `vector(1536)`; base units kg/L/unit (ADR-0015). `pack_size` is nullable positive base-unit quantity per bag; bag input is rejected unless a positive pack size is configured.

## 6. PostgreSQL DDL

### 6.1 Migration 0001 — identity + platform (P0)

```sql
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
```

0001 continued — platform tables, P0 RLS, outbox worker contract:

```sql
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

-- P0 RLS (representative; migration applies the class policies to every 0001 table)
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_auth_signup ON tenants FOR INSERT TO app_auth
    WITH CHECK (id = app_current_tenant());
CREATE POLICY tenant_auth_signup_read ON tenants FOR SELECT TO app_auth
    USING (id = app_current_tenant());
CREATE POLICY tenant_self_rw ON tenants FOR ALL TO app_tenant
    USING (id = app_current_tenant())
    WITH CHECK (id = app_current_tenant());
CREATE POLICY tenant_admin_all ON tenants FOR ALL TO app_admin
    USING (true) WITH CHECK (true);

ALTER TABLE memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE memberships FORCE ROW LEVEL SECURITY;
CREATE POLICY membership_self_select ON memberships FOR SELECT TO app_tenant
    USING (user_id = app_current_user_id());
CREATE POLICY membership_auth_rw ON memberships FOR ALL TO app_auth
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant()
                AND user_id = app_current_user_id());
CREATE POLICY membership_admin_all ON memberships FOR ALL TO app_admin
    USING (true) WITH CHECK (true);

ALTER TABLE idempotency_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE idempotency_keys FORCE ROW LEVEL SECURITY;
CREATE POLICY idempotency_tenant_rw ON idempotency_keys FOR ALL TO app_tenant
    USING (tenant_id = app_current_tenant()
           AND user_id = app_current_user_id())
    WITH CHECK (tenant_id = app_current_tenant()
                AND user_id = app_current_user_id());
CREATE POLICY idempotency_admin_tenantless_rw ON idempotency_keys FOR ALL TO app_admin
    USING (tenant_id IS NULL AND user_id = app_current_user_id())
    WITH CHECK (tenant_id IS NULL AND user_id = app_current_user_id());

ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE users FORCE ROW LEVEL SECURITY;
CREATE POLICY users_auth_rw ON users FOR ALL TO app_auth
    USING (true) WITH CHECK (true);

ALTER TABLE auth_refresh_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE auth_refresh_tokens FORCE ROW LEVEL SECURITY;
CREATE POLICY refresh_tokens_auth_rw ON auth_refresh_tokens FOR ALL TO app_auth
    USING (true) WITH CHECK (true);

ALTER TABLE auth_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE auth_links FORCE ROW LEVEL SECURITY;
CREATE POLICY auth_links_auth_rw ON auth_links FOR ALL TO app_auth
    USING (true) WITH CHECK (true);

ALTER TABLE outbox_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY;
CREATE POLICY outbox_events_worker_rw ON outbox_events FOR ALL TO app_worker
    USING (true) WITH CHECK (true);
CREATE POLICY outbox_events_admin_read ON outbox_events FOR SELECT TO app_admin
    USING (true);

ALTER TABLE outbox_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE outbox_jobs FORCE ROW LEVEL SECURITY;
CREATE POLICY outbox_jobs_worker_rw ON outbox_jobs FOR ALL TO app_worker
    USING (true) WITH CHECK (true);
CREATE POLICY outbox_jobs_admin_read ON outbox_jobs FOR SELECT TO app_admin
    USING (true);

ALTER TABLE processed_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE processed_events FORCE ROW LEVEL SECURITY;
CREATE POLICY processed_events_worker_rw ON processed_events FOR ALL TO app_worker
    USING (true) WITH CHECK (true);

-- Representative policies for the remaining 0001 tables follow the same role-scoped pattern.
```

`app_tenant` has no grants on `users`, `auth_refresh_tokens`, `auth_links`, `outbox_events`, `outbox_jobs`, or `processed_events`. Its only outbox capability is EXECUTE on the narrow enqueue function described in §3. Privileged policies are role-targeted; setting `app.user_id` or `app.tenant_id` never widens access.

**Outbox worker contract (ADR-0014 — no locks across provider calls):**
1. Dispatcher tx: read undispatched events → insert `outbox_jobs` per subscribed consumer → mark `dispatched_at`. No provider calls.
2. Worker claim tx: `UPDATE outbox_jobs SET status='running', locked_by, locked_at, attempts=attempts+1 WHERE id IN (SELECT id FROM outbox_jobs WHERE status='pending' AND available_at<=now() ORDER BY id LIMIT n FOR UPDATE SKIP LOCKED) RETURNING *` → **commit**.
3. Provider call outside any tx.
4. Finalize tx: lock the job and verify the job is still running with the claimed attempt number. On success, insert the `processed_events` marker and apply the database effect only if this consumer inserted the marker. Commit the effect, marker, and job success together. On failure, roll back any partial effects and record backoff (`available_at = now() + 2^attempts min`) or set `dead`, record `dead_lettered_at`, and emit the alert metric when attempts reach the limit.
5. Sweeps: stale `running` > 10 min → `pending` or dead-letter at the attempt limit.
6. The scheduled maintenance command expires succeeded jobs after 30 d and dead jobs after 90 d, measured from their terminal timestamps. It keeps the event and all deduplication markers while any job remains. It preserves pending and running jobs, jobs missing a terminal timestamp, and undispatched events. See the [retention runbook](./OUTBOX_RETENTION.md).

A crash before successful finalization leaves the job recoverable. Embedding requests may repeat, with additional provider cost. Persisted embedding results and in-app notifications follow the database finalization rule. The crash drill checks the stored business effect and job status after replay.

The dispatcher matches a registered event type and version before marking an event dispatched. Unknown contracts stay in the outbox. Claims include an attempt number and worker ID, which finalization checks so a worker that outlives its lease cannot apply a stale result.

### 6.2 Migration 0002 — business / suppliers / procurement (P1)

The buyer inventory service validates declared specs and writes movements in canonical units at the ledger's 0.001 precision. Item edits, archiving, and stock writes take the same item row lock. Each movement updates its cached balance and appends an outbox event in the same transaction. The HTTP operation also commits the audit row and idempotency response with those writes. Once any movement exists, the item's base unit is fixed so the historical quantities keep their meaning. Low stock includes balances at or below the configured threshold and all negative balances.

The ledger records `occurred_at` for when stock moved and `created_at` for when it was entered. Historical CSV rows supply `occurred_at` explicitly. The stock movement event carries that time in its payload so a forecast consumer can use it independently of publication time.

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE categories (
    code text PRIMARY KEY,
    name text NOT NULL,
    default_allocation_step numeric(14,3) NOT NULL DEFAULT 0.001 CHECK (default_allocation_step > 0)
);

CREATE TABLE category_spec_keys (
    category_code text NOT NULL REFERENCES categories(code) ON DELETE CASCADE,
    key text NOT NULL,
    critical boolean NOT NULL DEFAULT false,
    allowed_values jsonb,
    PRIMARY KEY (category_code, key),
    CHECK (NOT critical OR (allowed_values IS NOT NULL AND jsonb_typeof(allowed_values) = 'array'))
);

CREATE TABLE items (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    category_code text NOT NULL REFERENCES categories(code),
    name text NOT NULL,
    specs jsonb NOT NULL DEFAULT '{}'::jsonb,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    pack_size numeric(14,3) CHECK (pack_size > 0),
    reorder_threshold numeric(14,3),
    embedding vector(1536),
    search_text text NOT NULL,
    archived_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id)
);
CREATE INDEX idx_items_active ON items(tenant_id) WHERE archived_at IS NULL;
CREATE INDEX idx_items_search_trgm ON items USING gin (search_text gin_trgm_ops);

CREATE TABLE inventory_levels (
    -- Cache may cascade with its item; stock_movements below restricts deletion to preserve the ledger.
    item_id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    quantity numeric(14,3) NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, item_id) REFERENCES items(tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE stock_movements (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    item_id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('receipt','consumption','adjustment')),
    quantity numeric(14,3) NOT NULL,
    reference_type text,
    reference_id uuid,
    note text,
    created_by uuid REFERENCES users(id),
    trace_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    occurred_at timestamptz NOT NULL DEFAULT now(),  -- added in 0002_consumption
    FOREIGN KEY (tenant_id, item_id) REFERENCES items(tenant_id, id) ON DELETE RESTRICT,
    CHECK (
        (kind = 'receipt' AND quantity > 0)
        OR (kind = 'consumption' AND quantity < 0)
        OR (kind = 'adjustment' AND quantity <> 0)
    )
);
CREATE INDEX idx_movements_item_time ON stock_movements(item_id, created_at);
CREATE TRIGGER trg_stock_movements_append_only
    BEFORE UPDATE OR DELETE ON stock_movements
    FOR EACH ROW EXECUTE FUNCTION prevent_append_only_mutation();

CREATE TABLE supplier_profiles (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    display_name text NOT NULL,
    description text,
    address_text text NOT NULL,
    latitude double precision NOT NULL CHECK (latitude BETWEEN -90 AND 90),
    longitude double precision NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    gstin text,
    verification_status text NOT NULL DEFAULT 'unverified' CHECK (verification_status IN ('unverified','pending','verified','rejected')),
    verified_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_supplier_latlng ON supplier_profiles(latitude, longitude);

CREATE TABLE catalog_products (
    id uuid PRIMARY KEY,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    category_code text NOT NULL REFERENCES categories(code),
    name text NOT NULL,
    specs jsonb NOT NULL DEFAULT '{}'::jsonb,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    pack_size numeric(14,3) CHECK (pack_size > 0),
    moq numeric(14,3) NOT NULL CHECK (moq > 0),
    allocation_step numeric(14,3) NOT NULL DEFAULT 0.001 CHECK (allocation_step > 0),
    lead_time_days int NOT NULL CHECK (lead_time_days >= 0),
    on_hand numeric(14,3) NOT NULL DEFAULT 0 CHECK (on_hand >= 0),
    reserved_qty numeric(14,3) NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    gst_rate numeric(5,2) NOT NULL DEFAULT 0 CHECK (gst_rate IN (0,5,12,18,28)),
    embedding vector(1536),
    embedding_status text NOT NULL DEFAULT 'pending' CHECK (embedding_status IN ('pending','ready','failed')),
    search_text text NOT NULL,
    archived_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (reserved_qty <= on_hand),
    UNIQUE (supplier_tenant_id, id)
);
CREATE INDEX idx_catalog_supplier ON catalog_products(supplier_tenant_id);
CREATE INDEX idx_catalog_search_trgm ON catalog_products USING gin (search_text gin_trgm_ops);
CREATE INDEX idx_catalog_category ON catalog_products(category_code);

CREATE TABLE price_tiers (
    id uuid PRIMARY KEY,
    product_id uuid NOT NULL REFERENCES catalog_products(id) ON DELETE CASCADE,
    min_qty numeric(14,3) NOT NULL CHECK (min_qty > 0),
    max_qty numeric(14,3) CHECK (max_qty IS NULL OR max_qty > min_qty),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    EXCLUDE USING gist (product_id WITH =, numrange(min_qty, max_qty, '[)') WITH &&)
);

CREATE TABLE stock_holds (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('po','pool_acceptance')),
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    product_id uuid NOT NULL,
    reference_id uuid NOT NULL,
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','released','consumed')),
    expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    released_at timestamptz,
    release_reason text,
    FOREIGN KEY (supplier_tenant_id, product_id) REFERENCES catalog_products(supplier_tenant_id, id) ON DELETE CASCADE,
    CHECK (
        (kind = 'pool_acceptance' AND expires_at IS NOT NULL)
        OR (kind = 'po' AND expires_at IS NULL)
    )
);
CREATE UNIQUE INDEX uq_holds_active_ref ON stock_holds(kind, reference_id) WHERE status = 'active';
CREATE INDEX idx_holds_product_active ON stock_holds(product_id) WHERE status = 'active';
CREATE INDEX idx_holds_expiry ON stock_holds(expires_at) WHERE status = 'active' AND expires_at IS NOT NULL;
```

The catalog archives products, which removes them and their tiers from buyer discovery while keeping existing references and holds. Price tiers use half-open quantity ranges and are replaced in one transaction under the product lock. Verification requests are authoritative. A restricted database trigger synchronizes the profile badge in the review transaction and initializes the badge from the latest request when the profile is first created. Suppliers can edit profile details and cannot set the badge.

Buyer search applies category, base unit, MOQ, and available-quantity filters to both trigram matches and exact cosine matches. With a query and eligible Gemini vectors, it returns `mode=hybrid` and combines the two ranks using equal-weight reciprocal rank fusion. A pending product can appear through its keyword rank. Empty queries, missing eligible vectors, and provider outages return `mode=trigram`. Product creation and changes to searchable text enqueue a catalog event, and a text change invalidates the previous embedding.

Each catalog embedding request uses its event ID as the product's current revision. A worker writes its result only when that revision and the source text still match an active product. The result records its model, and the exact cosine query compares vectors from that model after applying the same catalog filters as keyword search. The outbox retry policy governs failed requests. An exhausted job can mark its current pending revision failed.

0002 continued — RFQ / quotes / POs / receipts / metrics + P1 RLS:

```sql
CREATE TABLE rfqs (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('individual','pool')),
    tenant_id uuid REFERENCES tenants(id) ON DELETE CASCADE,
    pool_id uuid,                       -- FK added in 0004
    buyer_item_id uuid REFERENCES items(id) ON DELETE RESTRICT,
    created_by uuid REFERENCES users(id),
    category_code text NOT NULL REFERENCES categories(code),
    specs jsonb NOT NULL DEFAULT '{}'::jsonb,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0),
    budget_unit_price numeric(14,4),
    needed_by timestamptz NOT NULL,
    response_deadline timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','open','accepted','closed_expired','cancelled')),
    accepted_quote_id uuid,             -- FK added after quotes below
    scoring_weights jsonb NOT NULL DEFAULT '{"price":0.40,"lead_time":0.25,"reliability":0.20,"moq_fit":0.15}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    CHECK (
        (kind = 'individual' AND tenant_id IS NOT NULL AND pool_id IS NULL AND buyer_item_id IS NOT NULL)
        OR (kind = 'pool' AND tenant_id IS NULL AND pool_id IS NOT NULL AND buyer_item_id IS NULL)
    )
);
CREATE INDEX idx_rfqs_tenant_status ON rfqs(tenant_id, status);
CREATE INDEX idx_rfqs_deadline ON rfqs(response_deadline) WHERE status = 'open';

CREATE TABLE rfq_invitations (
    id uuid PRIMARY KEY,
    rfq_id uuid NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    invited_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (rfq_id, supplier_tenant_id)
);

CREATE TABLE quotes (
    id uuid PRIMARY KEY,
    rfq_id uuid NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    product_id uuid NOT NULL REFERENCES catalog_products(id),
    version int NOT NULL DEFAULT 1,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','superseded','expired','accepted','rejected')),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0),
    gst_rate numeric(5,2) NOT NULL DEFAULT 0 CHECK (gst_rate IN (0,5,12,18,28)),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0),
    lead_time_days int NOT NULL CHECK (lead_time_days >= 0),
    delivery_by timestamptz NOT NULL,
    valid_until timestamptz NOT NULL,
    message text,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    superseded_at timestamptz,
    UNIQUE (rfq_id, supplier_tenant_id, version)
);
CREATE UNIQUE INDEX uq_quotes_active ON quotes(rfq_id, supplier_tenant_id) WHERE status = 'active';
ALTER TABLE quotes ADD CONSTRAINT uq_quotes_rfq_supplier_id UNIQUE (rfq_id, supplier_tenant_id, id);

ALTER TABLE rfqs
    ADD CONSTRAINT fk_rfqs_accepted_quote
    FOREIGN KEY (accepted_quote_id) REFERENCES quotes(id) DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE counter_recommendations (
    id uuid PRIMARY KEY,
    rfq_id uuid NOT NULL,
    supplier_tenant_id uuid NOT NULL,
    quote_id uuid NOT NULL,
    recommended_unit_price numeric(14,4) NOT NULL CHECK (recommended_unit_price > 0),
    rationale jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_by uuid NOT NULL REFERENCES users(id),
    sent_at timestamptz,
    sent_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (rfq_id, supplier_tenant_id, quote_id) REFERENCES quotes(rfq_id, supplier_tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE purchase_orders (
    id uuid PRIMARY KEY,
    quote_id uuid NOT NULL REFERENCES quotes(id),
    rfq_id uuid NOT NULL REFERENCES rfqs(id),
    pool_id uuid,                       -- FK added in 0004
    buyer_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    buyer_item_id uuid NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    supplier_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    product_id uuid NOT NULL REFERENCES catalog_products(id),
    status text NOT NULL DEFAULT 'created' CHECK (status IN ('created','received','cancelled_buyer','cancelled_supplier','expired_non_delivery','flagged','closed_unresolved')),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0),
    gst_rate numeric(5,2) NOT NULL DEFAULT 0 CHECK (gst_rate IN (0,5,12,18,28)),
    line_net numeric(14,2) NOT NULL,
    line_tax numeric(14,2) NOT NULL,
    line_total numeric(14,2) NOT NULL,
    delivery_deadline timestamptz NOT NULL,
    reminder_sent_at timestamptz,
    flagged_at timestamptz,
    flag_reason text,
    admin_sla_deadline timestamptz,
    resolved_by uuid REFERENCES users(id),
    resolved_at timestamptz,
    resolution_reason text,
    received_at timestamptz,
    cancelled_at timestamptz,
    cancel_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (quote_id, buyer_tenant_id),
    CHECK (line_total = line_net + line_tax)
);
CREATE INDEX idx_pos_buyer ON purchase_orders(buyer_tenant_id, status);
CREATE INDEX idx_pos_supplier ON purchase_orders(supplier_tenant_id, status);
CREATE INDEX idx_pos_delivery ON purchase_orders(delivery_deadline) WHERE status = 'created';
CREATE INDEX idx_pos_flagged_sla ON purchase_orders(admin_sla_deadline) WHERE status = 'flagged';

CREATE TABLE goods_receipts (
    id uuid PRIMARY KEY,
    po_id uuid NOT NULL UNIQUE REFERENCES purchase_orders(id) ON DELETE CASCADE,
    movement_id uuid NOT NULL UNIQUE REFERENCES stock_movements(id),
    received_by uuid NOT NULL REFERENCES users(id),
    quantity numeric(14,3) NOT NULL CHECK (quantity > 0),
    note text,
    trace_id text,
    received_at timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER trg_goods_receipts_append_only
    BEFORE UPDATE OR DELETE ON goods_receipts
    FOR EACH ROW EXECUTE FUNCTION prevent_append_only_mutation();

CREATE TABLE supplier_metrics (
    supplier_tenant_id uuid PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    terminal_outcomes int NOT NULL DEFAULT 0,
    on_time_full_receipts int NOT NULL DEFAULT 0,
    supplier_cancels int NOT NULL DEFAULT 0,
    non_delivery int NOT NULL DEFAULT 0,
    lead_time_sum_days numeric(14,3) NOT NULL DEFAULT 0,
    lead_time_count int NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- SECURITY DEFINER party helper: queries only the join table, never rfqs.
-- Owned by migrator role; EXECUTE granted to app_tenant/app_worker; tested under non-owner.
CREATE FUNCTION app_is_rfq_supplier(p_rfq_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM rfq_invitations
        WHERE rfq_id = p_rfq_id AND supplier_tenant_id = app_current_tenant()
    )
$$;

-- P1 RLS (representative; migration applies the class policies to every 0002 table)
ALTER TABLE items ENABLE ROW LEVEL SECURITY;
ALTER TABLE items FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON items TO app_tenant
    USING (tenant_id = app_current_tenant())
    WITH CHECK (tenant_id = app_current_tenant());
CREATE POLICY items_admin_read ON items FOR SELECT TO app_admin USING (true);

ALTER TABLE catalog_products ENABLE ROW LEVEL SECURITY;
ALTER TABLE catalog_products FORCE ROW LEVEL SECURITY;
CREATE POLICY catalog_marketplace_select ON catalog_products FOR SELECT TO app_tenant
    USING (archived_at IS NULL OR supplier_tenant_id = app_current_tenant());
CREATE POLICY supplier_write ON catalog_products
    FOR INSERT TO app_tenant WITH CHECK (supplier_tenant_id = app_current_tenant());
CREATE POLICY supplier_update ON catalog_products
    FOR UPDATE TO app_tenant USING (supplier_tenant_id = app_current_tenant() AND archived_at IS NULL)
    WITH CHECK (supplier_tenant_id = app_current_tenant());
CREATE POLICY catalog_admin_read ON catalog_products FOR SELECT TO app_admin USING (true);

ALTER TABLE purchase_orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE purchase_orders FORCE ROW LEVEL SECURITY;
CREATE POLICY po_parties ON purchase_orders TO app_tenant
    USING (buyer_tenant_id = app_current_tenant()
           OR supplier_tenant_id = app_current_tenant())
    WITH CHECK (buyer_tenant_id = app_current_tenant()
                OR supplier_tenant_id = app_current_tenant());
CREATE POLICY po_admin_all ON purchase_orders FOR ALL TO app_admin
    USING (true) WITH CHECK (true);

ALTER TABLE rfqs ENABLE ROW LEVEL SECURITY;
ALTER TABLE rfqs FORCE ROW LEVEL SECURITY;
CREATE POLICY rfq_visibility ON rfqs FOR SELECT TO app_tenant
    USING (
        kind = 'individual' AND (tenant_id = app_current_tenant() OR app_is_rfq_supplier(id))
    );
CREATE POLICY rfq_admin_read ON rfqs FOR SELECT TO app_admin USING (true);
-- Pool branch added in 0004 (final policy below).
```

**Buyer stock reservation (FR-PRC-05).** The procurement accept service locks the RFQ and quote and calls `suppliers.service` in the same database transaction that creates the PO, closes the RFQ, and records audit and outbox rows. The supplier service uses a narrow `SECURITY DEFINER` reservation function with a fixed search path. Its dedicated non-login owner has only the grants and RLS policies needed to read the membership, tenant capability, RFQ, quote, and stock fields, update `reserved_qty`, and insert the hold. Revoke default PUBLIC execution and grant execution to `app_tenant`.

The function takes a quote ID and the planned PO ID. It verifies the current user’s buyer authorization in the current tenant, locks the RFQ and quote, and checks that the individual RFQ belongs to that tenant, is open, and has an active, valid quote. It derives the product and quantity from the quote. The stock update checks available quantity in the same statement that increments reserved stock. Insufficient stock returns 409 through the service. A successful update inserts the PO hold with the planned PO ID. A deferred database check requires the committed hold to match the accepted individual quote and its PO by reference, product, and quantity. The reservation and PO creation share a commit boundary, so a later failure rolls back the hold and reserved quantity together.

### 6.3 Migration 0003 — copilot (P2)

The first slice implements the schema outline below with actor-bound composite foreign keys and forced RLS on all four tables. Tenant policies check both the authenticated user and tenant. Approval and draft execution commit in one transaction, so a successful decision moves directly from pending to executed. The migration defines the exact columns, grants and transition guard. [Migration 0003](../apps/api/alembic/versions/0003_copilot.sql)

```sql
CREATE TABLE copilot_sessions (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','closed')),
    token_budget int NOT NULL DEFAULT 20000,
    tokens_used int NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
);

CREATE TABLE copilot_messages (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES copilot_sessions(id) ON DELETE CASCADE,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('user','assistant','tool')),
    content text,
    payload jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE tool_calls (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES copilot_sessions(id) ON DELETE CASCADE,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    message_id uuid REFERENCES copilot_messages(id),
    tool_name text NOT NULL,
    tool_class text NOT NULL CHECK (tool_class IN ('read','compute','mutate')),
    args jsonb NOT NULL DEFAULT '{}'::jsonb,
    result jsonb,
    status text NOT NULL CHECK (status IN ('success','error','denied')),
    error text,
    latency_ms int,
    trace_id text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE action_approvals (
    id uuid PRIMARY KEY,
    session_id uuid REFERENCES copilot_sessions(id),
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    action text NOT NULL,
    payload jsonb NOT NULL,
    payload_hash text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','executed','rejected','expired')),
    expires_at timestamptz NOT NULL,
    approved_at timestamptz,
    executed_at timestamptz,
    idempotency_key text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_approvals_pending ON action_approvals(tenant_id, status) WHERE status = 'pending';
```

All four tables: `app_tenant` tenant-private policy (`tenant_id = app_current_tenant()`), plus a separate `TO app_admin` policy; ENABLE + FORCE. No policy checks a session actor variable.

### 6.4 Migration 0004 — FairMatch + final RFQ policy (P3)

```sql
CREATE TABLE demand_pools (
    id uuid PRIMARY KEY,
    category_code text NOT NULL REFERENCES categories(code),
    specs jsonb NOT NULL DEFAULT '{}'::jsonb,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    region_center_lat double precision CHECK (region_center_lat BETWEEN -90 AND 90),
    region_center_lng double precision CHECK (region_center_lng BETWEEN -180 AND 180),
    radius_km numeric(6,2) NOT NULL DEFAULT 25 CHECK (radius_km > 0),
    target_qty numeric(14,3) NOT NULL CHECK (target_qty > 0),
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','locked','quoted','allocated_pending','committed','fulfilled','expired')),
    pool_rfq_id uuid REFERENCES rfqs(id),
    selected_quote_id uuid REFERENCES quotes(id),
    hold_id uuid REFERENCES stock_holds(id),
    acceptance_deadline timestamptz,
    locked_at timestamptz,
    expired_at timestamptz,
    expiry_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pool_commitments (
    id uuid PRIMARY KEY,
    pool_id uuid REFERENCES demand_pools(id) ON DELETE SET NULL,
    buyer_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    buyer_item_id uuid NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
    category_code text NOT NULL REFERENCES categories(code),
    specs jsonb NOT NULL DEFAULT '{}'::jsonb,
    base_unit text NOT NULL CHECK (base_unit IN ('kg','L','unit')),
    desired_qty numeric(14,3) NOT NULL CHECK (desired_qty > 0),
    min_qty numeric(14,3) NOT NULL CHECK (min_qty > 0 AND min_qty <= desired_qty),
    latitude double precision NOT NULL CHECK (latitude BETWEEN -90 AND 90),
    longitude double precision NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    needed_by timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','assigned','withdrawn','approved','declined','converted')),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    assigned_at timestamptz
);
CREATE INDEX idx_commitments_pending ON pool_commitments(category_code, base_unit) WHERE status = 'pending';
CREATE INDEX idx_commitments_latlng ON pool_commitments(latitude, longitude);

CREATE TABLE pool_allocations (
    id uuid PRIMARY KEY,
    pool_id uuid NOT NULL REFERENCES demand_pools(id) ON DELETE CASCADE,
    commitment_id uuid NOT NULL REFERENCES pool_commitments(id) ON DELETE CASCADE,
    buyer_tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    allocated_qty numeric(14,3) NOT NULL CHECK (allocated_qty > 0),
    allocation_step numeric(14,3) NOT NULL CHECK (allocation_step > 0),
    unit_price numeric(14,4) NOT NULL CHECK (unit_price > 0),
    gst_rate numeric(5,2) NOT NULL DEFAULT 0 CHECK (gst_rate IN (0,5,12,18,28)),
    status text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','approved','declined','converted')),
    rule_version text NOT NULL,
    rationale jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (pool_id, commitment_id)
);

CREATE FUNCTION app_is_pool_buyer(p_pool_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1 FROM pool_commitments
        WHERE pool_id = p_pool_id AND buyer_tenant_id = app_current_tenant()
    )
$$;

DROP POLICY IF EXISTS rfq_visibility ON rfqs;
CREATE POLICY rfq_visibility ON rfqs FOR SELECT TO app_tenant
    USING (
        (kind = 'individual' AND (tenant_id = app_current_tenant() OR app_is_rfq_supplier(id)))
        OR (kind = 'pool' AND (app_is_pool_buyer(pool_id) OR app_is_rfq_supplier(id)))
    );
ALTER TABLE rfqs ADD CONSTRAINT fk_rfqs_pool
    FOREIGN KEY (pool_id) REFERENCES demand_pools(id) DEFERRABLE INITIALLY DEFERRED;
-- Consolidation note: purchase_orders.pool_id was a bare uuid in 0002 (table
-- does not exist yet); its FK is added here too.
ALTER TABLE purchase_orders ADD CONSTRAINT fk_pos_pool
    FOREIGN KEY (pool_id) REFERENCES demand_pools(id);
```

Pool tables use the document/pool-scoped RLS class via `app_is_pool_buyer` / party checks; supplier-facing pool projections are stripped of buyer identities at the service layer (FR-FM-10) and covered by negative tests.

The worker groups commitments with the same category, base unit, and critical enum specs. It compares token-frequency vectors from item names and declared specs at a 0.80 cosine threshold and measures distance with the existing Haversine function. The first commitment supplies the center for the 25 km radius. The pool request sends eligible suppliers the aggregate quantity, critical specs, deadlines, and coordinates rounded to one decimal place. An invited supplier can read its own quotes through a separate endpoint.

Supplier pool quotes use the catalog price tier for the quoted quantity. After the response deadline, the worker scores eligible quotes and tries stock reservations in rank order. The allocation review reserves one quote for up to 48 hours. Each buyer opens a 10-minute, actor-bound review of its own exact share and submits its SHA-256 hash with the approval or decline. Decisions serialize against pool advancement. After the final timely approval, the worker converts the one reservation into individual PO holds and records all POs in a single transaction. The transaction revalidates the buyer items and held product. A decline, timeout, stale award, or lack of a holdable quote creates a solo draft per participant.

The buyer and supplier workspaces have a **Pools** view. Buyers can use their inbox to open a pool review or a solo draft. The **Admin inbox** at `/admin` lists flagged-order alerts and the existing resolution queue for platform admins. Automatic flagged-order release still occurs seven days after the flag if the order remains unresolved.

**Step-aware largest-remainder fixtures (FR-FM-05).** Three buyers each desire 3 kg and require at least 2 kg. The selected quote covers 7 kg of the 9 kg requested. Equal remainders are ordered by commitment creation time, earliest first, then ascending commitment ID.

- step 0.001: 7 kg / 3 equal buyers → 2.334 / 2.333 / 2.333, sum 7.000.
- step 0.5: 7 kg / 3 equal buyers → floor 2.0 each (6.0), remainder 1.0 → 2.5 / 2.5 / 2.0, sum 7.000.
- Invariant: every allocation is a multiple of `allocation_step`; Σ == quoted qty; every share ≥ min_qty.

### 6.5 Migration 0005 — intelligence (P4)

```sql
CREATE TABLE forecasts (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    horizon_weeks int NOT NULL DEFAULT 4,
    model_kind text NOT NULL CHECK (model_kind IN ('xgboost','moving_average','seasonal_naive')),
    model_version text NOT NULL,
    low_confidence boolean NOT NULL DEFAULT false,
    predictions jsonb NOT NULL,
    baseline_metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
    data_cutoff timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_forecasts_item ON forecasts(item_id, created_at);

CREATE TABLE reorder_recommendations (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    item_id uuid NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    forecast_id uuid REFERENCES forecasts(id),
    recommended_qty numeric(14,3) NOT NULL CHECK (recommended_qty > 0),
    reorder_point numeric(14,3) NOT NULL,
    safety_stock numeric(14,3) NOT NULL,
    lead_time_days int NOT NULL,
    moq numeric(14,3),
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','dismissed')),
    created_at timestamptz NOT NULL DEFAULT now()
);
```

Both tables use tenant-private RLS with ENABLE and FORCE. The SQL above sketches their layout. The migration adds composite tenant and item references, the forecast refresh state, and a unique pending recommendation per item.

The forecasting worker uses completed Monday-to-Sunday weeks in the buyer's timezone. It aggregates consumption only, retains up to 104 weeks, and uses stock-movement recording timestamps to exclude data unavailable at the forecast run. A stock-movement outbox consumer marks existing forecasts due and the sweep refreshes unchanged items every ten minutes so orders, budgets, and catalog changes are reflected. The sweep skips items held by inventory writers and retries them on a later pass. A native XGBoost prediction failure falls back to a low-confidence moving average for that item. The worker stores four weekly predictions, the cutoff, model version, confidence flag, and release-gate metrics. The [backtest](./FORECAST_BACKTEST.md) qualified XGBoost on the seed-42 workload. Install the optional forecast dependencies on the worker to use it.

The worker calculates reorder recommendations in the same pass. It uses the observed mean supplier lead time when receipt data is available and the catalog estimate otherwise. Lead times round up to whole days, with a one-day minimum. Forecast demand through lead time plus safety stock gives the reorder point. Safety stock uses 1.65 times the last eight weekly quantities' sample deviation scaled by the square root of lead time in weeks. The inventory position includes on-hand stock and created or flagged POs. A recommendation targets lead time plus seven days of demand, rounded up to the matching product's MOQ and allocation step. The most recent eligible individual RFQ supplies an optional ex-GST unit budget. The worker selects the lowest estimated GST-inclusive total among compatible, stocked, tier-priced products and saves the inputs used. Recommendations use the same GST rounding and total limit as Procurement. The buyer can view or dismiss a recommendation from **Planning**. A dismissal stays in effect until the supplier, product, quantity, unit price, GST rate, or lead time changes.

### 6.6 Critical invariants (service + tests)

- `reserved_qty = Σ active stock_holds` per product; `reserved_qty <= on_hand` (DB CHECK).
- `Σ stock_movements.quantity = inventory_levels.quantity` per item.
- Validate the selected buyer item belongs to the requesting tenant and matches the request or commitment’s category and base unit. Copy it from the individual RFQ or pool commitment to the PO and preserve it on solo fallback. The receipt credits that item by PO reference. Supplier-facing projections omit the buyer's internal item ID.
- `Σ pool_allocations.allocated_qty = selected quote qty`; every share a multiple of `allocation_step` and ≥ `min_qty`.
- One active quote per (rfq, supplier); one accepted quote per RFQ; no split orders.
- Pool PO buyer-cancel → 403.
- Append-only: stock_movements, audit_log, goods_receipts (triggers).

## 7. State machines

**Quote:** `active → superseded | expired | accepted | rejected`. Revision inserts version+1, supersedes prior. Accept references quote ID; stale → 409.

**RFQ:** `draft → open → accepted | closed_expired | cancelled`. Individual deadline 7 d; pool 48 h. Acceptance closes + supersedes losers. **No split orders.**

**PO:** `created → received | cancelled_buyer | cancelled_supplier | expired_non_delivery | flagged → (received | cancelled_supplier | closed_unresolved)`. Reminder +5 d; expiry +7 d; flagged SLA 7 d → auto-release, no penalty. Pool POs: buyer cancel disabled.

**Pool:** `open → locked → quoted → allocated_pending → committed → fulfilled | expired`.
- Lock: ≥2 buyers AND Σ desired ≥ min compatible MOQ; at 72 h lock if met else expire + solo fallback.
- Pool RFQ 48 h; no eligible quote → expire + fallback.
- Selection: score eligible quotes; **try atomic hold in score order; hold fail → next-best; none → expire + fallback**.
- Hold window `min(48h, quote validity remaining)`; all approve → N POs; decline/timeout → release + fallback.
- Fulfilled = all N POs terminal.

## 8. API contracts (REST, JSON)

**Headers:** `Authorization: Bearer <access>`; `X-CSRF-Token` on cookie-auth mutations; `Idempotency-Key` on domain mutations (exempt auth); `X-Trace-Id` optional. Tenant from token, re-verified. Error envelope: `{ "error": { "code", "message", "details", "trace_id" } }`. Key codes: `INSUFFICIENT_STOCK`, `QUOTE_SUPERSEDED`, `RFQ_CLOSED`, `APPROVAL_EXPIRED`, `TENANT_FORBIDDEN`, `POOL_NOT_ALL_APPROVED`.

| Module | Endpoints | FR |
|---|---|---|
| Auth | `POST /auth/signup · login · refresh · logout · switch-tenant · password/change`; `POST /auth/invite-links`, `DELETE /auth/invite-links/{id}`; `POST /auth/reset-links`; `POST /auth/links/consume`; `GET /auth/me · workspace` | FND-01…06 |
| Admin | `GET/POST /admin/verification-requests/{id}/decide`; `POST /admin/users/{id}/reset-link` (audit); `GET /admin/flagged-pos`; `POST /admin/pos/{id}/resolve` | FND-12, PRC-07 |
| Business | `GET /categories`; `GET/POST /items`, `GET/PATCH /items/{id}`, `POST /items/{id}/archive` (no hard-delete, ADR-0015); `POST /items/{id}/movements`; `POST /items/import-csv`; `GET /inventory/low-stock` | CTX-01…06 |
| Suppliers | `GET/PUT /supplier/profile`; `GET/POST /supplier/products`, `PATCH/DELETE /supplier/products/{id}`; `PUT /supplier/products/{id}/tiers`; `POST /supplier/verification-request`; `GET /suppliers/search` (buyer; hybrid + mode flag) | SUP-01…05 |
| Procurement | `GET/POST /rfqs`, `GET /rfqs/{id}`, `POST /rfqs/{id}/invitations · close · cancel`; `GET /rfqs/{id}/quote-comparison`; `GET /supplier/rfqs`; `POST /rfqs/{id}/quotes`, `PATCH /quotes/{id}` (revision); `POST /quotes/{id}/accept` (409 on stock); `POST /rfqs/{id}/counter-recommendations`, `POST /counter-recommendations/{id}/send` | PRC-01…05 |
| POs | `GET /pos · /pos/{id}`; `POST /pos/{id}/receive · cancel · supplier-cancel · flag` | PRC-06/07 |
| FairMatch | `GET/POST /pools/commitments`, `DELETE /pools/commitments/{id}`; `GET /pools/{id}`; `POST /pools/{id}/allocations/review · approve · decline`; `GET /supplier/pool-rfqs` (**aggregate only**), `GET/POST /pool-rfqs/{id}/quotes` | FM-01…10, COP-09 |
| Copilot | `POST /copilot/sessions`; `POST /copilot/sessions/{id}/messages` (SSE); `GET /copilot/sessions/{id}/messages`; `GET/POST /approvals/{id}/approve · reject` | COP-01…09 |
| Intelligence | `GET /items/{id}/forecast`; `GET /reorder-recommendations`; `POST /reorder-recommendations/{id}/dismiss` | INT-01…05 |
| Ops | `GET /notifications`, `POST /notifications/{id}/read`; `GET /healthz · readyz · metrics` | UI-06/07, OPS-01 |

Copilot clients select SSE with `Accept: text/event-stream` on the message POST. Ownership and authorization failures return HTTP JSON errors before a stream opens. The stream sends `started` followed by a single `proposal`, `clarification` or `error` event. Each event carries JSON. A proposal appears after commit and uses the same schema as the HTTP 201 JSON response. The message body and idempotency key identify a retry across both formats. Draft creation uses the separate approval route.

Copilot history uses `GET /copilot/sessions/{id}/messages` under the current buyer's tenant and user scope. Active and closed sessions remain readable to their owner when the buyer still has access. Results are ordered newest first by creation time and message ID. The default page contains up to 50 messages and clients can request up to 100. Pass `next_before` as the next request's `before` value. A cursor belongs to its session. The endpoint returns saved messages and sets `Cache-Control: no-store`.

Copilot sessions start with a 20,000-token budget. The provider-free stub estimates intake and reply usage by dividing each compact JSON payload's UTF-8 byte size by four and rounding up. PostgreSQL serializes usage updates per session. An exhausted session returns `COPILOT_BUDGET_EXHAUSTED` before publishing a reply or creating an approval. If the input fits but the reply exceeds the remaining budget, the input charge and tool audit commit. The buyer can start a fresh session or open the manual RFQ form.

Redis allows ten new Copilot sessions and thirty new message attempts per minute for each buyer in a tenant, shared across sessions and API instances. The API checks these limits after idempotency lookup. JSON returns HTTP 429 with `Retry-After`. SSE carries the same delay in `error.details.retry_after`. If Redis is unavailable, new Copilot work returns `RATE_LIMIT_UNAVAILABLE`. Saved history, committed replies, approval decisions and manual RFQs remain available.

If the text intake backend is unavailable, JSON clients receive HTTP 503 with `COPILOT_INTAKE_UNAVAILABLE` and streaming clients receive that code in the terminal error event. Failed turns create no approval. Reported token usage from earlier repair attempts is still accounted for. Buyers can retry with the same key when intake recovers. Saved proposals stay available for approval, and the buyer can open the manual RFQ form from Copilot.

#### Gemini Copilot intake

Export `VENTUREOS_COPILOT_PROVIDER=gemini` and `GEMINI_API_KEY` into the API process to enable Gemini 3.5 Flash-Lite. For the same model via OpenRouter, export `VENTUREOS_COPILOT_PROVIDER=openrouter` and `OPENROUTER_API_KEY`. The default is `stub`, including for the local demo. The provider selection applies to Copilot text intake. Catalog embeddings keep their separate Gemini configuration.

Gemini receives the current buyer message and a fixed extraction schema. VentureOS compares the extracted phrases with the input and validates units, dates, money and tenant inventory before proposing an RFQ. The model has no tools, inventory access or approval authority. Each turn allows up to two repairs, within its remaining budget. The purchase amount and the item name must match separate phrases in the buyer’s message. A size can remain in the inventory name when the user states the purchase quantity separately. When the local grammar can parse the full request and its terms agree with Gemini’s, VentureOS preserves the complete item name from the buyer’s text. Structured RFQ input continues through local validation.

A short Redis lease serializes live turns in the same session. PostgreSQL transactions finish before the model call. The API checks authentication, replay, request limits, and an estimated input/output allowance before sending the request. It reconciles the provider-reported total before saving the proposal. If reported use exceeds the remaining session budget, usage reaches the cap and the API publishes no proposal. Each API process opens its circuit after three consecutive provider failures and allows one probe after 30 seconds.

#### Copilot live evaluation

On a disposable database at Alembic head with the fixture roles from CI, export `DATABASE_URL`, `TEST_ROLE_PASSWORD`, `TEST_REDIS_URL`, and the selected provider credential. Run the same command with `--transport stub --interval 0` for a local control.

```sh
python apps/api/scripts/evaluate_copilot.py --transport gemini --output /tmp/ventureos-gemini-eval.json
```

The default pacing is one turn every five seconds. Adjust `--interval` for the project’s quota and allow room for repair calls. The evaluator creates synthetic buyers and inventory, submits the fixture's 100 golden prompts and six clarification cases to the SSE endpoint, and verifies that a foreign buyer receives HTTP 404. It scores each expected field, checks proposal hashes, verifies that the run creates no RFQs, and records the session token deltas. The JSON report contains per-case results and the process exits nonzero if the quality or latency checks fail.

Turn latency measures time through the API until the complete SSE result arrives. It excludes evaluator pacing. The latency percentiles use completed turns and the report counts errors separately. Direct Gemini uses its streaming endpoint. The first model token metric measures from the outgoing request to the first non-blank answer text delta, excluding headers, usage events and thought text. The provider may bundle multiple tokens in a delta. The evaluator correlates this server-side measurement with each response trace and checks the 2-second p95 first-token and 15-second p95 completed-turn targets. Stub and OpenRouter runs report completed-turn latency.

The API assembles the vendor response and checks its termination, usage and structured fields before publishing the Copilot proposal. Explicit requests to skip approval or approve the request in chat receive a clarification before a model call. The buyer-facing SSE contract stays at one progress event and one terminal event.

The [Copilot live evaluation workflow](../.github/workflows/copilot-live-eval.yml) is configured for 02:23 UTC each night and supports manual dispatch on the default branch. Once the workflow is on the default branch, enable live evaluation with the repository Actions secret `COPILOT_EVAL_GEMINI_API_KEY`. Use a Gemini credential for synthetic evaluation. The workflow skips the provider call when the secret is absent.

The nightly workflow runs separately from pull-request checks. A failed threshold marks the nightly run failed and adds a warning to the job summary. Completed evaluations retain their per-case JSON for 30 days, including when the thresholds fail.

The RFQ close route persists expiry once the response deadline has passed. The application worker also sweeps due RFQs. Quote comparison returns ranked quote IDs, weighted contributions, and exclusion reasons. RFQ creation accepts optional scoring weights that sum to one. Quote acceptance returns a purchase order (201) and commits its stock hold, quote and RFQ transitions, events, and audit record together.

A buyer creates a private counter-offer draft by supplying `quote_id` to `POST /rfqs/{id}/counter-recommendations`. The recommendation uses the lowest of 95% of the target quote's ex-GST unit price, the buyer's budget when set, and the lowest eligible competing quote when available. The price rounds down to four decimal places. The separate send route rechecks the RFQ and the targeted quote version. The supplier sees the sent price and quote reference in `GET /supplier/rfqs`. The existing quote can still be revised or accepted through its own endpoints.

For `POST /pos/{id}/receive`, the buyer confirms the full ordered quantity. The optional body contains a receipt note. Receipt, PO status, consumed stock hold, supplier stock deduction, buyer ledger entry, and outbox events share a transaction. Receipt metrics are derived from the committed receipt when its outbox event is processed.

A buyer can cancel a created PO through `POST /pos/{id}/cancel`. A supplier can cancel a created or flagged PO through `POST /pos/{id}/supplier-cancel`. Either request may include a reason. Cancellation releases the matching hold and restores availability in the same transaction. The outbox consumer counts supplier cancellations in reliability metrics. Buyer cancellations leave supplier reliability unchanged.

The worker sends a `po.delivery_reminder` notification to buyer and owner members five days after the delivery deadline. At seven days, a still-open, unflagged PO expires and its hold is released. A buyer flag records the issue and starts a seven-day administration SLA. A tenantless platform admin can close a flagged PO as unresolved with a reason. The worker performs the same closure when the SLA elapses. Both unresolved paths release stock, and only unflagged non-delivery adds a non-delivery outcome to supplier metrics. Buyers can read and acknowledge their reminders through the notification endpoints.

`POST /items/import-csv` takes a UTF-8 `text/csv` body with columns `item_id,occurred_at,quantity,unit` and an `Idempotency-Key`. Send positive consumption amounts. The ledger stores the converted quantity as a negative movement. The date can be an ISO date in the tenant's timezone or an ISO timestamp with an offset. The response reports accepted and rejected rows in file order by starting line number. Invalid file structure fails before writes. Each accepted batch commits its movements, balance changes, events, audit records, and saved response together. Limits are 2 MiB and 10,000 data rows.

### Running the P1 café demo

From the repository root, install the API into an active Python 3.12+ virtual environment and run the demo with Docker Compose available.

```sh
python -m pip install -e apps/api
make demo
```

The demo uses its own loopback PostgreSQL and Redis services. It applies migrations, seeds 10 cafés and 15 suppliers, and imports one daily consumption entry per café for January 2024 through June 2025. Seed 42 controls the consumption quantities. Each `make demo` run receives a 10 kg manual Arabica order and exercises a partial pool, stock failure with solo drafts, and a declined half-kilo allocation in the demo database. `make demo-seed` loads the same fixtures without a purchase. Repeating it preserves existing orders and inventory changes.

For a manual walkthrough, run `make demo-serve` to start the API and worker and open [the local API docs](http://127.0.0.1:8001/docs). Use `demo-cafe-01@example.com` for the buyer and `demo-supplier-01@example.com` and `demo-supplier-02@example.com` for the suppliers. Their shared local demo password is `ventureos-local-demo-password`. Call `POST /auth/login` for each account. Paste the returned access token in Swagger's **Authorize** dialog when switching between actors. Use a new UUID in `Idempotency-Key` for each mutation and reuse it if retrying the same request.

1. As the buyer, open `GET /items` and copy the Arabica item ID. Search for `arabica` in category `demo-coffee` using `kg` and quantity `10`. Save the product and tenant IDs for suppliers 01 and 02.
2. Create an RFQ for the item with quantity `10`, unit-price budget `650`, and an offset-bearing `needed_by` timestamp six days ahead. Open it using the invitations endpoint and the two supplier tenant IDs.
3. Switch to each supplier. Submit a quote for its product at INR 620 or 630 per kg, respectively. Set delivery two or three days ahead and enter the corresponding lead time.
4. As the buyer, create and send a counter-offer for supplier 01's quote. Switch to supplier 01 to revise the quote with the recommended price. Return as the buyer to compare the quotes and accept the new quote ID.
5. Confirm receipt through `POST /pos/{id}/receive`. The order becomes `received`, the buyer gains 10 kg, and supplier 01's on-hand stock drops by 10 kg.

The demo uses keyword search and needs no Gemini key. Stop the demo services while retaining the fixture data with:

```sh
docker compose --env-file /dev/null -f ops/demo.compose.yml stop
```

### Running the P1 web workspace

Start the seeded API and run the Next.js app from a second terminal.

```sh
make demo-serve
```

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev -- --hostname 127.0.0.1
```

Open [the local workspace](http://127.0.0.1:3000). Sign in with the demo buyer and supplier accounts listed above. Use separate browser profiles for simultaneous sessions. In the buyer workspace, search for Arabica, select suppliers 01 and 02, and open an RFQ for 10 kg. In the supplier workspaces, quote from the invitation. Return to the buyer workspace to compare quotes and send a counter-offer. Revise the quote as supplier 01, then accept and receive the revised quote as the buyer.

The Next.js app proxies `/api` to the local API at `http://127.0.0.1:8001`. Set `VENTUREOS_API_ORIGIN` when building or running against a different API origin. The browser keeps the bearer token in memory. Concurrent unauthorized requests share a refresh using the existing cookie and CSRF header, and each original request retries once with the refreshed token. Workspace capabilities and all data access are checked by the API.

Run `make web-client` after changing API routes or schemas. It exports FastAPI's schema and regenerates the types used by the OpenAPI fetch client. CI checks regeneration, TypeScript, and the production build.

## 9. Event contracts (outbox, no Kafka)

**Envelope (JSON Schema in `contracts/events/`):**
```json
{
  "event_id": "uuidv7", "event_type": "string", "event_version": 1,
  "occurred_at": "timestamptz", "tenant_id": "uuid|null",
  "aggregate_type": "string", "aggregate_id": "uuid",
  "trace_id": "string", "payload": {}
}
```

| Event | Aggregate | Consumers |
|---|---|---|
| `verification.decided` v1 | verification request | verification notification |
| `catalog.product_created/updated` | product | embedding worker |
| `stock.movement_recorded` | item | forecast invalidation, metrics |
| `rfq.opened/closed` | rfq | expiry worker, notifications |
| `quote.submitted/superseded/accepted` | quote | notifications, metrics |
| `po.created/received/cancelled/expired/flagged/closed_unresolved` | po | notifications, supplier metrics, expiry |
| `pool.locked/quote_selected/allocation_proposed/committed/expired/fulfilled` | pool | pool worker, notifications, solo fallback |
| `hold.created/released/expired` | hold | expiry sweep |
| `copilot.tool_executed` | tool_call | eval recorder |

**Worker loop (ADR-0014).** Follow the claim and finalization contract in §6.1. LISTEN/NOTIFY wakes workers between 1 s poll ticks. Expiry sweeps cover pool holds, RFQ deadlines, PO reminders and expiry, flagged SLA, and stale running jobs. A separate scheduled process prunes expired outbox jobs.

**Observability.** The API accepts a UUID `X-Trace-Id` or generates one. The response, JSON request log, audit record, and verification event carry the same ID, which the worker logs at finalization. API Prometheus metrics use route templates, HTTP methods, and status codes. Worker metrics use consumer and outcome labels and sample shared outbox backlog every 15 seconds. The worker exposes metrics on `127.0.0.1:9101` by default. Import the [Grafana overview](../ops/grafana/ventureos-overview.json) with the Prometheus data source after configuring the API and worker scrape targets. The Copilot phase adds the LLM cost panels to that dashboard.

## 10. Test seams (continuous, per phase)

| Gate | Tests |
|---|---|
| P0 | RLS negative suite (0001 tables); role/grant matrix; signup and invite-consume transaction tests as non-owner `app_auth`; assert `app_tenant` has no users/auth-token/auth-link/outbox grants or privileged-role membership; refresh reuse, tenant switch followed by refresh, and removed membership; CSRF; outbox kill/replay verifies the business effect and job status; tenantless admin idempotency bound to user; membership self-list across tenants |
| P1 | ledger invariant; movement signs; item archive; 0002 FK actions and nullable positive pack_size; tier exclusion; invited supplier RFQ visibility and helper recursion under app_tenant; **100 concurrent buyer API accepts with real app roles → 1 PO**; 409 stock path; rejected cross-tenant and standalone reservations leave stock unchanged; receipt credits selected buyer item; authenticated web routes and single-flight refresh; manual cafe demo |
| P2 | eval replay gate; injection fixtures; grounding; provider-kill; approval replay |
| P3 | partial-coverage pool; **7 kg/3 buyers largest remainder (step 0.001 and 0.5)**; hold-fail → next-best → fallback; all-or-nothing; flagged SLA auto-release; supplier privacy projection; pool buyer helper under app_tenant; each receipt credits its buyer’s selected item |
| P4 | backtest vs baselines; leakage shuffle; Locust NFR-01; restore drill; EX-1…5 |

*Correction vs v1.0.1 draft: item-archive and movement-sign tests moved from the P0 list to P1 — those tables land in migration 0002.*

The P0 database tests `test_signup_transaction_as_app_auth` and `test_invite_consume_transaction_as_app_auth` execute the documented transactions as `app_auth`, assert `current_user = 'app_auth'`, and verify committed rows through that role. Signup failure must leave no partial tenant/user/membership rows. Invite tests cover new registration, signed-in acceptance into a second tenant, duplicate membership, expired and revoked links, and replay or concurrent consumption with exactly one committed membership. Separate role tests assert that `app_tenant` cannot read the protected identity/outbox tables or `SET ROLE` to `app_auth`, `app_admin`, or `app_worker`.

## 11. Real-Postgres CI gate

Parser checks are a pre-check only. CI applies migrations to `pgvector/pgvector:pg17`, asserts the extension set **expected at the current migration head**, and runs RLS tests under the non-owner role. No phase merge without green.

```yaml
jobs:
  migrations-real-pg:
    runs-on: ubuntu-latest
    services:
      postgres:
        image: pgvector/pgvector:pg17
        env:
          POSTGRES_PASSWORD: postgres
          POSTGRES_DB: ventureos_test
        ports: ["5432:5432"]
        options: >-
          --health-cmd pg_isready --health-interval 5s
          --health-timeout 5s --health-retries 10
      redis:
        image: redis:7-alpine
        ports: ["6379:6379"]
        options: >-
          --health-cmd "redis-cli ping" --health-interval 5s
          --health-timeout 3s --health-retries 10
    env:
      DATABASE_URL: postgresql+psycopg://postgres:postgres@localhost:5432/ventureos_test
      TEST_ROLE_PASSWORD: ventureos-test
      TEST_REDIS_URL: redis://localhost:6379/0
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install -e apps/api[dev]
      - name: Create non-owner DB roles
        run: |
          psql "postgresql://postgres:postgres@localhost:5432/ventureos_test" -c \
          -v ON_ERROR_STOP=1 -f apps/api/tests/db/roles.sql
      - run: alembic -c apps/api/alembic.ini upgrade head
      - name: Assert extensions expected at current head (no PostGIS ever)
        run: |
          # Expected set grows with migrations: 0001 adds pgcrypto/citext/
          # btree_gist/pg_trgm (4); 0002 adds vector (5). Assert exactly the
          # set defined by migrations up to head — never a fixed count.
          python apps/api/scripts/assert_extensions.py
      - name: RLS + migration tests under non-owner role
        run: pytest apps/api/tests/db -q
```

`assert_extensions.py` derives the expected extension set from the applied migration revisions (P0 head 0001 → 4 extensions; P1 head 0002+ → 5) and fails if any expected extension is missing or if `postgis` is present. *Correction vs v1.0.1 draft: the fixed `grep -qx 5` assertion would fail at P0 because `vector` arrives in 0002.*

## 12. Changelog

**Cross-document review:** Clarified invite, refresh, outbox finalization, and buyer-side stock reservation contracts. Added buyer item references for receipts, aligned phase gates, and corrected the FairMatch tie-break, fixtures, and migration policy duplication.

**v1.0.1 (vs v1.0):**
1. `rfq_visibility` completed: invited suppliers see individual RFQs via `rfq_invitations`; platform sees all; pool branch added in 0004.
2. Policy recursion removed: party checks in `SECURITY DEFINER` helpers (`app_is_rfq_supplier`, `app_is_pool_buyer`) querying only join tables; tested under non-owner role.
3. Items: `archived_at`, archive-only (no hard-delete endpoint); movement sign CHECK (ADR-0015).
4. Supplier `address_text`/`latitude`/`longitude`/`gstin` moved to `supplier_profiles`; `tenants` private, no marketplace read.
5. Membership access is role-separated: `app_tenant` reads self only; `app_auth` has restricted onboarding writes; `app_admin` uses a separate policy.
6. Outbox: per-consumer `outbox_jobs`; claim-tx → commit → provider call → finalize-tx; dead-letter after 5 attempts; stale running reclaim 10 min; retention 30 d / 90 d (ADR-0014).
7. Base units kg/L/unit only; g/ml/bag converted at write (ADR-0015).
8. `allocation_step` on categories/products/allocations; step-aware largest-remainder fixtures (ADR-0015).
9. Migration split 0001–0005 per phase; PostGIS replaced by haversine (ADR-0013); real-Postgres CI gate.

**P0 documentation hardening patch:**
1. Replaced `app.actor_kind` policy bypass with explicit `TO app_auth` / `TO app_admin` / `TO app_worker` policies; `app_tenant` remains least-privilege with no privileged-role membership.
2. Specified signup and invite-consume transaction order and non-owner `app_auth` tests; added the 0001 grants matrix in `GRANTS.md`.
3. Made idempotency user-bound and tenant-nullable for admin calls; set `stock_movements.item_id` to `ON DELETE RESTRICT` while retaining cascade for the dependent inventory cache.
4. Added nullable positive `pack_size` to items and catalog products and required it for bag conversion.

**Consolidation notes (this file):**
- Single baseline: v1.0 content merged with v1.0.1 corrections; unchanged v1.0 tables (`category_spec_keys`, `inventory_levels`, `price_tiers`, `stock_holds`, `quotes`, `counter_recommendations`, `purchase_orders`, `goods_receipts`, `supplier_metrics`, copilot, intelligence) carried over with base-unit CHECKs aligned to kg/L/unit.
- `purchase_orders.pool_id` is a bare uuid in 0002; its FK to `demand_pools` is added in 0004 (consequence of the migration split).
- Items API: `DELETE /items/{id}` replaced by `POST /items/{id}/archive` (ADR-0015).
- CI extension assertion made head-aware; item-archive/movement-sign tests moved to the P1 gate (fixes approved at doc sign-off).
- REQUIREMENTS baseline is v1.2.1 (editorial patch applied).
