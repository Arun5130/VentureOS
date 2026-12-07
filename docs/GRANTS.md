# Database grants — migration 0001

This matrix lists direct table privileges for the four non-owner roles in migration 0001. `R` = SELECT, `C` = INSERT, `U` = UPDATE, `D` = DELETE, and `—` = no table privilege. The migrator owns the tables. Every application role has `NOBYPASSRLS`; all applicable tables use both `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`.

| 0001 table | `app_tenant` | `app_auth` | `app_admin` | `app_worker` |
|---|---:|---:|---:|---:|
| `tenants` | R | R, C | R, C, U, D | — |
| `users` | — | R, C, U | — | — |
| `memberships` | R | R, C | R, C, U, D | — |
| `auth_refresh_tokens` | — | R, C, U | — | — |
| `auth_links` | — | R, C, U | — | — |
| `verification_requests` | R, C | — | R, U | — |
| `audit_log` | C | C | R, C | C |
| `outbox_events` | — | — | R | R, C, U* |
| `outbox_jobs` | — | — | R, U | R, C, U |
| `processed_events` | — | — | R | R, C |
| `idempotency_keys` | R, C, U | — | R, C, U | — |
| `notifications` | R, U | — | R, C, U | C |

`app_tenant` has **no direct table privilege** on `users`, `auth_refresh_tokens`, `auth_links`, `outbox_events`, `outbox_jobs`, or `processed_events`. Do not grant table-level privileges to `PUBLIC`. App roles must not own these tables, have `BYPASSRLS`, or be members of each other; in particular `app_tenant` cannot `SET ROLE` to `app_auth`, `app_admin`, or `app_worker`.

## Row-policy boundaries

Direct grants do not bypass RLS. Policies are explicitly scoped with `TO`:

- `app_tenant`: tenant, membership-self, marketplace, and party-scoped rows only. `idempotency_keys` requires both the current `user_id` and `tenant_id`.
- `app_auth`: restricted identity transactions, including signup, refresh-token rotation, and invite/reset-link operations. It can insert/read its signup tenant and manage identity rows under auth-specific policies.
- `app_admin`: separate platform policies, activated only through the dedicated admin DB credential after application authorization. `app_tenant` is not granted membership in this role.
- `app_worker`: outbox dispatch/claim/finalize, processed-event deduplication, and notification creation under worker policies.

The `app.actor_kind` setting is not an authorization input. RLS decisions use the database role plus the tenant/user context settings where applicable. Audit `actor_kind` remains descriptive row data.

The only outbox write path available to `app_tenant` is EXECUTE on `app_enqueue_outbox_event(...)`, a narrowly scoped SECURITY DEFINER function owned by `app_worker` with a fixed `search_path`. It derives tenant context itself and inserts in the caller's transaction; revoke EXECUTE from `PUBLIC` and grant it only to `app_tenant`. This function grant does not confer direct table access.

Revision `0001_outbox` grants `app_admin` execution of `app_enqueue_verification_result(...)` to append a verification decision event in the same transaction as the reviewed request. The function is owned by `app_worker` and only emits that event type. The table privilege matrix stays the same.

## Append-only and tenantless-call constraints

`audit_log` is append-only; its trigger/policies provide no update or delete path. `outbox_events` event payloads are immutable, while `app_worker` may update dispatch bookkeeping (`dispatched_at`, attempts, and error fields). `processed_events` is insert-once. The worker commits its marker, database effect, and job success in one transaction so replay cannot commit the effect twice. The grants above intentionally omit mutation privileges not needed by each role.

`U*` is column-level UPDATE only on `outbox_events.dispatched_at`, `dispatch_attempts`, and `last_error`; the event envelope and payload are immutable to the worker.

### Scheduled outbox retention

The separate `outbox_maintenance` login has EXECUTE on `app_prune_outbox(integer)` and no direct outbox table grants. The function runs as `outbox_retention_owner`, a dedicated non-login role with role-scoped RLS policies on the event, job, and deduplication tables. Its column-level UPDATE privileges support row locking, and the policies deny updates. The app roles and `PUBLIC` cannot execute the function. [Retention runbook](./OUTBOX_RETENTION.md)

`idempotency_keys.user_id` is required and participates in the unique key `(user_id, tenant_id, endpoint, key)` with `NULLS NOT DISTINCT`. Tenant API calls are constrained to the current tenant and user. Admin calls may use `tenant_id IS NULL`, but remain constrained to `app_current_user_id()` so one administrator cannot replay another user's key.

### FairMatch pools

Migration `0004_fairmatch` forces RLS on pools, commitments, and allocations. Tenant roles can read their own commitments and shares. The pool-buyer helper enables participant RFQ reads, and the invited-supplier policy enables aggregate RFQ reads. The supplier endpoint serves rounded coordinates, critical specs, dates and aggregate quantity. Buyer items and commitments stay outside that projection.

Buyers use the existing actor- and tenant-bound approval records. A scoped database function checks buyer membership, the exact allocation payload, the reviewed hash, and both deadlines before recording a decision. Tenant roles cannot directly update allocations or issue pool POs. The worker creates group RFQs, reserves the selected quantity, and converts the hold after unanimous approval. Deferred database checks tie the pooled RFQ, quantity, approval records, orders, and individual holds together.

### Intelligence

Migration `0005_intelligence` forces RLS on forecasts and reorder recommendations. The API reads only the active tenant's rows. A buyer or owner can dismiss a pending recommendation. The tenant role cannot write forecasts, recommendation quantities, or evidence. Composite keys keep each recommendation and its forecast attached to the same tenant and item. The worker has scoped reads for the movement inputs, inventory position, open POs, RFQ budgets, and catalog tiers.
