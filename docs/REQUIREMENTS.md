# VentureOS — REQUIREMENTS.md v1.2.1 (Consolidated)

**Status:** supersedes v1.2 and all prior versions. Freeze rule active: any addition requires an ADR + equal-size removal. IDs are stable and never reused.
**Scheme:** `FR-FND/CTX/SUP/PRC/FM/INT/COP/UI/OPS` · `NFR` · `LD` · `EX` · `ADR`.

**v1.2.1 editorial patch (no scope change):** aligns LD-02, FR-CTX-01/02, FR-FM-05 wording with ARCHITECTURE ADR-0015 (base units kg/L/unit only; item archive instead of hard-delete; movement sign rules; step-aware allocation). See changelog in §12.

## 1. Product & personas

AI-powered procurement & intelligent sourcing platform. Buyer describes a need in natural language → copilot structures it → supplier search/ranking → optional pooling → deterministic scoring → explicit approval → PO → receipt → stock → forecasting.

Roles: `owner`, `buyer`, `supplier`, `platform_admin`. Tenant capability flags `can_buy`/`can_supply`; multi-tenant membership with active-tenant switcher.

## 2. ADR register (decisions logged; full text in ARCHITECTURE.md)

| ADR | Decision | Equal-size removal |
|---|---|---|
| ADR-0009 | Minimal GST + numeric precision (LD-19) | **3 Grafana dashboards → 1** unified dashboard |
| ADR-0010 | Module law: FairMatch creates pool RFQs **only** by calling `procurement.create_pool_rfq()`; no FM writes to PRC tables | — (clarification) |
| ADR-0011 | Pool lifecycle corrections: lock condition, 48 h pool RFQ deadline, hold-fail → next-best → fallback, flagged-PO 7 d SLA auto-release | — (clarification) |
| ADR-0012 | platform_admin password reset requires audit entry + out-of-band identity verification runbook | — (safeguard) |
| ADR-0013 | Haversine SQL function over PostGIS (ARCHITECTURE v1.0.1) | PostGIS extension + GiST geo indexes |
| ADR-0014 | Per-consumer outbox jobs; no locks across provider calls (ARCHITECTURE v1.0.1) | — (clarification) |
| ADR-0015 | Base units kg/L/unit; allocation_step; item archive (ARCHITECTURE v1.0.1) | g/ml as base units + hard-delete endpoint |

## 3. Locked defaults

| ID | Decision |
|---|---|
| LD-01 | INR only; currency code stored; no FX |
| LD-02 | Canonical base unit per item: **kg, L, unit only**. g/ml/bag are input units converted at write time (bag via pack_size); incompatible units rejected (ADR-0015) |
| LD-03 | English; tenant timezone default `Asia/Kolkata` |
| LD-04 | **Postgres outbox + polling worker** (`SKIP LOCKED`); LISTEN/NOTIFY wake-up only; Redis = cache/rate-limit/session, not a queue; **Kafka out of MVP** |
| LD-05 | **Quotes never hold stock.** Individual accept = atomic hold + PO; insufficient stock → expected **409** UI path |
| LD-06 | Pool: system-issued platform-scoped RFQ via procurement service; quote qty ≤ pooled total; tier on **quoted** qty; all-or-nothing commit; **N POs** |
| LD-07 | Pool POs: buyer cancellation disabled; supplier cancel allowed + penalty; `fulfilled` = all N POs terminal |
| LD-08 | Pool acceptance window = `min(48h, quote validity remaining)`; hold **single selected quote only**; hold fail → try next-best eligible → if none, expire + solo fallback |
| LD-09 | One active quote per (rfq, supplier); revision supersedes; **RFQ accepts exactly one quote, no split orders**; acceptance closes RFQ |
| LD-10 | Individual RFQ deadline 7 d; **pool RFQ deadline 48 h**; auto-close; no eligible/holdable quote → pool expires + solo fallback |
| LD-11 | PO non-delivery: reminder delivery+5 d; expiry +7 d; penalty only if unflagged; **flagged PO: 7 d admin SLA → auto-release hold, `closed_unresolved`, no penalty** |
| LD-12 | Same-origin deploy; refresh cookie `SameSite=Strict; Secure; httpOnly`; CSRF double-submit on refresh + cookie-auth mutations; access JWT in memory; Idempotency-Key exempt on auth |
| LD-13 | Self-signup → tenant; owner invite links 7 d; owner reset links 24 h; platform_admin recovers owners **with audit + out-of-band verification**; no email infra |
| LD-14 | In-app notifications only; images URL-only; no map tiles/uploads |
| LD-15 | `pg_trgm` keyword search fallback; `mode` flag |
| LD-16 | Critical specs = canonical per-category enums; free text only non-critical |
| LD-17 | Supplier verification = admin approve/reject with reason; unverified badge + penalty |
| LD-18 | Single VPS Compose; nightly backup RPO 24 h; no HA claims |
| LD-19 | **Unit price `NUMERIC(14,4)`**, qty `NUMERIC(14,3)`; line/PO totals 2 dp `ROUND_HALF_UP`; prices ex-GST; GST rate enum 0/5/12/18/28; GSTIN optional; **scoring compares ex-GST per-base-unit prices**; no filing/e-invoice |
| LD-20 | **Pool lock = ≥2 buyers AND Σ desired ≥ min compatible supplier MOQ.** 72 h is a deadline, not an alternative trigger; below MOQ at deadline → expire + solo fallback |
| LD-21 | Suppliers see pool RFQs as **aggregate qty + specs + region + deadline only**; never buyer identities/commitments |
| LD-22 | Observability: **1 Grafana dashboard** (API + worker/outbox + LLM cost panels) |

## 4. Functional requirements

### Foundation (FND)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-FND-01 | Self-signup creates tenant + owner; capability flags | Signup yields tenant + owner |
| FR-FND-02 | argon2id; 10-min access JWT in memory; 30-day rotating refresh cookie; family reuse detection | Replayed rotated token revokes family |
| FR-FND-03 | CSRF double-submit on refresh + cookie-auth mutations; Idempotency-Key exempt auth | CSRF-less refresh → 403 |
| FR-FND-04 | Roles, tenant switcher, membership re-verified per request | Role change effective next request; refresh retains the switched tenant and rejects a removed membership |
| FR-FND-05 | Owner invite links: single-use, role-bound, 7 d, revocable; new users register and existing users sign in to join | Existing user joins a second tenant with the same account; replay, expired, and revoked links rejected |
| FR-FND-06 | Owner reset links 24 h single-use; platform_admin resets any user incl. owners; logged-in password change; **admin reset: audit entry + out-of-band identity verification runbook** | Locked-out owner recoverable; audit row exists; runbook referenced |
| FR-FND-07 | RLS: tenant-private, marketplace-readable, pool-scoped; non-owner app role; FORCE | Cross-tenant negative suite 100%; CI asserts policies |
| FR-FND-08 | Idempotency-Key on domain mutations; stored response; in-flight 409 | Duplicate POST → one resource + replay |
| FR-FND-09 | Transactional outbox same-tx; polling worker SKIP LOCKED; LISTEN/NOTIFY; idempotent consumers | Kill/replay drill checks the business effect and job status; each database effect is committed once |
| FR-FND-10 | Audit log: every mutation + tool call + admin reset | Audit row per state change |
| FR-FND-11 | Redis rate limiting auth + copilot | Brute force / runaway loops throttled |
| FR-FND-12 | Supplier verification request → admin approve/reject with reason | Unverified badge + penalty until approved |

### Business Context (CTX)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-CTX-01 | Item CRUD: category, specs, canonical base unit (**kg/L/unit**; g/ml/bag converted at write, bag via pack_size); critical specs validated vs category enum schema; **archive only, no hard-delete** (ADR-0015) | Invalid unit/enum rejected; archived item hidden, ledger intact |
| FR-CTX-02 | Append-only ledger (receipt/consumption/adjustment); level cache same-tx; **sign rule: receipt > 0, consumption < 0, adjustment ≠ 0** | sum(movements)==level invariant; no update/delete; wrong-sign write rejected |
| FR-CTX-03 | CSV consumption import commits valid rows and reports rejected rows. Historical consumption time is stored separately from entry creation time. | 18-month file imports with dates intact; bad rows reported without changing stock |
| FR-CTX-04 | Reorder threshold + low-stock view | Correct after movements |
| FR-CTX-05 | Buyer stock may negative (flagged); supplier never | Both tested |
| FR-CTX-06 | Item specs use category-declared keys. Critical keys require an enum value. Declared non-critical keys accept free text. | "Grade AA"/"grade-aa" normalize identically. Undeclared keys are rejected. |

### Supplier Network (SUP)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-SUP-01 | Profile: address, lat/lng, verification flag updated with the review transaction | Badge updates on review; unverified penalty |
| FR-SUP-02 | Catalogue: MOQ, lead time, on_hand, non-overlapping tiers, GST rate. Removing a product archives it. | Tier validation; deterministic pick; archived products hidden from search and existing holds retained |
| FR-SUP-03 | Embeddings via outbox worker; retry backoff; trigram-searchable before embedding ready | Semantic match across naming variants |
| FR-SUP-04 | Hybrid search: filters + vector rank (exact KNN); pg_trgm fallback + mode flag | Provider killed → correct filtered set |
| FR-SUP-05 | `available = on_hand − holds`; quotes no hold; atomic conditional hold; PO holds no TTL; pool holds per LD-08 | Concurrent zero over-hold |

### Procurement (PRC)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-PRC-01 | RFQ create (manual + copilot draft); targeted invitations; `draft→open→accepted/closed_expired/cancelled`; **single-quote acceptance, no split orders**; individual deadline 7 d, pool 48 h; auto-close | Second accept → 409; acceptance closes RFQ + supersedes others |
| FR-PRC-02 | One active quote per (rfq, supplier); revision supersedes; validity default 7 d; acceptance references quote ID; superseded/expired mid-flight → 409 | Expired/superseded unacceptactable |
| FR-PRC-03 | Scoring: hard filters → weighted normalized (price .40/lead .25/reliability .20/MOQ-fit .15, configurable) + per-factor explanation; **ex-GST per-base-unit price**; reliability prior p=0.70 k=5 | Pure fn tests; contributions sum |
| FR-PRC-04 | Counter-offer recommendations deterministic; human sends; never binding | No auto-binding path |
| FR-PRC-05 | Individual accept = one tx: quote active+valid → atomic hold → PO → outbox; idempotent; **insufficient stock → 409** | 100 concurrent last-stock accepts → exactly 1 PO; 409 path in UI |
| FR-PRC-06 | PO `created→received/cancelled_buyer/cancelled_supplier/expired_non_delivery/flagged→(received/cancelled_supplier/closed_unresolved)`; single full receipt → buyer ledger + supplier stats; buyer cancel before receipt (individual only); supplier cancel + penalty | Receipt credits the buyer item selected on the request or commitment; stats update downstream |
| FR-PRC-07 | Non-delivery: reminder +5 d; expiry +7 d; penalty only if no receipt **and** no flag; **flagged: 7 d admin SLA → auto-release hold, closed_unresolved, no penalty** | Flagged inaction never penalizes supplier; hold never indefinite |
| FR-PRC-08 | Money/GST per LD-19: unit_price 14,4; qty 14,3; line_net = round(qty×price,2); tax = round(net×rate,2); totals 2 dp | Hand-reproducible totals |
| FR-PRC-09 | PO record only; no money movement | No payment endpoints |

### FairMatch (FM)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-FM-01 | Compatibility = same unit + category + critical-spec enum equality + cosine ≥ threshold | Green vs roasted never pooled |
| FR-FM-02 | Geo pool: 25 km default, min 2 buyers, 72 h deadline; commitment = desired_qty + min_qty (default desired) + needed_by; pool delivery deadline = earliest needed_by | Outside-radius excluded |
| FR-FM-03 | `open→locked→quoted→allocated_pending→committed→fulfilled/expired`; **lock = ≥2 buyers AND Σ desired ≥ min compatible MOQ**; at 72 h: lock if condition met, else expire + solo fallback; withdrawable only open | Below-MOQ pool at 72 h expires, never locks |
| FR-FM-04 | On lock, **procurement service** creates platform-scoped pool RFQ (tenant_id NULL), 48 h deadline, invites suppliers; group quote qty ≤ pooled total, ≥ supplier MOQ; tier on quoted qty; **no eligible quote at deadline → expire + solo fallback** | Pool RFQ created via service call; import-linter forbids FM→PRC writes |
| FR-FM-05 | Allocation: pro-rata by desired, **step-aware largest-remainder** (`allocation_step` per category/product, ADR-0015), cap desired, must meet every min_qty else ineligible; rounding ties favor earliest commitment, then ascending commitment ID; audit rule version | 20/25 → A8 B12; step 0.001: 7 kg/3 buyers (each desires 3 kg, min 2 kg) → 2.334/2.333/2.333; step 0.5: → 2.5/2.5/2.0; every share a multiple of step; Σ == quoted qty exactly |
| FR-FM-06 | Proposal holds selected quote qty only; window = min(48 h, validity remaining); **hold fail → try next-best eligible quote; if none holdable → expire + solo fallback** | Stock-drained quote skipped; fallback tested |
| FR-FM-07 | All-or-nothing: all buyers approve share within window → atomic N POs + hold conversion; decline/timeout → release hold, expire, solo fallback | One decliner releases; no partial POs |
| FR-FM-08 | Pool POs: buyer cancel disabled (403); supplier cancel + penalty; fulfilled = all N POs terminal | Buyer cancel 403; fulfilled only when all terminal |
| FR-FM-09 | Each buyer receives own PO → own ledger; supplier on_hand decrements per receipt | N private receipts |
| FR-FM-10 | Supplier pool view: aggregate qty + specs + region + deadline only; **no buyer identities/commitments** | Supplier API response contains zero buyer IDs |

### Intelligence (INT)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-INT-01 | Weekly forecast 4-wk horizon XGBoost; <8 wk history → MA fallback + low_confidence | Flag surfaced |
| FR-INT-02 | Rolling-origin backtest WAPE/MASE vs seasonal-naive + MA; ship only if beats both else fallback; report committed | Report in repo |
| FR-INT-03 | Reorder rec: lead-time demand + safety stock + MOQ + on-order + budget; evidence payload | Hand-reproducible |
| FR-INT-04 | Lead-time stats from receipts; reliability prior feeds quote scoring | Used downstream |
| FR-INT-05 | Forecasts store model version + baseline metrics; no leakage | Shuffle-future test unchanged |

### Copilot (COP)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-COP-01 | NL → structured request, schema-validated, ≤2 repairs then clarify | ≥90% field extraction golden |
| FR-COP-02 | Tool registry wraps permission-checked services; read/compute/mutate; ≤10 calls/turn; no private DB | Cross-tenant refusal tests |
| FR-COP-03 | Two-phase mutations: propose→approve→execute; single-use hash-bound 10-min approval; state revalidated | Replay/stale rejected |
| FR-COP-04 | Numbers only from tool payloads; LLM narrates | Grounding eval passes |
| FR-COP-05 | Audit every call; token budget 20k/session default; exceeded → graceful stop | Budget honored |
| FR-COP-06 | Eval ≥100 golden + grounding + injection + refusal; record/replay scrubbed fixtures; CI replay gate; nightly live non-blocking drift alert | CI green; nightly configured |
| FR-COP-07 | Manual fallback every capability; LLM circuit breaker | Provider killed → forms work |
| FR-COP-08 | SSE chat | First-token within NFR-02 |
| FR-COP-09 | Pool approvals use same approval mechanism; no all-or-nothing bypass | No bypass path (**P3**) |

### Web (UI)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-UI-01 | Buyer surfaces: dashboard, items/CSV, search, RFQ + comparison, copilot | Cafe story completable |
| FR-UI-02 | Supplier portal: catalogue, RFQs, quotes, orders, holds | Supplier story completable |
| FR-UI-03 | Role routes mirror backend; single-flight refresh | No client-only auth |
| FR-UI-04 | Approval modals show exact payload; hash matches execution | Hash verified |
| FR-UI-05 | OpenAPI-generated client; CI regen | No hand-typed types |
| FR-UI-06 | In-app notifications: delivery+5 d reminders, verification status, invite/reset link copy (**P1**) | Delivered in-app |
| FR-UI-07 | Pool notifications: approval prompts, hold/fallback alerts, flagged-PO admin alerts (**P3**) | Delivered in-app |

### Operations (OPS)

| ID | Requirement | Acceptance criteria |
|---|---|---|
| FR-OPS-01 | JSON logs + trace_id; Prometheus metrics; **1 Grafana dashboard** (API/worker/outbox/LLM cost) | Dashboard exists |
| FR-OPS-02 | Nightly pg_dump; restore drill fresh container; verify counts + ledger invariant + RLS | Passes before exit |
| FR-OPS-03 | Deterministic seed (seed=42): 10 cafes, 15 suppliers, 18 mo consumption; `make demo` manual cafe story (**P1**) | Reproducible |
| FR-OPS-04 | Import-linter module law in CI | No cross-module table writes |
| FR-OPS-05 | `make demo` extension: partial-coverage pool + largest-remainder fixture + hold-fail fallback (**P3**) | Reproducible |

## 5. Lifecycles & stock accounting

```
available = on_hand − active_holds
active_holds = Σ(PO holds) + Σ(pool acceptance holds)
```

| Event | on_hand | holds | available |
|---|---|---|---|
| Quote submitted | — | — | — |
| Individual accept | — | +qty | −qty |
| Pool allocation proposed (selected quote) | — | +quoted qty | −quoted qty |
| Full receipt | −qty | −qty | — |
| Cancel / unflagged non-delivery expiry | — | −qty | +qty |
| Pool decline / window timeout / no holdable quote | — | −quoted qty | +quoted qty |
| **Flagged SLA expiry → closed_unresolved** | — | −qty | +qty |

**Pool timeline (worst case 7 days):** open ≤72 h → locked → pool RFQ 48 h → allocated_pending hold ≤48 h → committed → fulfilled when all N POs terminal. Any failure path (below MOQ at 72 h, no eligible quote at 48 h, no holdable quote, decline/timeout) → expired + solo fallback for every buyer.

## 6. Worked examples

**Partial coverage:** A desired 10/min 6, B desired 15/min 9, Σ25. Supplier quotes 20 at 20 kg tier → A8 B12, both ≥ min → hold 20, both approve → PO-A8 + PO-B12 → two private receipts.

**Largest remainder (step 0.001):** 3 buyers each desire 3 kg and require at least 2 kg; quote 7 kg → raw 2.333… each; floor 3 dp = 2.333 ×3 = 6.999; remainder 0.001 → earliest commitment, then ascending commitment ID → **2.334 / 2.333 / 2.333**, sum 7.000 exactly.

**Largest remainder (step 0.5):** same buyers, quote 7 kg → floor to step = 2.0 ×3 = 6.0; remainder 1.0 = 2 steps → **2.5 / 2.5 / 2.0**, sum 7.000 exactly. Every allocation is a multiple of `allocation_step`.

## 7. Non-functional requirements

| ID | Target | Verification |
|---|---|---|
| NFR-01 | p95 ≤300 ms reads, ≤600 ms writes, ≤500 ms search @50 VUs, 4 vCPU/8 GB | Locust published |
| NFR-02 | Copilot p95 first token ≤2 s, turn ≤15 s | Measured |
| NFR-03 | Zero oversell/over-hold @100 concurrent | Concurrency suite |
| NFR-04 | Cross-tenant negative suite 100% | CI gate |
| NFR-05 | Zero event loss; at-least-once idempotent; worker outage → backlog grows, API correct | Kill/replay drill |
| NFR-06 | LLM/embedding/worker outage degrades never breaks; trigram search; manual forms | Failure drills |
| NFR-07 | argon2id, rate limits, CORS allowlist, no secrets in logs, CSRF, injection fixtures | Tests + checklist |
| NFR-08 | ≥85% branch scoring/allocation/reorder; ≥70% backend | CI coverage |
| NFR-09 | 100 tenants, 50 suppliers, 5k products, 200k movements | Seed + load |
| NFR-10 | Single VPS Compose; RPO 24 h; restore drill passed | Drill |
| NFR-11 | ≤20k tokens/session default | Budget enforcement |
| NFR-12 | Module law: cross-module via services/events only | Import-linter |

## 8. Out of scope (frozen)

Payments/escrow, logistics, StockLoop/Launch/Growth, full ERP, autonomous purchasing/binding acceptance/multi-round auto-negotiation, custom LLM training, microservices, Kafka (MVP), email flows, file uploads, map tiles, multi-currency, partial receipts/returns, KYC, H3, LTR v1, price trends, partial-pool commits, buyer cancellation of pool POs, split-order RFQ acceptance, tax filing/e-invoicing, **PostGIS (ADR-0013)**, **g/ml as base units + item hard-delete (ADR-0015)**.

## 9. MVP exit criteria

| ID | Criterion |
|---|---|
| EX-1 | Cafe story end-to-end through copilot |
| EX-2 | Partial-coverage pool + largest-remainder fixture + hold-fail fallback + flagged-SLA auto-release tested; 2 POs → 2 receipts; zero oversell |
| EX-3 | Forecasts beat both baselines or honest fallback + report |
| EX-4 | Tenant-isolation negative suite green |
| EX-5 | Benchmarks published + restore drill passed + eval replay gate green + nightly live configured |

## 10. Phase-to-FR map

| Phase | FRs | Gate | Risk note |
|---|---|---|---|
| P0 | FND-01…12, OPS-01, OPS-04 | Auth/RLS and `docs/GRANTS.md` matrix green; signup and invite-consume transactions pass as non-owner `app_auth`; `app_tenant` denied direct users/auth_refresh_tokens/auth_links/outbox-table privileges and privileged-role membership; tenantless admin idempotency remains user-bound; outbox atomicity drill | — |
| **P1 (highest risk)** | CTX-01…06, SUP-01…05, PRC-01…09, OPS-03, UI-01/02/03/05/06 | Manual cafe story end-to-end; oversell test green; 0002 checks cover stock-movement RESTRICT, inventory-level cache cascade, and nullable positive pack_size on items/catalog_products | Contains most of the product. **Cut-first order if overrun:** (1) FR-PRC-04 counter-offer recs → manual quote revision only; (2) FR-CTX-03 CSV import → seed + manual entry; (3) reduce seed scale via ADR. Core never cut: auth/RLS, ledger, catalogue/search, RFQ→quote→accept→PO→receipt, oversell test |
| P2 | COP-01…08, UI-04 | Eval replay gate green; provider-kill drill | — |
| P3 | FM-01…10, COP-09, OPS-05, UI-07, worker consumers | Partial pool + hold-fail fallback + all-or-nothing tested | — |
| P4 | INT-01…05, OPS-02, NFR benchmarks | EX-1…EX-5 all met | — |

## 11. Assumptions & risks

Synthetic data is first-class; provider availability external (circuit breakers mandatory); solo-dev time binding; ML may be modest on intermittent demand — report honestly. Owner lockout recoverable via audited admin reset with out-of-band verification. No email self-service reset in MVP (documented limitation).

## 12. Changelog

**Cross-document review:** Aligned the P0/P1 gates, invite and refresh behavior, receipt item mapping, and outbox replay checks. Corrected the FairMatch fixtures and approved earliest commitment, then ascending commitment ID, as the rounding tie-break.

**P0 documentation hardening patch:**
1. Replaced the session-variable actor bypass with role-scoped RLS; added explicit least-privilege grants and `app_tenant` denial requirements.
2. Specified signup and invite-consume transaction role, settings, statement order, and non-owner test cases.
3. Bound idempotency keys to users and allowed tenantless admin calls; changed the stock-movement item FK to RESTRICT while retaining inventory-level cache cascade.
4. Added nullable positive `pack_size` to items and catalog products (0002), required for bag conversion.
5. Expanded the P0 gate to cover each of these database, grant, and transaction checks.

**v1.2.1 (editorial, no scope change):**
1. LD-02 / FR-CTX-01 aligned with ADR-0015: base units kg/L/unit only; g/ml/bag are input units converted at write (bag via pack_size); items archive-only, no hard-delete endpoint.
2. FR-CTX-02: movement sign rule made explicit (receipt > 0, consumption < 0, adjustment ≠ 0).
3. FR-FM-05: "largest-remainder at 3 dp" replaced with step-aware largest-remainder per `allocation_step` (ADR-0015); step-0.5 fixture added to §6.
4. ADR register extended with ADR-0013/0014/0015 from ARCHITECTURE v1.0.1; out-of-scope list updated with their removals.

**v1.2 (vs v1.1):**
1. Pool lock contradiction removed: lock = ≥2 buyers AND Σ desired ≥ min compatible MOQ; 72 h is a deadline, not an alternative trigger; below-MOQ at deadline expires + solo fallback.
2. Pool RFQ deadline 48 h (worst-case timeline 7 days); no-eligible-quote and no-holdable-quote paths expire + solo fallback.
3. Hold-fail at allocation: try next-best eligible quote; individual accept insufficient stock = expected 409 UI path.
4. Flagged PO: 7 d admin SLA → auto-release hold, `closed_unresolved`, no supplier penalty; buyer inaction never penalizes supplier.
5. Phase inversions fixed: COP-09 → P3; OPS-03 split (P1 manual demo / P3 pool demo); UI-06 split (P1 reminders / P3 pool notifications); P1 named highest-risk with cut-first order.
6. GST logged as ADR-0009 with equal removal (3 dashboards → 1); unit_price `NUMERIC(14,4)`, totals 2 dp; scoring compares ex-GST per-base-unit prices.
7. Largest-remainder fixture added; module law ADR-0010 (FM → procurement service); admin reset audit + out-of-band verification ADR-0012; supplier pool privacy FR-FM-10; single-quote RFQ acceptance, no split orders.
