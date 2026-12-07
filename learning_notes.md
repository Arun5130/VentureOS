# VentureOS learning notes

## P0 · PostgreSQL foundation and onboarding

### Migrations

A migration is a versioned change to the database schema. Alembic applies revision `0001` and records the revision in the database. This revision creates the identity, verification, audit, outbox, idempotency, and notification tables. The schema and its access rules live in separate SQL files so each can be reviewed alongside the relevant architecture or grants section.

SQL makes the PostgreSQL-specific behavior visible, including row policies, column grants, and `NULLS NOT DISTINCT`. The tradeoff is database portability. The test workflow applies the migration to PostgreSQL and checks that the extensions match the current revision.

### Table privileges and row-level security

A table grant controls which operations a role may perform. Row-level security (RLS) controls which rows those operations can see or change. We use both. For example, the tenant role may read memberships, but its policy returns only the current user's memberships, even when that user belongs to several tenants.

The application uses separate database credentials for tenant, identity, admin, and worker operations. The API must authenticate the user and set the correct transaction-local context. This design contains mistakes such as a missing tenant filter in a query. It adds connection and role-management overhead that tests under a migration credential would hide. The tests connect under the actual runtime roles, compare privileges with the grants matrix, and check tenant and user isolation.

### Atomic onboarding and single-use invites

A transaction commits a group of writes together. Signup creates a user, tenant, owner membership, and audit entry in one transaction. Password hashing happens before identity rows are written, keeping the expensive Argon2id computation outside the row locks taken by those writes.

Invite consumption locks the link row before adding a membership. A new user registers, and an existing user joins through an authenticated identity supplied by the caller. Two callers can compete for the same link, but only one can commit a membership using it. Row locking serializes attempts on a single invite. Failed attempts roll back their writes. The tests exercise new and existing accounts, failed registration, expired and revoked links, and concurrent consumption.

### Transactional outbox

An outbox stores an event alongside the business write that produced it. Once the transaction commits, a background worker can deliver it. Revision `0001` creates the event, job, and deduplication tables. A restricted enqueue function lets the tenant role append an event without direct event-table access. The function derives the tenant from the transaction context.

This approach keeps event creation atomic and leaves delivery asynchronous. The worker will need retry and deduplication because delivery can repeat. The first test exercises the write boundary by checking that a rolled-back enqueue leaves no event for the worker. The dispatch loop and replay drill belong to the worker implementation.

### Verification

PostgreSQL 17.12 applied revision `0001`, rolled it back to base, and reapplied it successfully. The extension check and all nine database integration cases passed. The GitHub Actions database workflow runs the same migration and integration checks with separate role logins.

## P0 · HTTP authentication and tenant sessions

### Access tokens and refresh cookies

An access token is a signed, short-lived credential for API calls. The client receives a 10-minute JWT and is expected to keep it in memory. The server keeps the longer-lived refresh session in PostgreSQL and stores a SHA-256 digest of the random token sent in the HttpOnly cookie. The browser stores the raw token. A database copy contains only its lookup digest.

The API validates the JWT signature, issuer, audience, and expiry before checking the membership or platform-admin flag in PostgreSQL. This costs a database lookup on an authenticated request, but a role change takes effect immediately. Logout clears the cookies and revokes the refresh family. An access JWT already issued can still be accepted until it expires if the user retains their role.

### Rotation and reuse detection

Rotation replaces a valid refresh token with a fresh one and revokes the token presented. Both writes commit together. Each replacement keeps the original family's 30-day expiry. When an old token is reused before expiry, the service revokes the family and commits that change before returning HTTP 401. Raising the error inside the transaction would roll the revocation back.

The service locks the user row and rereads the refresh record after acquiring that lock. This gives login, refresh, switch, and logout a common serialization point. It also serializes sessions on different devices for the same account. The concurrent test shows that two requests using the same token get one successful rotation and one rejection, and that the successful response's replacement cannot refresh after reuse revokes the family. The future web client's single-flight refresh is important because simultaneous requests can otherwise trigger reuse handling.

### CSRF and tenant selection

Browsers attach cookies automatically. Cookie-backed mutations require the client to read the CSRF cookie and send the same value explicitly in a header. The server also verifies that the value was derived from the current refresh token, so a copied matching cookie and header from another session will fail. The refresh cookie is scoped to `/api/auth`. The CSRF cookie uses `/` so the same-origin app can read it.

The refresh record carries the active tenant. Tenant switching verifies that the bearer identity matches the refresh session and checks membership in the destination before it rotates. When login omits the tenant, the API uses the earliest membership. Users can explicitly select a workspace or request a tenantless platform-admin session. Tests cover cross-account rejection, tenant persistence during refresh, and membership or admin privilege removal.

### Running the API

The app factory reads `VENTUREOS_AUTH_DSN`, `VENTUREOS_TENANT_DSN`, and `VENTUREOS_JWT_SECRET`. Use separate database credentials for `app_auth` and `app_tenant` and a randomly generated signing secret of at least 32 bytes. Run `uvicorn ventureos.main:create_app --factory` with the API package installed. The browser-facing same-origin HTTPS deployment forwards `/api/auth/*` to the API's `/auth/*` routes.

### Verification

All 16 PostgreSQL 17 integration tests passed after rolling back and reapplying migration `0001`. The HTTP cases exercise the browser cookie contract through an HTTPS test client and connect to PostgreSQL with the same roles used by the application.

## P0 · Invite links and password recovery

### Bearer links and authorization

A bearer link lets whoever holds its secret attempt the action it authorizes. Owners can issue role-bound invitations for their active tenant, and the invite row determines the membership role. The API exposes the random secret once and stores its digest. New recipients register when consuming the invite. Existing recipients prove account ownership with their bearer session. Owners can revoke unused invitations, and the row lock in the consume transaction ensures only one request succeeds.

A password reset changes a global credential. A tenant owner can therefore recover a buyer or supplier whose only membership is in that tenant. Both issuing and consuming the reset check that boundary. For example, if the recipient joins a second tenant after the link was issued, the link can no longer change their password. The tradeoff is that shared accounts and owners require the separate platform-admin recovery procedure.

### Credential changes and accountability

Password change proves knowledge of the current password. Recovery proves possession of a valid reset link. Both update the password hash, advance its version, and revoke outstanding refresh sessions and reset links in one database transaction. The API checks the password version on bearer requests, which invalidates prior access tokens immediately even if they have time left before expiry.

Platform administration requires confirmation through two trusted channels before issuing a reset. The application records which channels the administrator attested to and ties the event to a recovery case and target account. The actual verification happens outside the software. This preserves a reviewable record without storing the conversation or the reset secret. [Recovery runbook](docs/ADMIN_PASSWORD_RECOVERY.md)

### Verification

All 21 PostgreSQL 17 integration tests passed after reapplying migration `0001`. The recovery cases cover expired and revoked invites, an owner attempting to reset a user outside their tenant, an account joining a second tenant before using a reset link, old-session invalidation, and two concurrent attempts to consume one admin reset.

## P0 · Supplier verification and the outbox worker

### One commit for a decision and its event

A supplier-capable tenant submits a verification request. A platform administrator records an approval or rejection with a reason. The decision, audit row, outbox event, and saved HTTP response commit together. If any write fails, the request stays pending and the worker has no event to act on. The API uses the admin role's restricted enqueue function for this event and the worker uses its separate database credentials to deliver it.

### Idempotency at the HTTP boundary

An idempotency key gives retries a stable identity. We scope it to the user, tenant, and endpoint. A completed request returns its saved response, while changing the request body for the same key produces a conflict. A PostgreSQL transaction-scoped advisory lock lets a simultaneous retry receive a 409 without waiting for the first request. The unique constraint and stored body hash are still the source of truth. An advisory hash collision can briefly delay an unrelated request, but cannot return the wrong response.

### Claim, retry, and replay

The dispatcher creates one job per subscribed consumer. Workers use `FOR UPDATE SKIP LOCKED` to claim available jobs without waiting on another worker's claim, then commit before running consumer preparation. A PostgreSQL notification wakes the worker after an event commits. One-second polling catches work if a notification is missed and retries when their backoff expires.

The worker checks the attempt number and worker ID again when finalizing. It saves the notification, deduplication marker, and successful job status together. A failed effect rolls back and is retried. After five attempts the job remains queryable in dead-letter status. A stale lease becomes eligible for a new worker, and the old worker is prevented from writing after the new claim. This gives at-least-once execution with one committed database effect, at the cost of tracking leases and deduplication.

### Running the worker

Apply Alembic through `0001_outbox`. Set `VENTUREOS_ADMIN_DSN` for the API's `app_admin` connection and `VENTUREOS_WORKER_DSN` for the worker's `app_worker` connection. Run `python -m ventureos.worker` with the API package installed. The worker reports dead letters in its logs. Scheduled retention remains a separate maintenance task because the worker's application credentials cannot delete outbox rows.

### Verification

All 25 PostgreSQL 17 integration tests passed after rolling back and reapplying the migrations. The crash drill exits a worker process after it commits a claim, starts a new worker after aging the lease, and explicitly replays the job. The result is one supplier notification and one deduplication marker. Separate tests cover rollback of a partially written effect, retry exhaustion, stale claim rejection, commit-time wake-ups, and HTTP idempotency.

## P0 · Redis rate limits and service readiness

### Shared counters

A rate limit caps how many requests a caller can make in a period. The API stores one-minute counters in Redis so that requests routed to different API processes still use the same budget. Login has a client-address limit and a separate limit for the case-normalized account. This slows password guessing from one address and guessing against one account from multiple addresses.

A Redis Lua script checks both budgets and increments them in one atomic operation. A request rejected by one limit does not spend the other budget. The counters expire automatically, and a 429 response tells the caller how many seconds to wait. The fixed-window design is easy to reason about, although requests near the boundary can arrive in a burst. Keys contain keyed digests of identifiers so account emails and client addresses are not stored in plain text.

### Dependency failure

Liveness answers whether the process can serve a request. Readiness checks whether PostgreSQL and Redis are usable. If Redis is down, the API returns 503 for operations that require a rate-limit decision. This preserves the protection at the cost of temporarily preventing sign-in, refresh, and recovery. Logout remains available so a signed-in user can revoke a session.

Set `VENTUREOS_REDIS_URL` for the API. Instances in one deployment share Redis and the signing secret. Set `VENTUREOS_REDIS_NAMESPACE` when multiple deployments share a Redis instance. For a reverse proxy, configure the ASGI server to trust forwarded client addresses only from that proxy. The API uses the resulting client address and does not read forwarding headers itself.

### Verification

All 29 tests passed with PostgreSQL 17 and Redis 7 after rolling back and reapplying the migrations. Tests cover shared budgets across two API instances, concurrent consumption, expiry, forwarding-header handling, readiness when either dependency is down, and logout during a Redis outage.

## P0 · Trace IDs, metrics, and the Grafana overview

### Connect one request to its worker job

A trace ID correlates records from the same operation. The API accepts a valid UUID or creates one, returns it in `X-Trace-Id`, and uses it in JSON request logs and audit rows. A verification decision also records the ID in the outbox event headers. The worker reads that header when it logs attempts after dispatch or replay. This lets us follow a delayed notification back to the HTTP decision that caused it.

The ID is only for correlation. Baseline logs record route templates and outcomes. They omit raw URLs, request bodies, cookies, and exception messages. The API records generic errors with enough metadata to find the matching audit event or worker attempt.

### Counters, histograms, and gauges

Counters count things that happened, such as accepted API requests and dead-letter outcomes. A histogram groups request durations into buckets so Prometheus can estimate p95 across requests. A gauge can go up or down, so it represents current queue depth. Workers share one PostgreSQL queue, so the dashboard takes the maximum across workers' backlog gauges. It sums worker outcome counters to count work performed by separate workers.

The tradeoff is that these charts are aggregate views. Metrics use bounded labels such as route templates and job outcomes. A UUID, email address, or trace ID would create a new series for each value. Use logs and the audit table to investigate an individual request.

### Running and viewing the metrics

Apply Alembic through `0001_observability`. The API serves Prometheus data at `/metrics` (or `/api/metrics` through the same-origin rewrite). To use the structured application log for each request, start Uvicorn with `--no-access-log`. The worker serves `/metrics` on port `9101` on loopback by default. Set `VENTUREOS_WORKER_METRICS_HOST` and `VENTUREOS_WORKER_METRICS_PORT` if the scraper uses a different private interface.

For a same-host setup, configure Prometheus to scrape the API and worker at `127.0.0.1:8000` and `127.0.0.1:9101`. Import the [Grafana overview](ops/grafana/ventureos-overview.json) and select that Prometheus data source. Copilot costs will appear on the same dashboard once that phase produces real usage metrics.

### Verification

All 31 integration tests passed with PostgreSQL 17 and Redis 7 after rolling back and reapplying the migrations. The notification crash-and-replay test traced a decision through its audit row, event, and worker logs. A live smoke test scraped the expected series from both application processes. Grafana imported all six dashboard panels and resolved the selected Prometheus data source.

## P0 · Scheduled outbox retention

The API and notification worker use credentials without table deletion privileges. A scheduled maintenance process connects with its own login and can execute one bounded PostgreSQL function. The function's non-login owner has RLS policies on the three outbox tables. This isolates cleanup from normal request handling and job delivery. The tradeoff is provisioning the maintenance credential and scheduling the command separately.

The retention clock starts at completion or dead-lettering. Each event can have several consumer jobs, so an old succeeded job can expire while a newer dead job remains. The event and all of its deduplication markers stay until the last job is removed. This protects replay history while any job can still run.

Cleanup locks candidate events and skips locked jobs. An administrator can be requeuing a job at the same time. Skipping that row and checking whether any children remain prevents cleanup from deleting the requeued work or its parent event. The tests exercise that race with separate real PostgreSQL connections. [Deployment and scheduling steps](docs/OUTBOX_RETENTION.md)

### Verification

All 35 integration tests passed after rolling back and reapplying the migrations on PostgreSQL 17 with Redis 7. The tests verified both retention windows, mixed-age events, a concurrent requeue, restricted permissions, the non-pruning CLI check, and the cleanup command's batch cap.

## P0 · Module boundary checks and local retention verification

Import Linter checks Python import edges in CI. Each domain can import its own internals. A direct call to a permitted peer goes through that peer's service. For example, FairMatch can import procurement's service, and a direct import of procurement's repository fails the check. Copilot tool modules can import domain services. A direct service import in the orchestrator fails. The linter checks import paths, while grants and integration tests check database permissions.

The local retention check ran at Alembic revision `0001_retention` against the persistent Docker dev database and returned `outcome=ready`. The check verifies the maintenance login and function grant without pruning. The local credentials live in the private, ignored `.env` file. All eight import contracts passed, and temporary probe packages verified both permitted service imports and prohibited direct dependencies.

## P1 · Buyer inventory and the stock ledger

An append-only ledger records every stock receipt, consumption, or adjustment. The inventory level is a cached sum for quick reads. The write path takes an item row lock before reading the old balance. Reading in a separate statement after acquiring the lock lets a waiting writer see the prior transaction's committed balance. Concurrent updates to the same item serialize, while updates to different items can proceed independently.

A stock movement, its cached balance, and its outbox event commit together. The API transaction also saves the audit row and idempotency response. This gives a retry one movement and one event, and an error can roll back the whole operation. Separate tenant-scoped foreign keys require a ledger or cache row to name an item in the same tenant. The cache cascades for an item with no history. The ledger restricts deletion for items with history, and the API archives items.

Movement inputs can use kg, L, unit, g, ml, or a bag size defined on the item. The service uses exact decimal conversions and rejects a quantity that cannot be represented to three decimal places. Changing the base unit once movements exist would change the meaning of the historical quantities, so that edit is rejected. Buyer balances may go negative and the low-stock view flags them.

Category declarations control which spec fields an item accepts. Critical fields must use a declared enum value. Equivalent inputs such as “Grade AA” and “grade-aa” store the same declared value. Declared non-critical fields accept free text. The integration tests provision their own category fixture. The shared demo categories and CSV import are later P1 work.

### Verification

Migration `0002` rolled back to the P0 head and reapplied on PostgreSQL 17. All 40 integration tests passed with Redis 7. The inventory tests cover declared specs, unit conversion, archival, tenant isolation, concurrent updates, append-only and foreign-key constraints, and rollback after failure. All eight import contracts passed.

## P1 · Historical consumption CSV

The ledger now keeps two times. `occurred_at` answers when stock moved, and `created_at` answers when VentureOS recorded it. For example, importing January usage in July saves January as the occurrence date and July as the creation date. The older rows were backfilled from their original creation timestamps. Future forecasting can use the occurrence date from the ledger or event payload.

The import takes UTF-8 CSV as the request body with `item_id,occurred_at,quantity,unit`. Put positive amounts in the file. The service converts them to negative consumption movements, using the same unit and precision checks as manual entries. A date-only value uses the tenant's timezone, and a timestamp includes its offset. The API returns a report in file order. Bad data rejects a row, while malformed CSV syntax fails the file before any writes.

Accepted rows go through the same ledger, balance, and event code as manual entries. The batch processes items in a consistent lock order, avoiding opposite lock orders between concurrent imports. To report several accepted or rejected rows while keeping retries safe, the API commits the accepted rows and their audit events with one saved response. A retry uses the original idempotency key and the same CSV bytes. A different key represents a new import.

### Verification

All 44 integration tests and all eight import contracts passed. PostgreSQL 17 preserved a pre-existing movement's timestamp during the migration. Tests imported 18 months of daily consumption, checked per-row rejection and idempotent replay, and verified that a failure on the second audit write rolled back the entire accepted batch.

## P1 · Supplier catalog and keyword discovery

The supplier profile is public to marketplace participants and writable by its owning supplier. Verification requests remain the source of truth. A database trigger updates the cached profile badge in the same transaction as the review and initializes the badge if a profile is created later. Both paths use a per-supplier lock so profile creation and review cannot leave the cache stale. This gives an immediate badge update with a small amount of extra database work per review.

Catalog availability is on-hand stock minus reserved stock. A supplier cannot lower on-hand below the reserved amount, and the database enforces the same bound. Archiving removes a product from search and keeps its row, current tiers, and existing holds. The supplier-facing API still uses the planned DELETE route, with archive semantics behind it.

Price tiers use half-open ranges. With one tier at five to ten kilograms and another starting at ten, exactly ten belongs to the second tier. PostgreSQL's range exclusion constraint prevents overlaps even if a write bypasses API validation. Tier replacement locks the product and commits the full replacement in one transaction.

Trigram search compares short pieces of text. Buyers can filter by category, base unit, MOQ, and available stock, and products remain discoverable while an embedding is pending. Creating a product or changing its searchable text writes an outbox event with the catalog change. Text edits also clear the previous embedding. The tradeoff is that this slice matches wording and spelling, while semantic matches such as synonyms depend on the upcoming embedding and vector-ranking work.

### Verification

Migration `0002_catalog` rolled back to the consumption revision and reapplied. All 50 integration tests passed on a fresh PostgreSQL 17 database with Redis 7, and all eight import contracts passed. Tests checked the database price exclusion rule, archive visibility and preserved holds, embedding invalidation, and a profile creation that waited for a concurrent verification review.

## P1 · Embedding worker and vector search foundations

An embedding is a numeric representation of text. The catalog worker accepts a provider through an interface, computes a vector after committing its job claim, and checks its shape and numeric values before saving it. It treats the catalog event ID as the requested revision. If a supplier changes a product while the worker is computing a vector, the old job can finish without replacing the newer product's result. The stored model identifier keeps vector queries from comparing embeddings generated by different models.

PostgreSQL calculates exact cosine distances for products that pass the same category, unit, MOQ, and available-stock filters as keyword search. The tests use deterministic vectors so they can prove the ordering without an external service. A circuit breaker pauses outbound requests after repeated failures and only allows one probe when the pause expires. Existing outbox retries and the dead-letter state record failures at the job level.

The approved provider is Google Gemini with `gemini-embedding-2`. Request 1,536 dimensions to match the existing `vector(1536)` column. The approved ranking approach blends keyword and semantic ranks so products whose embeddings are pending can still appear. The current HTTP search serves trigram results, with the Gemini adapter and blended ranking still to be wired. [Gemini embeddings documentation](https://ai.google.dev/gemini-api/docs/embeddings#control-embedding-size)

### Verification

All 57 integration tests passed in a fresh PostgreSQL 17 database with Redis 7, and all eight import contracts passed. The migration check preserved existing catalog events, and the tests verified stale-job rejection, exhausted retries, circuit recovery, model isolation, and exact cosine ordering.

### Checkpoint before Gemini integration

- Next task is P1 FR-SUP-03 and FR-SUP-04. Wire Gemini into the existing catalog worker and buyer search, blend the candidate ranks, and preserve the trigram fallback and search mode flag.
- Start with `apps/api/ventureos/embedding_provider.py`, `apps/api/ventureos/worker.py`, `apps/api/ventureos/suppliers/service.py`, and `apps/api/ventureos/supplier_http.py`. Reuse revision `0002_embeddings` and its worker grants.
- Test the provider with a stub first. Live verification will require `GEMINI_API_KEY` in the private, Git-ignored `.env`. Keep the key out of chat, logs, and source control.
- Keep the agreed P1 scope and clean module boundaries. Ask before decisions that materially affect architecture or functionality, state any required manual input, and update these notes with implementation decisions and verification.


## P1 · Gemini catalog embeddings and hybrid search

FR-SUP-03 and FR-SUP-04 use the existing `0002_embeddings` schema and worker grants. Both processes read `GEMINI_API_KEY` from their environment. Start the combined notification and catalog worker with `python -m ventureos.worker`. With the key absent, the worker continues processing notifications and leaves catalog events queued. The API serves trigram search.

The worker sends catalog text to `gemini-embedding-2` as a document. The API sends buyer text with the search-query prompt. Both request 1,536 dimensions and validate and normalize the response. The API checks buyer access and filtered vector availability before contacting Gemini, then opens a fresh tenant transaction for results. [Gemini retrieval formats](https://ai.google.dev/gemini-api/docs/embeddings#task-types)

The API returns `mode=hybrid` when eligible vectors participate. Each product earns `1 / (60 + rank)` from each list it appears in. Equal scores favor the better keyword rank, then product ID. Applying the response limit after fusion keeps the first result stable as the limit changes. Empty queries, missing eligible vectors, and provider failures use the filtered trigram path and return `mode=trigram`.

### Verification

The HTTP transport stub verified the endpoint, authentication header, document and query prompts, requested dimensions, and normalized output before the first live request. One synthetic query then returned a validated 1,536-component vector from Gemini. The buyer route tests cover combined ranking, pending keyword matches, semantic-only matches, availability filtering, and fallback on provider failure.

The final fresh PostgreSQL 17 and Redis 7 run passed all 63 tests. All eight import contracts passed. An earlier full run had one failure in the existing invitation-expiry test. It passed on the fresh run without an identity-code change.

### Checkpoint before the P1 cross-check

The approved Gemini worker and buyer search slice is complete. For deployment, supply the key to both process environments and use the combined worker entry point above. The live smoke check used synthetic text. Worker persistence and buyer search were exercised with test products and deterministic vectors.

## P1 cross-check and manual RFQ slice

- **Business context (FR-CTX-01–06).** The API and migrations cover items, declared specs, reorder thresholds, the stock ledger, and historical CSV import. The tests exercise quantity conversion, ledger and cache consistency, archival, and tenant isolation.
- **Supplier network (FR-SUP-01–05).** Profiles, verification badges, catalog and price tiers, and keyword and hybrid search have integration coverage. Gemini passed a synthetic adapter check and search orchestration passed with deterministic vectors. Live Gemini from catalog event through buyer search remains unverified. Quote acceptance still needs to create stock holds atomically. The verification penalty belongs in quote scoring.
- **P1 exit.** The 100-way last-stock test, remaining RFQ and PO transitions, demo seed, and buyer and supplier screens remain open. The manual café story is the phase gate.

Revision `0002_rfq` adds individual drafts, invitations, and quotes. A draft copies the buyer item's category, specs, and base unit. The first invitation opens the RFQ and starts its seven-day response window. Invited suppliers see the request and their own quote history. The supplier response omits the buyer's internal item ID and budget. Buyers can cancel the request.

A supplier can quote an active product it owns, in the requested category and unit, at or above MOQ. A quote records the product's GST rate and defaults to seven days of validity. A revision creates a new ID and supersedes the previous version in the same transaction. RFQ changes and quote mutations share a per-RFQ transaction lock. The database enforces one active quote per supplier and RFQ. Quote submission leaves stock untouched. The application checks deadlines on quote writes. Background expiry and the close route remain part of the RFQ lifecycle work.

### Verification

The migration upgraded, rolled back to `0002_embeddings`, and reapplied on disposable PostgreSQL 17. All 66 integration tests and all eight import contracts passed. The RFQ tests cover tenant and invitation boundaries, deadline rejection, quote history, concurrent revisions, and the absence of stock reservations on quote writes.

### Checkpoint before quote acceptance

Continue with persisted RFQ expiry, then deterministic quote comparison and single-quote acceptance. Keep reservation and PO creation in one transaction and verify the 100-way last-stock case before starting the receipt flow.


## P1 · RFQ expiry, quote comparison, and individual orders

Revision `0002_orders` adds the individual purchase order record and reliability counters. The combined worker periodically closes due RFQs and emits one `rfq.closed` event per transition. A buyer can also persist expiry through the close route once the deadline passes. Both paths coordinate with submissions and acceptance through the per-RFQ transaction lock.

Quote comparison filters by RFQ and quote deadlines, requested quantity, delivery window, unit price budget, product status, critical specs, MOQ, and available stock. Among eligible quotes, lower price and lead time score higher using min–max normalization. A tied factor gives every eligible quote its full weight. The reliability prior is `(on_time + 3.5) / (terminal + 5)`. Unverified suppliers receive 90% of their reliability value. MOQ fit is the product MOQ divided by requested quantity. Contributions use six decimal places and sum to the reported score. Equal scores sort by quote ID. Buyers can supply scoring weights when creating the RFQ.

Acceptance rechecks the quote and buyer item. A narrow PostgreSQL function verifies buyer membership and reserves only available stock, with the quote supplying the product and quantity. The accepted quote, PO, hold, RFQ close, superseded quotes, audit, and outbox events commit together. Deferred checks tie the accepted state and stock hold to the same PO. The order stores INR totals rounded half-up at each step. The reservation function runs under a dedicated non-login role provisioned by the migration.

### Verification

All 71 integration tests and eight import contracts passed. The migration round trip and the eight procurement tests passed again after narrowing the reservation grants. The 100-request test created one PO and one active hold. The other 99 requests returned `409 INSUFFICIENT_STOCK`. The test database allows 225 connections because each HTTP request can hold an auth connection and a tenant connection.

### Checkpoint before PO receipt

Continue P1 with full receipt, buyer ledger credit, supplier stock deduction, and supplier metrics. Then complete PO cancellation, non-delivery and flagged resolution, counter-offer recommendations, and the seeded café demo and screens.


## P1 · Full purchase order receipts

A buyer receives an individual PO through `POST /pos/{id}/receive`. The PO supplies both the quantity and the buyer item, and the request can include a note. The selected item can still receive stock if it has been archived. An item whose category or base unit changed since the order returns a conflict. An archived supplier product can fulfill an existing hold.

The transaction locks the PO and buyer item, consumes the supplier's matching hold, and deducts the same quantity from on-hand and reserved stock. This leaves supplier availability unchanged at receipt. The existing ledger service credits the selected buyer item. An append-only receipt records the ledger movement and sets the PO status to received. The hold, ledger, receipt, PO state, audit, events, and idempotency response share a commit boundary. Deferred constraints require the receipt, PO, ledger movement, and consumed hold to agree.

The worker reads the committed receipt by event ID, PO ID, and buyer tenant. It adds one terminal outcome and one lead-time sample per receipt. It counts an on-time receipt when the server receipt time is at or before the PO delivery deadline. Lead time is measured from PO creation. Reliability updates after outbox processing, and replay preserves the totals.

### Verification

All 75 integration tests and all eight import contracts passed. The migration rolled back and reapplied on a clean database, and an order accepted at `0002_orders` was received after upgrade. Downgrade rejects a database with completed receipts so the receipt record and stock effects remain paired. The tests cover archived items and products, an incompatible buyer unit, concurrent receipts, failure after stock updates, late delivery, and outbox replay.

### Checkpoint before PO cancellation

Continue with buyer and supplier PO cancellation, stock-hold release, and cancellation metrics. Then implement the non-delivery reminder and expiry, flagged resolution and SLA, counter-offer recommendations, and the seeded café demo and screens.

## P1 · Purchase order cancellation

A buyer can cancel a created individual order. A supplier can cancel a created or flagged order. The optional reason is stored with the order. The cancellation and receipt paths lock the same PO row and recheck its state after waiting. Reusing the original idempotency key returns the saved cancellation response.

Stock release decrements reserved quantity and leaves on-hand quantity intact. A narrowly scoped database function can release a hold on an archived catalog product and derives the product and quantity from the order. The hold, cancelled PO, audit record, saved response, and outbox event commit together. The database requires the cancelled PO, released hold, and cancellation event to match at commit.

The worker counts a supplier cancellation as one supplier cancellation and one terminal outcome. A buyer cancellation leaves reliability unchanged. The worker matches the event ID against the committed order so outbox replay or a second event for the same order cannot apply the penalty again.

### Verification

All 79 integration tests and all eight import contracts passed. The migration rolled back and reapplied on a clean database. An order accepted at `0002_receipts` cancelled after upgrade. The migration refuses to remove cancellation metadata once cancelled orders exist. Tests cover archived catalog stock, tenant boundaries, supplier penalties, replay, rollback after a failed audit, and receipt competing with cancellation.

### Checkpoint before PO delivery lifecycle

Continue with the PO delivery reminder and non-delivery expiry from FR-PRC-07. Add the flag and admin resolution paths with the seven-day SLA, release the hold on terminal resolution, and keep flagged inaction out of supplier penalty metrics. Then return to counter-offer recommendations and the seeded café demo and screens.

## P1 · Delivery reminders, expiry, and flagged orders

The worker revisits open orders five and seven days after the delivery deadline. It sends one in-app reminder to the buyer tenant's buyers and owners, then expires an open unflagged order at seven days. If the worker resumes after expiry is already due, it skips the obsolete reminder. The notification API lists and acknowledges only the current user's notifications in their active tenant.

A buyer can flag an open order before its non-delivery cutoff. The flag starts a seven-day SLA and keeps the hold active. The admin queue lists flagged orders by SLA deadline. A tenantless platform admin can close the order as unresolved with a recorded reason, and the worker does so automatically when the SLA passes. Buyers still record physical receipts and suppliers still cancel through their existing endpoints.

The worker and admin lock the order and release the matching hold in one transaction. The release restores availability without changing on-hand stock. The committed `po.expired` event adds one non-delivery and one terminal outcome to supplier metrics. Unresolved flagged orders record closure without a reliability penalty. The worker skips rows held by another transaction and revisits them on a later sweep.

### Verification

The final fresh PostgreSQL 17 and Redis 7 run passed all 83 integration tests and all eight import contracts. The first full run failed during quote setup in the existing 100-request contention test. The isolated contention test and the fresh full run both passed. The migration rolled back and reapplied on a clean database, and the combined worker reminded, expired, and counted a non-delivery for an order accepted before upgrade. Downgrade refused to proceed after lifecycle records existed.

### Checkpoint before counter-offer recommendations

Continue with FR-PRC-04 deterministic counter-offer recommendations and an explicit human send. Then complete the deterministic seed, buyer and supplier screens, and the manual café demo that gates P1.

## P1 · Deterministic counter-offer recommendations

A buyer requests a recommendation for a specific active quote on an open RFQ. The target quote and its competitors must meet the RFQ's quantity, delivery, category, unit, critical specs, MOQ, and current stock checks. The recommendation is the lowest of 95% of the target ex-GST unit price, the buyer's unit-price budget if set, and the lowest eligible competing supplier price if present. The result rounds down to four decimal places. If that yields no positive price, the API returns a conflict.

The calculation creates a private draft with its pricing inputs. An explicit send checks the same RFQ and quote version under the RFQ lock. It records which buyer sent it and adds one audit row and outbox event. The chosen supplier sees the sent price and quote reference on the RFQ. The sent price is advisory. Suppliers can respond through the quote revision route, and buyers place an order through the existing quote acceptance route.


### Verification

All 89 integration tests and all eight import contracts passed. Tests covered deterministic pricing, draft visibility, stale versions, concurrent sends, and the absence of stock holds and purchase orders when sending. The migration rolled back and reapplied on a clean schema. A synthetic quote created at `0002_po_lifecycle` supported draft creation and explicit send after upgrade.

### Checkpoint before the demo seed

Continue P1 with the deterministic demo seed and manual café scenario. Then complete the buyer and supplier web surfaces and the generated OpenAPI client so the café story can be exercised through the UI.

## P1 · Deterministic café demo

`make demo` starts dedicated PostgreSQL and Redis instances on loopback, applies the existing migrations, and loads seed 42. The fixtures have 10 cafés, 15 suppliers, and shared coffee, milk, and cup categories. Each café imports 547 daily consumption entries from January 2024 through June 2025. Stable idempotency keys keep repeated fixture loads from duplicating movements or resetting catalog stock. Synthetic accounts use the normal identity service, and the fixtures exercise the catalog, inventory, and CSV APIs.

The café story searches for Arabica, invites two suppliers, sends a counter-offer, and receives a revised quote. Accepting it reserves 10 kg, and receipt reconciles the PO, buyer inventory, and supplier inventory. Each `make demo` invocation places a new demo order. `make demo-seed` prepares fixtures, and `make demo-serve` opens the seeded API for a manual walkthrough. [Café demo walkthrough](docs/ARCHITECTURE.md#running-the-p1-café-demo)

### Verification

The first demo received a 10 kg order for INR 6,184.50. Buyer stock moved from 3 to 13 kg, and supplier on-hand stock moved from 300 to 290 kg. The database contained 5,470 consumption movements with the expected dates and no mismatched inventory balances. A repeat seed preserved the history, order, and stock totals. The local API served Swagger, and Café 01 authenticated and read its seeded inventory. All eight import contracts passed.

### Checkpoint before the web workspace

Continue P1 with the generated OpenAPI client and buyer and supplier web surfaces. Rehearse the café story through those screens before signing off on the P1 gate.


## P1 · Buyer and supplier web workspace

The Next.js app uses the existing same-origin `/api` proxy. Its client loads TypeScript contracts generated from FastAPI's OpenAPI schema. CI regenerates the client and checks it against the tracked output before type checking and building the app.

The buyer workspace covers inventory, CSV import, supplier search, RFQs, comparative scoring, counter-offers, and order receipt. The supplier workspace covers its profile, catalog, price tiers, reservations, invited RFQs, quote revisions, and orders. The notification inbox and owner invite and reset links share the same authenticated workspace. The API supplies workspace capabilities and tenant-scoped request and order lists.

The browser keeps access tokens in memory. Requests that encounter an expired session share one refresh within the page and retry with the refreshed token. The refresh still uses the server's Secure cookie and CSRF token. The same origin serves the UI and proxies cookie-backed authentication.

### Verification

A real Chromium run over the seeded Next.js and FastAPI servers exercised buyer and two supplier logins, search, invitations, quote submission, a counter-offer, a supplier revision, quote comparison, acceptance, and receipt of 10 kg for INR 6,184.50. The browser verified one refresh for three concurrent unauthorized requests, session restoration on reload, the supplier access boundary, and a 390 px layout. OpenAPI output regenerated byte for byte. Node 24 TypeScript and production builds passed, as did 90 API integration tests and all eight import contracts. [Web walkthrough](docs/ARCHITECTURE.md#running-the-p1-web-workspace)

## Resume checkpoint · P2 Copilot

### Implemented through the nightly Gemini workflow

The deterministic stub accepts structured buyer terms or an English request for one inventory item. It returns a validated RFQ proposal or asks the buyer to resend the full request with the missing or corrected terms. It uses the manual procurement service to save an individual draft after explicit approval. The migration head is `0003_copilot_budget`, which adds a usage constraint and the scoped grant for session accounting.

P1 includes the buyer and supplier web workspaces. Its prior Chromium rehearsal covered search, invitations, two supplier quotes, a counter-offer and revision, acceptance, and receipt of 10 kg for INR 6,184.50.

### Exercise the stub

Use an authenticated buyer or owner in a buyer-capable tenant. Send a bearer token and an `Idempotency-Key` on each POST. Use a fresh key for each distinct operation and reuse the original key for a transport retry.

1. `POST /copilot/sessions` returns a session ID.
2. `POST /copilot/sessions/{session_id}/messages` accepts the manual RFQ body or a text body such as `{"text":"Please order 2500 g of House coffee by tomorrow, up to INR 420 per kg."}`. Use an exact active inventory item name (case-insensitive). The stub supports kg, g, L, ml and units, and optional INR budgets per base unit. Today, tomorrow and ISO dates mean end of day in the tenant timezone. An ISO timestamp with an explicit offset supplies an exact deadline. Unsupported wording, ambiguous names and invalid terms return `clarification_required` with a question. Resend the full corrected request in the session with a fresh key. A proposal includes the approval ID, expiry, hash and exact payload.
3. After reviewing the payload, send `{"payload_hash":"<returned hash>"}` to `POST /approvals/{approval_id}/approve` or `/reject`. A successful approval returns the RFQ ID and draft status. The buyer can open it through the existing RFQ detail endpoint. Proposal and rejection create zero RFQs.

The read, compute and mutate tools are registered in `apps/api/ventureos/copilot/tools.py`. Each turn permits ten invocations. Tool records carry the actor, session, message, trace and outcome. The four Copilot tables force RLS. Composite references bind child rows to the same tenant, user and session.

Approval locks the stored proposal, checks the reviewed hash and ten-minute expiry, locks and compares the active item, and rechecks buyer access and RFQ timing. Draft creation, the execution record, audit and saved idempotency response commit together. A same-key retry returns the original receipt. A fresh-key replay receives `APPROVAL_USED`.

### Verification

The English-intake baseline passed all 109 tests. The run included 102 database/API cases using the fixture login roles on disposable PostgreSQL 17 with pgvector and Redis 7, plus seven deterministic extraction and timezone cases. English intake tests verified proposal replay, explicit approval, field conversion, clarification without draft or approval creation, duplicate item names and cross-tenant isolation. Copilot coverage includes success, rejection, changed client or stored payload, expiry, edited and archived items, wrong tenant, another buyer in the same tenant, role revocation during execution, concurrent decisions, replay, the turn cap, and rollback followed by retry. The migration also passed an empty-schema downgrade and re-upgrade. All eight import contracts passed. OpenAPI regeneration was byte-for-byte reproducible and the web workspace passed typecheck and production build on Node 24.

### Buyer workspace and streaming

Open **Copilot** in the buyer workspace, enter a request, and choose **Prepare proposal**. Review the exact payload and SHA-256 hash in the dialog. Approval opens a path to the saved draft in **Requests**. Rejection returns to intake. The manual RFQ form is linked from Copilot.

The workspace sends `Accept: text/event-stream` with its authenticated message POST. The API verifies session access before streaming, then sends a `started` event followed by one terminal `proposal`, `clarification` or `error` event. Proposal and clarification use the JSON response models. The final event follows commit. A retry with the same key retrieves the same successful result across both response formats. Structured and text clients can continue using the HTTP 201 JSON response.

The review UI passed a 390 px Chromium walkthrough for clarification, exact hash review, interrupted approval retry, draft handoff, rejection, stale inputs, tampering, expiry, the manual form and supplier navigation. A live HTTP check through the production Next.js proxy received the first event at 38 ms and the proposal at 1.56 s with a controlled 1.5 s delay. JSON replay returned the same proposal and explicit approval saved one draft. This checks proxy delivery with the stub. Provider token latency remains part of the P2 gate.

Both SSE integration tests passed with the real login roles. The Node tests, TypeScript check, production build, eight import contracts, and reproducible OpenAPI generation passed. Access-token verification now allows 30 seconds of issuer clock skew for the integer issued-at claim. Expiration and not-before checks retain their exact boundaries. All 112 tests passed with the standard harness against disposable PostgreSQL and Redis, including the clock-skew regression.

### Message history and replay evaluation

`GET /copilot/sessions/{id}/messages` returns saved messages for the authenticated buyer's own sessions, including closed sessions. It returns newest messages first and uses `next_before` to page into older messages. The cursor is scoped to the session.

The database CI suite replays 100 synthetic English requests from [the Copilot fixture](apps/api/tests/db/fixtures/copilot_replay.json) through the real HTTP API. It compares the proposals with the expected terms and recorded tool results, verifies the proposal hash, and retries each request through SSE with its original key. Six clarification cases exercise unsupported requests and attempted approval bypass. The gate also checks cross-tenant denial and that the replay creates zero RFQs. All 115 tests passed on disposable PostgreSQL and Redis. The history index passed a downgrade and re-upgrade. OpenAPI regeneration, all eight import contracts, and the web tests, typecheck, and production build passed.

### Session budgets and rate limiting

New sessions have a 20,000-token budget. The stub estimates usage from compact UTF-8 JSON, with one unit per four bytes rounded up separately for input and output. PostgreSQL accounts for usage under a row lock. A reply that exceeds the budget leaves the recorded input and tool audit intact and creates no approval. The buyer can start a new session or open the manual RFQ form. Existing proposals retain their original approval window. Each buyer in a tenant can open ten sessions and submit thirty message attempts per minute across API instances. Committed replies and budget-stop responses replay with the original idempotency key without further charges. The Redis outage test covers history, saved reply replay, approval and manual RFQ creation. All 119 tests passed against disposable PostgreSQL and Redis. The budget migration passed a downgrade and re-upgrade. The generated OpenAPI client, eight import contracts, web tests, typecheck and production build also passed.

### Copilot outage drill

The drill injects a timeout and an upstream error into text intake. Both cases return `COPILOT_INTAKE_UNAVAILABLE` through the JSON and SSE routes. The integration tests check that failed turns leave the session budget, saved messages and approval count unchanged, and that the buyer can read history, replay a saved reply, approve a saved proposal and create a manual RFQ during the outage. The original key can be retried when intake recovers. All 121 tests passed on a fresh PostgreSQL and Redis run. An existing purchase-order expiry test failed at its timing boundary on the first run and passed on rerun. OpenAPI regeneration, all eight import contracts, and the web tests, typecheck and production build passed.

### Gemini intake

VentureOS supports Gemini 3.5 Flash-Lite via the Gemini API or explicitly via OpenRouter. Export `VENTUREOS_COPILOT_PROVIDER=gemini` with `GEMINI_API_KEY`, or `VENTUREOS_COPILOT_PROVIDER=openrouter` with `OPENROUTER_API_KEY`. The default is `stub`. Keys belong in the private, Git-ignored `.env` and must be exported into the API process.

The live adapter extracts phrases and reconciles reported token usage. It allows up to two repairs and uses a circuit breaker after three consecutive upstream failures. VentureOS controls inventory resolution, proposal validation and explicit approval. The live path checks replay and request limits before calling a provider, and runs the call outside PostgreSQL transactions. The Gemini and OpenRouter transports passed mocked transport tests. A direct Gemini smoke check with synthetic RFQ text returned grounded fields in 1.62 seconds and reported 196 tokens. All 128 tests passed against disposable PostgreSQL and Redis.

### Live Gemini evaluation

The [evaluation script](apps/api/scripts/evaluate_copilot.py) sends the synthetic CI corpus through the real Copilot SSE API and writes JSON metrics and per-case outcomes. The stub control passed all 106 cases. The paced Gemini run used five seconds between turn starts after the project reported a 15-requests-per-minute quota. Eleven focused replay, adapter and outage tests passed.

On December 6, 2026, Gemini produced 98 exact proposals from 100 golden prompts, with 98% field accuracy and zero incorrect proposals. All six clarification cases passed, the foreign tenant received HTTP 404, and the run created zero RFQs. The database recorded 21,478 tokens. Completed turns took 0.714 seconds at p50 and 0.908 seconds at p95, meeting the 15-second turn target. The provider buffers its response, so first model token latency was outside the measurement.

The strict report failed on one upstream-unavailable turn. That prompt parsed successfully on diagnostic retry. One other golden prompt received a clarification. Replaying it showed Gemini included `750ml` in the extracted item name `750ml Whole milk` as well as in the amount. Preserve that first-run baseline when comparing future changes.

### Quantity and item extraction repair

Gemini candidates must ground the purchase quantity and item name in separate phrases from the buyer’s message. If the amount overlaps the item name, Copilot retries extraction within the existing two-repair limit, then asks for clarification if the fields remain ambiguous. A separate quantity lets buyers refer to inventory names that contain package sizes, including repeating the size when it is both the purchase amount and part of the name. When the local parser recognizes the full request and the extracted terms agree, it preserves the full item name even if Gemini returns only its suffix. The original miss and two size-prefixed item examples passed against live Gemini. The fresh integration run passed all 133 tests after a previous Redis expiry test missed its timing assertion.

### Nightly Gemini evaluation

The [nightly GitHub Actions workflow](.github/workflows/copilot-live-eval.yml) is configured for 02:23 UTC and supports manual dispatch on the default branch. It uses disposable PostgreSQL and Redis, paces synthetic requests at five seconds between turn starts, reports threshold failures in Actions, and retains the per-case JSON for 30 days. The repository Actions secret `COPILOT_EVAL_GEMINI_API_KEY` enables live calls after the workflow reaches the default branch. The regular pull-request suite continues to use the offline replay gate. Actionlint, a 106-case local rehearsal, and the pass, fail and missing-credential reporting checks passed.

### Next P2 work

Activate the nightly workflow on GitHub and inspect its first hosted run. First model token latency still needs a streaming provider measurement. Keep the manual procurement flow available. FairMatch and pool approvals are P3.

Read ADR-0002, Architecture §6.3, FR-COP-01 through FR-COP-08 and FR-UI-04. Ask before material architecture, functionality or provider changes.

For verification, follow `.github/workflows/database.yml` with 225 PostgreSQL connections for the P1 acceptance race. Run `lint-imports` from `apps/api` and `make web-client` after HTTP contract changes. The demo uses its own seeded database. [Web walkthrough](docs/ARCHITECTURE.md#running-the-p1-web-workspace)

### Prompt for a new chat

> Continue VentureOS from “Resume checkpoint · P2 Copilot” in `learning_notes.md`. The provider-free Copilot supports authenticated SSE intake and hash-bound approval in the buyer workspace. History, the deterministic CI replay gate, session budgets and rate limiting are implemented. Gemini intake and optional OpenRouter transport are implemented. The live Gemini corpus baseline is recorded. The quantity and item extraction repair is implemented. The nightly provider drift workflow is configured in the repository. Verify its first hosted run after activation and continue with first-token latency measurement. Ask before material architecture, functionality or provider changes.
