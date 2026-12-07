"use client";

import { useState } from "react";
import { api, checked, mutation, type Model } from "../lib/api";
import { Action, Form, Loading, SpecFields, Status, amount, date, dateTime, future, money, shortId, specs, text, useLoad } from "./ui";

type Item = Model<"ItemResponse">;
type Category = Model<"CategoryResponse">;
type Product = Model<"MarketplaceProduct">;

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return <section className="panel"><h2>{title}</h2>{children}</section>;
}

function ItemForm({ item, categories, done }: { item?: Item; categories: Category[]; done: () => void }) {
  return <Form label={item ? "Save item" : "Add item"} onDone={done} submit={async (values) => {
    const body: Model<"ItemCreate"> = {
      name: text(values, "name"), category_code: text(values, "category_code"), base_unit: text(values, "base_unit") as Item["base_unit"],
      specs: specs(values), reorder_threshold: text(values, "threshold") || null, pack_size: text(values, "pack") || null,
    };
    if (item) await checked(await api.PATCH("/items/{item_id}", { params: { ...mutation(), path: { item_id: item.id } }, body }));
    else await checked(await api.POST("/items", { params: mutation(), body }));
  }}>
    <label>Item name<input name="name" defaultValue={item?.name} required maxLength={160} /></label>
    <SpecFields categories={categories} initial={item} />
    <div className="fields">
      <label>Reorder threshold<input name="threshold" type="number" step="0.001" defaultValue={item?.reorder_threshold ?? ""} /></label>
      <label>Pack size<input name="pack" type="number" step="0.001" min="0.001" defaultValue={item?.pack_size ?? ""} /></label>
    </div>
  </Form>;
}

export function Inventory({ categories }: { categories: Category[] }) {
  const load = useLoad(async () => checked(await api.GET("/items")), []);
  const [report, setReport] = useState<Model<"CsvImportResponse">>();
  if (!load.value) return <Loading error={load.error} />;
  return <div className="stack">
    <Section title="Items">
      {load.value.length === 0 && <p className="muted">Add an item to start tracking stock.</p>}
      {load.value.map((item) => <details key={item.id} className="row-detail">
        <summary><span><strong>{item.name}</strong><small>{item.category_code}</small></span><span>{amount(item.quantity)} {item.base_unit}</span></summary>
        <div className="details-content split">
          <ItemForm item={item} categories={categories} done={load.reload} />
          <div className="stack">
            <Form label="Record movement" onDone={load.reload} submit={async (values) => {
              await checked(await api.POST("/items/{item_id}/movements", {
                params: { ...mutation(), path: { item_id: item.id } }, body: {
                  kind: text(values, "kind") as Model<"MovementCreate">["kind"], quantity: text(values, "quantity"),
                  unit: item.base_unit, note: text(values, "note") || null,
                },
              }));
            }}>
              <label>Movement<select name="kind"><option value="receipt">Receipt</option><option value="consumption">Consumption (negative quantity)</option><option value="adjustment">Adjustment</option></select></label>
              <label>Quantity in {item.base_unit}<input type="number" name="quantity" step="0.001" required /></label>
              <label>Note<input name="note" maxLength={500} /></label>
            </Form>
            <Action secondary action={async () => {
              if (!window.confirm(`Archive ${item.name}?`)) return;
              await checked(await api.POST("/items/{item_id}/archive", { params: { ...mutation(), path: { item_id: item.id } } }));
              load.reload();
            }}>Archive item</Action>
          </div>
        </div>
      </details>)}
    </Section>
    <div className="split">
      <Section title="Add inventory item"><ItemForm categories={categories} done={load.reload} /></Section>
      <Section title="Import consumption CSV">
        <p className="muted">Use columns <code>item_id,occurred_at,quantity,unit</code> and positive quantities.</p>
        {load.value.length > 0 && <details><summary>Item IDs</summary>{load.value.map((item) => <p key={item.id}>{item.name} <code>{item.id}</code></p>)}</details>}
        <Form label="Import CSV" onDone={load.reload} submit={async (values) => {
          const file = values.get("file");
          if (!(file instanceof File) || !file.size) throw Error("Select a CSV file.");
          if (file.size > 2 * 1024 * 1024) throw Error("Choose a CSV file no larger than 2 MiB.");
          const body = await file.text();
          setReport(await checked(await api.POST("/items/import-csv", {
            params: mutation(), headers: { "Content-Type": "text/csv" }, body, bodySerializer: (csv) => String(csv),
          })));
        }}><label>Consumption file<input name="file" type="file" accept=".csv,text/csv" required /></label></Form>
        {report && <div role="status">
          <p>{report.imported} imported · {report.rejected} rejected</p>
          {report.rows.filter((row) => row.status === "rejected").slice(0, 20).map((row) => <p key={row.line}>Row {row.line} · {row.error_code}</p>)}
        </div>}
      </Section>
    </div>
  </div>;
}

export function Search({ categories, selected, toggle, start }: {
  categories: Category[]; selected: Product[]; toggle: (product: Product) => void; start: () => void;
}) {
  const [result, setResult] = useState<Model<"SearchResponse">>();
  return <div className="stack">
    <Section title="Search supplier catalog">
      <Form label="Search" submit={async (values) => setResult(await checked(await api.GET("/suppliers/search", {
        params: { query: { q: text(values, "q"), category_code: text(values, "category") || undefined,
          base_unit: (text(values, "unit") || undefined) as Item["base_unit"] | undefined,
          quantity: text(values, "quantity") || undefined } },
      })))}>
        <label>Product or specification<input name="q" placeholder="Roasted Arabica" maxLength={160} /></label>
        <div className="fields">
          <label>Category<select name="category"><option value="">All categories</option>{categories.map((item) => <option key={item.code} value={item.code}>{item.name}</option>)}</select></label>
          <label>Unit<select name="unit"><option value="">Any unit</option><option>kg</option><option>L</option><option>unit</option></select></label>
          <label>Required quantity<input type="number" name="quantity" min="0.001" step="0.001" /></label>
        </div>
      </Form>
    </Section>
    {selected.length > 0 && <div className="selection"><span>{selected.length} suppliers selected</span><button type="button" className="primary" onClick={start}>Create RFQ</button></div>}
    {result && <section className="panel">
      <div className="section-line"><h2>Search results</h2><span className="status">{result.mode === "hybrid" ? "Hybrid search" : "Keyword search"}</span></div>
      {result.products.length === 0 && <p className="muted">No products match these filters.</p>}
      {result.products.map((product) => <div key={product.id} className="list-row">
        <div><strong>{product.name}</strong><small>{product.supplier?.display_name ?? "Supplier"} · {product.category_code}</small></div>
        <div>{amount(product.available)} {product.base_unit} available<small>MOQ {amount(product.moq)} · {product.lead_time_days} days</small></div>
        <div>{product.tiers[0] && <>{money(product.tiers[0].unit_price)}<small>per {product.base_unit}, ex-GST</small></>}</div>
        <button type="button" onClick={() => toggle(product)}>{selected.some((row) => row.supplier_tenant_id === product.supplier_tenant_id) ? "Remove supplier" : "Select supplier"}</button>
      </div>)}
    </section>}
  </div>;
}

export function Requests({ initialId, selected, clear, openOrders }: { initialId: string; selected: Product[]; clear: () => void; openOrders: () => void }) {
  const [rfqId, setRfqId] = useState(initialId);
  const [offset, setOffset] = useState(0);
  const items = useLoad(async () => checked(await api.GET("/items")), []);
  const requests = useLoad(async () => checked(await api.GET("/rfqs", { params: { query: { offset } } })), [offset]);
  const detail = rfqId && <RequestDetail key={rfqId} id={rfqId} selected={selected}
    clear={clear} changed={requests.reload} openOrders={openOrders} />;
  return <div className="stack">
    {initialId && detail}
    <Section title="Create request for quotation">
      {!items.value ? <Loading error={items.error} /> : items.value.length === 0 ? <p className="muted">Add an inventory item before creating a request.</p> :
        <Form label={selected.length ? "Create and invite" : "Save draft"} submit={async (values) => {
          const draft = await checked(await api.POST("/rfqs", { params: mutation(), body: {
            buyer_item_id: text(values, "item"), quantity: text(values, "quantity"),
            budget_unit_price: text(values, "budget") || null, needed_by: dateTime(text(values, "needed")),
          } }));
          try {
            if (selected.length) {
              await checked(await api.POST("/rfqs/{rfq_id}/invitations", {
                params: { ...mutation(), path: { rfq_id: draft.id } },
                body: { supplier_tenant_ids: selected.map((row) => row.supplier_tenant_id) },
              }));
              clear();
            }
          } finally {
            setRfqId(draft.id); requests.reload();
          }
        }}>
          <label>Inventory item<select name="item" required>{items.value.map((item) => <option key={item.id} value={item.id}>{item.name} ({item.base_unit})</option>)}</select></label>
          <div className="fields">
            <label>Quantity<input name="quantity" type="number" min="0.001" step="0.001" required /></label>
            <label>Budget per unit, ex-GST<input type="number" name="budget" min="0.0001" step="0.0001" /></label>
            <label>Needed by<input name="needed" type="datetime-local" defaultValue={future(6)} required /></label>
          </div>
          {selected.length > 0 && <p className="muted">Inviting {selected.map((row) => row.supplier?.display_name ?? row.name).join(", ")}.</p>}
        </Form>}
    </Section>
    <Section title="Requests">
      {!requests.value ? <Loading error={requests.error} /> : requests.value.length === 0 ? <p className="muted">No requests on this page.</p> :
        requests.value.map((rfq) => <div className="list-row" key={rfq.id}>
          <div><strong>{items.value?.find((item) => item.id === rfq.buyer_item_id)?.name ?? rfq.category_code}</strong><small>RFQ {shortId(rfq.id)}</small></div>
          <div>{amount(rfq.quantity)} {rfq.base_unit}<small>Respond by {date(rfq.response_deadline)}</small></div>
          <Status value={rfq.status} /><button type="button" aria-pressed={rfqId === rfq.id} onClick={() => setRfqId(rfq.id)}>View request</button>
        </div>)}
      <Pager length={requests.value?.length} offset={offset} set={setOffset} />
    </Section>
    {!initialId && detail}
  </div>;
}

export function Pager({ length, offset, set }: { length?: number; offset: number; set: (value: number) => void }) {
  if (!offset && (length ?? 0) < 25) return null;
  return <div className="inline pagination">
    <button disabled={!offset} onClick={() => set(offset - 25)}>Previous page</button>
    <button disabled={length !== 25} onClick={() => set(offset + 25)}>Next page</button>
  </div>;
}

function RequestDetail({ id, selected, clear, changed, openOrders }: {
  id: string; selected: Product[]; clear: () => void; changed: () => void; openOrders: () => void;
}) {
  const [comparison, setComparison] = useState<Model<"QuoteComparison">>();
  const data = useLoad(async () => checked(await api.GET("/rfqs/{rfq_id}", { params: { path: { rfq_id: id } } })), [id]);
  const refresh = () => { data.reload(); changed(); setComparison(undefined); };
  const rfq = data.value;
  const path = { rfq_id: id };
  if (!rfq) return <Loading error={data.error} />;
  const active = rfq.status === "open";
  return <section className="panel">
    <div className="section-line"><h2>RFQ {shortId(id)}</h2><Status value={rfq.status} /></div>
    <p className="muted">{amount(rfq.quantity)} {rfq.base_unit} · Needed {date(rfq.needed_by)} · {rfq.supplier_tenant_ids.length} suppliers invited</p>
    <div className="inline">
      <button onClick={refresh}>Refresh quotes</button>
      {active && <Action secondary action={async () => setComparison(await checked(await api.GET("/rfqs/{rfq_id}/quote-comparison", { params: { path } })))}>Compare quotes</Action>}
      {(active || rfq.status === "draft") && <>
        {selected.length > 0 && <Action action={async () => {
          await checked(await api.POST("/rfqs/{rfq_id}/invitations", { params: { ...mutation(), path }, body: { supplier_tenant_ids: selected.map((row) => row.supplier_tenant_id) } }));
          clear(); refresh();
        }}>Invite selected suppliers</Action>}
        <Action secondary action={async () => {
          if (!window.confirm("Cancel this request?")) return;
          await checked(await api.POST("/rfqs/{rfq_id}/cancel", { params: { ...mutation(), path } })); refresh();
        }}>Cancel RFQ</Action>
      </>}
    </div>
    {rfq.quotes.length === 0 && <p className="muted">{rfq.status === "draft" ? "Select suppliers in Search and invite them to open this draft." : "No supplier quotes yet."}</p>}
    {rfq.quotes.map((quote) => {
      const rank = comparison?.ranked.findIndex((row) => row.quote_id === quote.id) ?? -1;
      const ranked = rank >= 0 ? comparison?.ranked[rank] : undefined;
      const excluded = comparison?.excluded.find((row) => row.quote_id === quote.id);
      return <div className="quote" key={quote.id}>
        <div className="section-line"><strong>{money(quote.unit_price)} / {rfq.base_unit} <span className="muted">ex-GST</span></strong><Status value={quote.status} /></div>
        <p>Supplier {shortId(quote.supplier_tenant_id)} · v{quote.version} · {amount(quote.quantity)} {rfq.base_unit} · Delivery {date(quote.delivery_by)}</p>
        {quote.message && <p>{quote.message}</p>}
        {ranked && <p className="score">Rank {rank + 1} · Score {Number(ranked.score).toFixed(3)} · {Object.entries(ranked.contributions).map(([key, value]) => `${key.replaceAll("_", " ")} ${Number(value).toFixed(3)}`).join(" · ")}</p>}
        {excluded && <p className="muted">{excluded.reasons.map((reason) => reason.toLowerCase().replaceAll("_", " ")).join(", ")}</p>}
        {active && quote.status === "active" && <div className="inline">
          <Action secondary action={async () => {
            await checked(await api.POST("/rfqs/{rfq_id}/counter-recommendations", { params: { ...mutation(), path }, body: { quote_id: quote.id } })); refresh();
          }}>Recommend counter-offer</Action>
          <Action action={async () => {
            if (!window.confirm(`Accept quote for ${money(quote.unit_price)} per ${rfq.base_unit}, ex-GST?`)) return;
            await checked(await api.POST("/quotes/{quote_id}/accept", { params: { ...mutation(), path: { quote_id: quote.id } } })); refresh(); openOrders();
          }}>Accept quote</Action>
        </div>}
      </div>;
    })}
    {rfq.counter_recommendations.length > 0 && <div className="stack">
      <h3>Counter-offers</h3>
      {rfq.counter_recommendations.map((counter) => <div key={counter.id} className="list-row">
        <div><strong>{money(counter.recommended_unit_price)}</strong><small>Quote {shortId(counter.quote_id)} · {counter.sent_at ? `Sent ${date(counter.sent_at)}` : "Private draft"}</small></div>
        {active && !counter.sent_at && <Action action={async () => {
          await checked(await api.POST("/counter-recommendations/{recommendation_id}/send", { params: { ...mutation(), path: { recommendation_id: counter.id } } })); refresh();
        }}>Send counter-offer</Action>}
      </div>)}
    </div>}
  </section>;
}
