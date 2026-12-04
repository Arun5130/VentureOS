"use client";

import { useState } from "react";
import { api, checked, mutation, type Model } from "../lib/api";
import { Action, Form, Loading, SpecFields, Status, amount, date, dateTime, future, localDateInput, money, shortId, specs, text, useLoad } from "./ui";

type Product = Model<"ProductResponse">;
type Category = Model<"CategoryResponse">;
type Rfq = Model<"SupplierRfq">;
type Quote = Model<"QuoteResponse">;

function ProductForm({ categories, product, done }: { categories: Category[]; product?: Product; done: () => void }) {
  return <Form label={product ? "Save product" : "Add product"} onDone={done} submit={async (values) => {
    const body: Model<"ProductBody"> = {
      name: text(values, "name"), category_code: text(values, "category_code"), specs: specs(values),
      base_unit: text(values, "base_unit") as Product["base_unit"], on_hand: text(values, "stock"),
      pack_size: text(values, "pack") || null, moq: text(values, "moq"), lead_time_days: Number(text(values, "lead")),
      gst_rate: Number(text(values, "gst")) as Product["gst_rate"],
    };
    if (product) await checked(await api.PATCH("/supplier/products/{product_id}", { params: { ...mutation(), path: { product_id: product.id } }, body }));
    else await checked(await api.POST("/supplier/products", { params: mutation(), body }));
  }}>
    <label>Product name<input name="name" defaultValue={product?.name} required maxLength={160} /></label>
    <SpecFields categories={categories} initial={product} />
    <div className="fields">
      <label>On hand<input name="stock" type="number" min="0" step="0.001" defaultValue={product?.on_hand ?? "0"} required /></label>
      <label>MOQ<input name="moq" type="number" min="0.001" step="0.001" defaultValue={product?.moq} required /></label>
      <label>Pack size<input name="pack" type="number" min="0.001" step="0.001" defaultValue={product?.pack_size ?? ""} /></label>
      <label>Lead time (days)<input name="lead" type="number" min="0" step="1" defaultValue={product?.lead_time_days ?? 2} required /></label>
      <label>GST rate<select name="gst" defaultValue={product?.gst_rate ?? 0}>{[0, 5, 12, 18, 28].map((rate) => <option key={rate} value={rate}>{rate}%</option>)}</select></label>
    </div>
  </Form>;
}

function PriceTiers({ product, done }: { product: Product; done: () => void }) {
  const [rows, setRows] = useState<(Model<"TierBody"> & { id: string })[]>(product.tiers);
  return <div>
    <h3>Price tiers</h3>
    <Form label="Save tiers" onDone={done} submit={async (values) => {
      await checked(await api.PUT("/supplier/products/{product_id}/tiers", {
        params: { ...mutation(), path: { product_id: product.id } },
        body: { tiers: rows.map(({ id }) => ({
          min_qty: text(values, `min-${id}`), max_qty: text(values, `max-${id}`) || null, unit_price: text(values, `price-${id}`),
        })) },
      }));
    }}>
      {rows.map((row) => <div className="fields" key={row.id}>
        <label>From<input name={`min-${row.id}`} type="number" min="0.001" step="0.001" defaultValue={row.min_qty} required /></label>
        <label>Up to (exclusive)<input name={`max-${row.id}`} type="number" min="0.001" step="0.001" defaultValue={row.max_qty ?? ""} /></label>
        <label>Unit price, ex-GST<input name={`price-${row.id}`} type="number" min="0.0001" step="0.0001" defaultValue={row.unit_price} required /></label>
        <button type="button" onClick={() => setRows((current) => current.filter((tier) => tier.id !== row.id))}>Remove tier</button>
      </div>)}
      {rows.length < 100 && <button type="button" onClick={() => setRows((current) => [...current, { id: crypto.randomUUID(), min_qty: "", unit_price: "" }])}>Add tier</button>}
    </Form>
  </div>;
}

export function Catalog({ categories }: { categories: Category[] }) {
  const load = useLoad(async () => checked(await api.GET("/supplier/products")), []);
  const profile = useLoad(async () => {
    const result = await api.GET("/supplier/profile");
    return result.response.status === 404 ? null : checked(result);
  }, []);
  return <div className="stack">
    <section className="panel"><div className="section-line"><h2>Supplier profile</h2>{profile.value && <Status value={profile.value.verification_status} />}</div>
      {profile.value === undefined ? <Loading error={profile.error} /> :
        <details><summary>{profile.value ? "Edit supplier profile" : "Create supplier profile"}</summary>
        <Form onDone={profile.reload} label="Save profile" submit={async (values) => {
          await checked(await api.PUT("/supplier/profile", { params: mutation(), body: {
            display_name: text(values, "name"), address_text: text(values, "address"), description: text(values, "description") || null,
            latitude: Number(text(values, "lat")), longitude: Number(text(values, "lng")), gstin: text(values, "gstin") || null,
          } }));
        }}>
          <label>Display name<input name="name" defaultValue={profile.value?.display_name} required /></label>
          <label>Address<input name="address" defaultValue={profile.value?.address_text} required /></label>
          <label>Description<textarea name="description" defaultValue={profile.value?.description ?? ""} /></label>
          <div className="fields">
            <label>Latitude<input name="lat" type="number" min="-90" max="90" step="any" defaultValue={profile.value?.latitude} required /></label>
            <label>Longitude<input name="lng" type="number" min="-180" max="180" step="any" defaultValue={profile.value?.longitude} required /></label>
            <label>GSTIN<input name="gstin" defaultValue={profile.value?.gstin ?? ""} /></label>
          </div>
        </Form></details>}
      {profile.value && ["unverified", "rejected"].includes(profile.value.verification_status) && <Action secondary action={async () => {
        await checked(await api.POST("/supplier/verification-request", { params: mutation() }));
        profile.reload();
      }}>Request verification</Action>}
    </section>
    <section className="panel"><h2>Catalog</h2>
      {!load.value ? <Loading error={load.error} /> : load.value.length === 0 ? <p className="muted">No products in your catalog.</p> :
        load.value.map((product) => <details className="row-detail" key={product.id}>
          <summary><span><strong>{product.name}</strong><small>{product.category_code} · MOQ {amount(product.moq)}</small></span>
            <span>{amount(product.available)} {product.base_unit} available<small>{amount(product.reserved_qty)} {product.base_unit} reserved</small></span>
          </summary>
          <div className="details-content split">
            <ProductForm categories={categories} product={product} done={load.reload} />
            <div className="stack">
              <PriceTiers product={product} done={load.reload} />
              <Action secondary action={async () => {
                if (!window.confirm(`Archive ${product.name}?`)) return;
                await checked(await api.DELETE("/supplier/products/{product_id}", { params: { ...mutation(), path: { product_id: product.id } } }));
                load.reload();
              }}>Archive product</Action>
            </div>
          </div>
        </details>)}
    </section>
    <section className="panel"><h2>Add product</h2><ProductForm categories={categories} done={load.reload} /></section>
  </div>;
}

function QuoteForm({ rfq, quote, products, done }: {
  rfq: Rfq; quote?: Quote; products: Product[]; done: () => void;
}) {
  const matching = products.filter((product) => product.category_code === rfq.category_code && product.base_unit === rfq.base_unit);
  const [productId, setProduct] = useState(quote?.product_id ?? matching[0]?.id ?? "");
  const product = matching.find((entry) => entry.id === productId);
  const tier = product?.tiers.find((entry) => Number(entry.min_qty) <= Number(rfq.quantity) &&
    (entry.max_qty == null || Number(entry.max_qty) > Number(rfq.quantity)));
  const counter = rfq.counter_offers.find((offer) => offer.quote_id === quote?.id);
  if (matching.length === 0) return <p className="muted">Add a matching product before quoting.</p>;
  return <Form label={quote ? "Submit revision" : "Submit quote"} onDone={done} submit={async (values) => {
    const body: Model<"QuoteCreate"> = {
      product_id: text(values, "product"), quantity: text(values, "quantity"), unit_price: text(values, "price"),
      lead_time_days: Number(text(values, "lead")), delivery_by: dateTime(text(values, "delivery")),
      message: text(values, "message") || null,
    };
    if (quote) await checked(await api.PATCH("/quotes/{quote_id}", { params: { ...mutation(), path: { quote_id: quote.id } }, body }));
    else await checked(await api.POST("/rfqs/{rfq_id}/quotes", { params: { ...mutation(), path: { rfq_id: rfq.id } }, body }));
  }}>
    <label>Product<select name="product" value={productId} onChange={(event) => setProduct(event.target.value)} required>
      {matching.map((entry) => <option key={entry.id} value={entry.id}>{entry.name}</option>)}
    </select></label>
    <div className="fields" key={productId}>
      <label>Quantity in {rfq.base_unit}<input name="quantity" type="number" step="0.001" min="0.001" defaultValue={quote?.quantity ?? rfq.quantity} required /></label>
      <label>Unit price, ex-GST<input name="price" type="number" step="0.0001" min="0.0001" defaultValue={counter?.recommended_unit_price ?? quote?.unit_price ?? tier?.unit_price} required /></label>
      <label>Lead time (days)<input name="lead" type="number" min="0" defaultValue={quote?.lead_time_days ?? product?.lead_time_days ?? 2} required /></label>
      <label>Delivery by<input name="delivery" type="datetime-local" defaultValue={quote ? localDateInput(new Date(quote.delivery_by)) : future(Math.max(1, product?.lead_time_days ?? 2))} required /></label>
    </div>
    <label>Message<textarea name="message" maxLength={2000} defaultValue={quote?.message ?? ""} /></label>
  </Form>;
}

export function SupplierRequests() {
  const requests = useLoad(async () => checked(await api.GET("/supplier/rfqs")), []);
  const products = useLoad(async () => checked(await api.GET("/supplier/products")), []);
  return <section className="panel">
    <div className="section-line"><h2>Invited requests</h2><button onClick={requests.reload}>Refresh requests</button></div>
    {!requests.value || !products.value ? <Loading error={requests.error || products.error} /> :
      requests.value.length === 0 ? <p className="muted">No invitations yet.</p> :
      requests.value.map((rfq) => {
        const active = rfq.quotes.find((quote) => quote.status === "active");
        return <details key={rfq.id} className="row-detail">
          <summary><span><strong>{rfq.category_code} · {amount(rfq.quantity)} {rfq.base_unit}</strong><small>RFQ {shortId(rfq.id)} · Respond by {date(rfq.response_deadline)}</small></span><Status value={rfq.status} /></summary>
          <div className="details-content stack">
            <p>Needed {date(rfq.needed_by)} · {Object.entries(rfq.specs).map(([key, value]) => `${key} ${value}`).join(" · ")}</p>
            {rfq.quotes.map((quote) => <div className="list-row" key={quote.id}><span>Quote v{quote.version} · {money(quote.unit_price)} per {rfq.base_unit}</span><Status value={quote.status} /></div>)}
            {rfq.counter_offers.map((offer) => <div className="callout" key={offer.id}>Buyer counter-offer · {money(offer.recommended_unit_price)} per {rfq.base_unit}, ex-GST</div>)}
            {rfq.status === "open" && <QuoteForm key={active?.id ?? rfq.id} rfq={rfq} quote={active} products={products.value!} done={requests.reload} />}
          </div>
        </details>;
      })}
  </section>;
}
