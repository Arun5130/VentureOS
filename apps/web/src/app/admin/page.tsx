"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { api, checked, mutation, session, signIn, signOut } from "../../lib/api";
import { Action, Form, Loading, date, shortId, text, useLoad } from "../../components/ui";

export default function AdminInbox() {
  const [actor, setActor] = useState<string | null>();
  const [sessionError, setSessionError] = useState("");
  useEffect(() => {
    const ended = () => setActor(null);
    window.addEventListener("ventureos:session-ended", ended);
    session().then(scope => setActor(scope?.role === "platform_admin" ? scope.user_id : null),
      () => { setSessionError("Sign in to open the admin inbox."); setActor(null); });
    return () => window.removeEventListener("ventureos:session-ended", ended);
  }, []);
  return <main className="gate">
    <Link href="/" className="brand"><span className="mark">V</span> VentureOS</Link>
    {actor === undefined ? <Loading /> : actor === null ? <section className="panel">
      <h1>Platform administration</h1>
      {sessionError && <p role="status">{sessionError}</p>}
      <Form label="Sign in" submit={async values => {
        const scope = await signIn({ email: text(values, "email"), password: String(values.get("password") ?? ""), platform_admin: true });
        setActor(scope.user_id);
      }}>
        <label>Email<input name="email" type="email" autoComplete="username" required /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
      </Form>
    </section> : <Inbox key={actor} onSignOut={() => setActor(null)} />}
  </main>;
}

function Inbox({ onSignOut }: { onSignOut: () => void }) {
  const alerts = useLoad(async () => checked(await api.GET("/admin/notifications")), []);
  const orders = useLoad(async () => checked(await api.GET("/admin/flagged-pos")), []);
  function refresh() {
    alerts.reload();
    orders.reload();
  }
  return <div className="stack">
    <div className="section-line"><h1>Admin inbox</h1>
      <Action secondary action={async () => { await signOut(); onSignOut(); }}>Sign out</Action>
    </div>
    <section className="panel">
      <div className="section-line"><h2>Flagged order alerts</h2><button onClick={refresh}>Refresh</button></div>
      {!alerts.value ? <Loading error={alerts.error} /> : !alerts.value.length ? <p className="muted">No alerts.</p> :
        alerts.value.map(alert => <div className="list-row" key={alert.id}>
          <div><strong>PO {typeof alert.payload.po_id === "string" ? shortId(alert.payload.po_id) : ""}</strong>
            <small>Flagged {date(alert.created_at)}</small></div>
          {!alert.read_at && <Action secondary action={async () => {
            await checked(await api.POST("/admin/notifications/{notification_id}/read", {
              params: { ...mutation(), path: { notification_id: alert.id } },
            }));
            alerts.reload();
          }}>Mark as read</Action>}
        </div>)}
    </section>
    <section className="panel"><h2>Orders awaiting resolution</h2>
      {!orders.value ? <Loading error={orders.error} /> : !orders.value.length ? <p className="muted">No flagged orders.</p> :
        orders.value.map(order => <details className="row-detail" key={order.id}>
          <summary><span><strong>PO {shortId(order.id)}{order.pool_id && " · Pooled"}</strong>
            <small>{order.admin_sla_deadline && `Review due ${date(order.admin_sla_deadline)}`}</small></span></summary>
          <div className="details-content"><p>{order.flag_reason}</p>
            <Form label="Close as unresolved" onDone={refresh} submit={async values => {
              await checked(await api.POST("/admin/pos/{po_id}/resolve", { params: { ...mutation(), path: { po_id: order.id } },
                body: { reason: text(values, "reason") } }));
            }}><label>Resolution reason<input name="reason" maxLength={500} required /></label></Form>
          </div>
        </details>)}
    </section>
  </div>;
}
