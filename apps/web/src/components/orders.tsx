"use client";

import { useState } from "react";
import { api, checked, mutation, type Model } from "../lib/api";
import { Pager } from "./buyer";
import { Action, Form, Loading, Status, amount, date, money, shortId, text, useLoad } from "./ui";

export function Orders({ mode, tenantId }: { mode: "buyer" | "supplier"; tenantId: string }) {
  const [offset, setOffset] = useState(0);
  const orders = useLoad(async () => checked(await api.GET("/pos", { params: { query: { offset } } })), [offset]);
  const visible = orders.value?.filter((order) => (mode === "buyer" ? order.buyer_tenant_id : order.supplier_tenant_id) === tenantId);
  return <section className="panel">
    <div className="section-line"><h2>Purchase orders</h2><button onClick={orders.reload}>Refresh orders</button></div>
    {!visible ? <Loading error={orders.error} /> : visible.length === 0 ? <p className="muted">No orders on this page.</p> :
      visible.map((order) => <details className="row-detail" key={order.id}>
        <summary><span><strong>PO {shortId(order.id)}{order.pool_id && " · Pooled"}</strong><small>{amount(order.quantity)} ordered · Delivery {date(order.delivery_deadline)}</small></span>
          <span>{money(order.line_total)} <Status value={order.status} /></span>
        </summary>
        <OrderActions order={order} mode={mode} done={orders.reload} />
      </details>)}
    <Pager length={orders.value?.length} offset={offset} set={setOffset} />
  </section>;
}

function OrderActions({ order, mode, done }: { order: Model<"PurchaseOrder">; mode: "buyer" | "supplier"; done: () => void }) {
  const path = { po_id: order.id };
  const open = order.status === "created";
  const flagged = order.status === "flagged";
  return <div className="details-content stack">
    <div className="fields"><div>Net <strong>{money(order.line_net)}</strong></div><div>GST <strong>{money(order.line_tax)}</strong></div>
      <div>Total <strong>{money(order.line_total)}</strong></div></div>
    {order.received_at && <p>Received {date(order.received_at)}</p>}
    {order.flag_reason && <p className="callout">{order.flag_reason}{order.admin_sla_deadline && ` · Review due ${date(order.admin_sla_deadline)}`}</p>}
    {(order.cancel_reason || order.resolution_reason) && <p>{order.cancel_reason ?? order.resolution_reason}</p>}
    <div className="inline">
      {mode === "buyer" && (open || flagged) && <Action action={async () => {
        if (!window.confirm(`Confirm full receipt of ${amount(order.quantity)}?`)) return;
        await checked(await api.POST("/pos/{po_id}/receive", { params: { ...mutation(), path } }));
        done();
      }}>Receive order</Action>}
      {(mode === "supplier" ? open || flagged : open && !order.pool_id) && <Action secondary action={async () => {
        if (!window.confirm("Cancel this purchase order?")) return;
        const params = { ...mutation(), path };
        if (mode === "buyer") await checked(await api.POST("/pos/{po_id}/cancel", { params }));
        else await checked(await api.POST("/pos/{po_id}/supplier-cancel", { params }));
        done();
      }}>Cancel order</Action>}
    </div>
    {mode === "buyer" && open && <details><summary>Flag a delivery issue</summary>
      <Form label="Flag order" onDone={done} submit={async (values) => {
        await checked(await api.POST("/pos/{po_id}/flag", { params: { ...mutation(), path }, body: { reason: text(values, "reason") } }));
      }}><label>Reason<input name="reason" required maxLength={500} /></label></Form>
    </details>}
  </div>;
}
