"use client";

import { useEffect, useRef, useState } from "react";
import { api, ApiError, checked, mutation, type Model } from "../lib/api";
import { proposalHash } from "../lib/proposal-hash";
import { Pager } from "./buyer";
import { Action, Form, Loading, PayloadHash, Status, amount, date, dateTime, future, localDateInput, money, shortId, text, useLoad } from "./ui";

type Review = Model<"PoolReview">;
type PoolRfq = Model<"SupplierPoolRfq">;
type Product = Model<"ProductResponse">;
type Quote = Model<"QuoteResponse">;

export function BuyerPools({ initialPool, openDraft, openOrders }: {
  initialPool: string; openDraft: (id: string) => void; openOrders: () => void;
}) {
  const [offset, setOffset] = useState(0);
  const commitments = useLoad(async () => checked(await api.GET("/pools/commitments", { params: { query: { offset } } })), [offset]);
  const inventory = useLoad(async () => checked(await api.GET("/items")), []);
  const [poolId, setPoolId] = useState(initialPool);
  const [notice, setNotice] = useState("");
  const pool = useLoad(async () => poolId ? checked(await api.GET("/pools/{pool_id}", { params: { path: { pool_id: poolId } } })) : null, [poolId]);
  const [itemId, setItemId] = useState("");
  const unit = inventory.value?.find(item => item.id === itemId)?.base_unit;
  function refresh() {
    commitments.reload();
    pool.reload();
  }

  return <div className="stack">
    <section className="panel">
      <h2>Request a pooled purchase</h2>
      {!inventory.value ? <Loading error={inventory.error} /> : !inventory.value.length ? <p>Add an inventory item before joining a pool.</p> :
        <Form label="Submit commitment" onDone={() => { setNotice("Commitment saved. Refresh to check for a matching pool."); setOffset(0); refresh(); }}
          submit={async values => checked(await api.POST("/pools/commitments", {
            params: mutation(),
            body: { buyer_item_id: text(values, "item"), desired_qty: text(values, "quantity"),
              min_qty: text(values, "minimum") || null, needed_by: dateTime(text(values, "needed")),
              latitude: Number(text(values, "latitude")), longitude: Number(text(values, "longitude")) },
          }))}>
          <label>Inventory item<select name="item" value={itemId} onChange={event => setItemId(event.target.value)} required>
            <option value="" disabled>Select an item</option>
            {inventory.value.map(item => <option value={item.id} key={item.id}>{item.name} ({item.base_unit})</option>)}
          </select></label>
          <div className="fields">
            <label>Desired quantity{unit ? ` (${unit})` : ""}<input name="quantity" type="number" min="0.001" step="0.001" required /></label>
            <label>Minimum quantity<input name="minimum" type="number" min="0.001" step="0.001" placeholder="Same as desired" /></label>
            <label>Needed by<input name="needed" type="datetime-local" defaultValue={future(7)} required /></label>
            <label>Delivery latitude<input name="latitude" type="number" min="-90" max="90" step="any" required /></label>
            <label>Delivery longitude<input name="longitude" type="number" min="-180" max="180" step="any" required /></label>
          </div>
        </Form>}
    </section>
    {notice && <p className="callout" role="status">{notice}</p>}
    <section className="panel">
      <div className="section-line"><h2>Your commitments</h2><button onClick={refresh}>Refresh pools</button></div>
      {!commitments.value ? <Loading error={commitments.error} /> : !commitments.value.length ? <p className="muted">No commitments on this page.</p> :
        commitments.value.map(row => <div className="list-row" key={row.id}>
          <div><strong>{row.item_name}</strong><small>{amount(row.desired_qty)} {row.base_unit} · Needed {date(row.needed_by)}</small><Status value={row.status} /></div>
          <div className="inline">
            {row.pool_id && row.status !== "withdrawn" && <button onClick={() => setPoolId(row.pool_id ?? "")}>View pool</button>}
            {(row.status === "pending" || (pool.value?.id === row.pool_id && pool.value?.status === "open")) &&
              <Action secondary action={async () => {
                await checked(await api.DELETE("/pools/commitments/{commitment_id}", {
                  params: { ...mutation(), path: { commitment_id: row.id } },
                }));
                if (poolId === row.pool_id) setPoolId("");
                refresh();
              }}>Withdraw</Action>}
            {row.fallback_rfq_id && <button onClick={() => openDraft(row.fallback_rfq_id!)}>Open solo draft</button>}
          </div>
        </div>)}
      <Pager length={commitments.value?.length} offset={offset} set={setOffset} />
    </section>
    {poolId && (!pool.value ? <Loading error={pool.error} /> : <PoolDetail key={poolId} pool={pool.value}
      refresh={refresh} openOrders={openOrders} decided={status => {
        setNotice(status === "approved" ? "Your share is approved. Orders are created after every buyer approves." :
          "Your share is declined. Refresh to open your solo draft.");
        refresh();
      }} />)}
  </div>;
}

function PoolDetail({ pool, refresh, decided, openOrders }: {
  pool: Model<"Pool">; refresh: () => void; decided: (status: string) => void; openOrders: () => void;
}) {
  const [proposal, setProposal] = useState<Review>();
  const share = pool.allocation;
  return <section className="panel">
    <div className="section-line"><h2>Pool {shortId(pool.id)}</h2><Status value={pool.status} /></div>
    <p>{amount(pool.target_qty)} {pool.base_unit} pooled · Needed {date(pool.needed_by)}</p>
    {share && <p>Your share is {amount(share.allocated_qty)} {pool.base_unit} at {money(share.unit_price)} per {pool.base_unit}, ex-GST.</p>}
    {pool.status === "allocated_pending" && share?.status === "approved" && <p className="muted">Your approval is recorded.</p>}
    {pool.status === "allocated_pending" && share?.status === "proposed" && <Action action={async () => {
      const review = await checked(await api.POST("/pools/{pool_id}/allocations/review", {
        params: { ...mutation(), path: { pool_id: pool.id } },
      }));
      if (await proposalHash(review.payload) !== review.payload_hash) throw new Error("The allocation failed its integrity check. Request a new review.");
      setProposal(review);
    }}>Review your share</Action>}
    {["committed", "fulfilled"].includes(pool.status) && <button onClick={openOrders}>View purchase orders</button>}
    {proposal && <PoolReview proposal={proposal} onClose={() => setProposal(undefined)} onStale={() => {
      setProposal(undefined); refresh();
    }} onDecision={decided} />}
  </section>;
}

function PoolReview({ proposal, onClose, onDecision, onStale }: {
  proposal: Review; onClose: () => void; onDecision: (status: string) => void; onStale: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const deadline = Math.min(Date.parse(proposal.expires_at), Date.parse(proposal.payload.acceptance_deadline));
  const [expired, setExpired] = useState(() => Date.now() >= deadline);
  const pending = useRef<{ action: "approve" | "decline"; key: ReturnType<typeof mutation> } | null>(null);
  const payload = proposal.payload;
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, deadline - Date.now()));
    return () => { window.clearTimeout(timer); node.close(); };
  }, [deadline]);

  async function decide(action: "approve" | "decline") {
    if (busy || (pending.current && pending.current.action !== action)) return;
    pending.current ??= { action, key: mutation() };
    setBusy(true);
    setProblem("");
    const options = { params: { ...pending.current.key, path: { pool_id: payload.pool_id } },
      body: { approval_id: proposal.approval_id, payload_hash: proposal.payload_hash } };
    try {
      const receipt = await checked(await (action === "approve"
        ? api.POST("/pools/{pool_id}/allocations/approve", options)
        : api.POST("/pools/{pool_id}/allocations/decline", options)));
      onDecision(receipt.status);
    } catch (error) {
      if (error instanceof ApiError && ["APPROVAL_USED", "POOL_APPROVAL_STALE", "APPROVAL_MISMATCH",
        "APPROVAL_EXPIRED", "APPROVAL_UNAVAILABLE", "TENANT_FORBIDDEN"].includes(error.code ?? "")) {
        setProblem(error.message);
        pending.current = null;
        setExpired(true);
      } else {
        setProblem("The decision could not be confirmed. Retry the same decision.");
      }
    } finally {
      setBusy(false);
    }
  }

  return <dialog ref={dialog} className="proposal-dialog panel" aria-labelledby="pool-review-title"
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <div className="section-line"><h2 id="pool-review-title">Review pooled purchase</h2><button onClick={onClose} disabled={busy}>Close</button></div>
    <h3>{payload.item_name}</h3>
    <dl className="proposal-terms">
      <dt>Your quantity</dt><dd>{payload.quantity} {payload.base_unit}</dd>
      <dt>Unit price, ex-GST</dt><dd>{payload.currency} {payload.unit_price}</dd>
      <dt>GST ({payload.gst_rate}%)</dt><dd>{payload.currency} {payload.line_tax}</dd>
      <dt>Your total</dt><dd>{payload.currency} {payload.line_total}</dd>
      <dt>Delivery by</dt><dd><time dateTime={payload.delivery_by}>{payload.delivery_by}</time></dd>
    </dl>
    <details><summary>Exact payload and SHA-256 hash</summary>
      <pre>{JSON.stringify(payload, null, 2)}</pre><code>{proposal.payload_hash}</code>
    </details>
    <p className="muted">Every buyer must approve before orders are created. This review expires at {new Date(deadline).toLocaleString()}.</p>
    {problem && <p className="problem" role="alert">{problem}</p>}
    <div className="inline approval-actions">
      <PayloadHash value={proposal.payload_hash} />
      {expired && !pending.current ? <button onClick={onStale}>Return to pool</button> : <>
        <button className="primary" disabled={busy || pending.current?.action === "decline"} onClick={() => decide("approve")}>
          {pending.current?.action === "approve" ? "Retry approval" : "Approve my share"}
        </button>
        <button disabled={busy || pending.current?.action === "approve"} onClick={() => decide("decline")}>
          {pending.current?.action === "decline" ? "Retry decline" : "Decline my share"}
        </button>
      </>}
    </div>
  </dialog>;
}

export function SupplierPools() {
  const requests = useLoad(async () => checked(await api.GET("/supplier/pool-rfqs")), []);
  const products = useLoad(async () => checked(await api.GET("/supplier/products")), []);
  return <section className="panel">
    <div className="section-line"><h2>Pooled invitations</h2><button onClick={requests.reload}>Refresh requests</button></div>
    {!requests.value || !products.value ? <Loading error={requests.error || products.error} /> :
      requests.value.length === 0 ? <p className="muted">No pool invitations yet.</p> :
        requests.value.map(rfq => <details key={rfq.id} className="row-detail">
          <summary><span><strong>{amount(rfq.quantity)} {rfq.base_unit} · {rfq.category_code}</strong>
            <small>RFQ {shortId(rfq.id)} · Respond by {new Date(rfq.response_deadline).toLocaleString()}</small>
          </span><Status value={rfq.status} /></summary>
          <div className="details-content stack">
            <p>Region {rfq.region_lat}, {rfq.region_lng} · {rfq.region_radius_km} km · Needed {date(rfq.needed_by)}</p>
            <p>{Object.entries(rfq.specs).map(([key, value]) => `${key} ${value}`).join(" · ")}</p>
            <SupplierPoolQuote rfq={rfq} products={products.value!} />
          </div>
        </details>)}
  </section>;
}

function SupplierPoolQuote({ rfq, products }: { rfq: PoolRfq; products: Product[] }) {
  const quotes = useLoad(async () => checked(await api.GET("/pool-rfqs/{rfq_id}/quotes", { params: { path: { rfq_id: rfq.id } } })), [rfq.id]);
  if (!quotes.value) return <Loading error={quotes.error} />;
  const active = quotes.value.find(quote => quote.status === "active");
  const matches = products.filter(row => row.category_code === rfq.category_code && row.base_unit === rfq.base_unit &&
    Object.entries(rfq.specs).every(([key, value]) => row.specs?.[key] === value));
  return <>
    {quotes.value.map(quote => <div className="list-row" key={quote.id}>
      <span>Quote v{quote.version} · {amount(quote.quantity)} {rfq.base_unit} · INR {quote.unit_price} per {rfq.base_unit}, ex-GST</span>
      <Status value={quote.status} />
    </div>)}
    {rfq.status === "open" && Date.parse(rfq.response_deadline) > Date.now() && (matches.length ?
      <PoolQuoteForm key={active?.id ?? rfq.id} rfq={rfq} products={matches} quote={active} done={quotes.reload} /> :
      <p className="muted">Add a matching product before quoting.</p>)}
  </>;
}

function PoolQuoteForm({ rfq, products, quote, done }: {
  rfq: PoolRfq; products: Product[]; quote?: Quote; done: () => void;
}) {
  const [productId, setProductId] = useState(quote?.product_id ?? products[0]!.id);
  const [quantity, setQuantity] = useState(quote?.quantity ?? rfq.quantity);
  const product = products.find(row => row.id === productId);
  const tier = product?.tiers.find(row => Number(row.min_qty) <= Number(quantity) &&
    (row.max_qty == null || Number(quantity) < Number(row.max_qty)));
  const responseEnds = Date.parse(rfq.response_deadline);
  const earliestDelivery = responseEnds + 60_000;
  const estimatedDelivery = Date.now() + Math.max(1, product?.lead_time_days ?? 2) * 86_400_000;
  const defaultDelivery = Math.min(Date.parse(rfq.needed_by), Math.max(earliestDelivery, estimatedDelivery));
  return <Form label={quote ? "Submit revision" : "Submit pooled quote"} onDone={done} submit={async values => {
    if (!tier) throw new Error("Add a catalog price tier for the quoted quantity.");
    const body: Model<"QuoteCreate"> = { product_id: productId, quantity, unit_price: tier.unit_price,
      lead_time_days: Number(text(values, "lead")), delivery_by: dateTime(text(values, "delivery")),
      message: text(values, "message") || null };
    if (quote) await checked(await api.PATCH("/quotes/{quote_id}", { params: { ...mutation(), path: { quote_id: quote.id } }, body }));
    else await checked(await api.POST("/pool-rfqs/{rfq_id}/quotes", { params: { ...mutation(), path: { rfq_id: rfq.id } }, body }));
  }}>
    <label>Catalog product<select value={productId} onChange={event => setProductId(event.target.value)} required>
      {products.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
    </select></label>
    <div className="fields" key={productId}>
      <label>Quoted quantity ({rfq.base_unit})<input type="number" min={product?.moq} max={rfq.quantity}
        step="0.001" value={quantity} onChange={event => setQuantity(event.target.value)} required /></label>
      <label>Tier price, ex-GST<output>{tier ? `INR ${tier.unit_price} / ${rfq.base_unit}` : "No matching tier"}</output></label>
      <label>Lead time (days)<input name="lead" type="number" min="0" defaultValue={quote?.lead_time_days ?? product?.lead_time_days} required /></label>
      <label>Delivery by<input name="delivery" type="datetime-local" min={localDateInput(new Date(earliestDelivery))}
        max={localDateInput(new Date(rfq.needed_by))}
        defaultValue={localDateInput(new Date(quote?.delivery_by ?? defaultDelivery))} required /></label>
    </div>
    <label>Message<textarea name="message" maxLength={2000} defaultValue={quote?.message ?? ""} /></label>
  </Form>;
}
