"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api, checked, mutation, session, signOut, switchTenant, type Model } from "../lib/api";
import { Inventory, Requests, Search } from "./buyer";
import { Catalog, SupplierRequests } from "./supplier";
import { Copilot } from "./copilot";
import { Orders } from "./orders";
import { Planning } from "./planning";
import { BuyerPools, SupplierPools } from "./fairmatch";
import { Action, Form, Loading, Status, amount, date, shortId, text, useLoad } from "./ui";

type Mode = "buyer" | "supplier";
type View = "Copilot" | "Overview" | "Inventory" | "Planning" | "Search" | "Requests" | "Pools" | "Orders" | "Catalog" | "Notifications" | "Team";
type Product = Model<"MarketplaceProduct">;

const buyerViews: View[] = ["Overview", "Inventory", "Planning", "Search", "Copilot", "Requests", "Pools", "Orders"];
const supplierViews: View[] = ["Overview", "Catalog", "Requests", "Pools", "Orders"];

export function Workspace({ mode }: { mode: Mode }) {
  const router = useRouter();
  const [view, setView] = useState<View>("Overview");
  const [requestId, setRequestId] = useState("");
  const [selected, setSelected] = useState<Product[]>([]);
  const [tenantRevision, setTenantRevision] = useState(0);
  const scope = useLoad(async () => {
    if (!(await session())) return null;
    const [profile, capabilities, categories] = await Promise.all([
      api.GET("/auth/me").then(checked), api.GET("/auth/workspace").then(checked), api.GET("/categories").then(checked),
    ]);
    return { profile, capabilities, categories };
  }, [tenantRevision]);
  useEffect(() => {
    const end = () => router.replace("/");
    window.addEventListener("ventureos:session-ended", end);
    return () => window.removeEventListener("ventureos:session-ended", end);
  }, [router]);
  useEffect(() => { if (scope.value === null) router.replace("/"); }, [scope.value, router]);

  if (!scope.value) return <main className="gate"><Loading error={scope.error} /><Link href="/">Sign in</Link></main>;
  const { profile, capabilities, categories } = scope.value;
  const allowed = mode === "buyer" ? capabilities.can_buy : capabilities.can_supply;
  const alternate = mode === "buyer" ? capabilities.can_supply : capabilities.can_buy;
  const navigation = [...(mode === "buyer" ? buyerViews : supplierViews), "Notifications" as const,
    ...(profile.role === "owner" ? ["Team" as const] : [])];
  const tenantId = profile.tenant_id;
  if (!tenantId) return <main className="gate"><p>Select a tenant account to open a procurement workspace.</p><Link href="/">Sign in</Link></main>;

  function navigate(destination: View, id = "") {
    setRequestId(id);
    setView(destination);
    window.scrollTo({ top: 0, behavior: "instant" });
  }

  return <div className="workspace">
    <aside className="rail">
      <Link className="brand" href={`/${mode}`} onClick={() => navigate("Overview")}><span className="mark">V</span> VentureOS</Link>
      <div className="rail-caption">{mode === "buyer" ? "Buyer workspace" : "Supplier workspace"}</div>
      <nav aria-label="Workspace">
        {allowed && navigation.map((entry) => <button type="button" key={entry} onClick={() => navigate(entry)}
          aria-current={entry === view ? "page" : undefined}
        >{entry}</button>)}
      </nav>
      {alternate && <Link className="switch-link" href={mode === "buyer" ? "/supplier" : "/buyer"}>
        {mode === "buyer" ? "Supplier workspace" : "Buyer workspace"}
      </Link>}
    </aside>
    <div className="main-pane">
      <header className="topbar">
        <div><strong>{capabilities.name}</strong><small>{profile.role}</small></div>
        <div className="inline">
          {profile.memberships.length > 1 && <label className="compact">Tenant
            <select value={tenantId} onChange={async (event) => {
              try { await switchTenant(event.target.value); setSelected([]); setView("Overview"); setTenantRevision((value) => value + 1); }
              catch (error) { window.alert(error instanceof Error ? error.message : "Could not switch tenant."); }
            }}>{profile.memberships.map((membership) => <option key={membership.tenant_id} value={membership.tenant_id}>
              {membership.tenant_id === tenantId ? capabilities.name : `Workspace ${shortId(membership.tenant_id)}`}
            </option>)}</select>
          </label>}
          <Action secondary action={async () => { await signOut(); router.replace("/"); }}>Sign out</Action>
        </div>
      </header>
      <main className="content" key={`${tenantId}/${mode}`}>
        <div className="page-title"><h1>{allowed ? view : "Workspace access"}</h1></div>
        {!allowed ? <section className="panel"><p>This account lacks access to the {mode} workspace.</p>
          {alternate && <Link href={mode === "buyer" ? "/supplier" : "/buyer"}>Open your workspace</Link>}</section> :
          <>
            {view === "Overview" && <Overview mode={mode} navigate={navigate} />}
            {mode === "buyer" && view === "Copilot" && <Copilot openRequests={id => navigate("Requests", id)} />}
            {view === "Inventory" && <Inventory categories={categories} />}
            {view === "Planning" && <Planning openRequests={() => navigate("Requests")} />}
            {view === "Search" && <Search categories={categories} selected={selected} toggle={(product) => setSelected((previous) =>
              previous.some((row) => row.supplier_tenant_id === product.supplier_tenant_id)
                ? previous.filter((row) => row.supplier_tenant_id !== product.supplier_tenant_id) : [...previous, product],
            )} start={() => navigate("Requests")} />}
            {view === "Requests" && (mode === "buyer"
              ? <Requests initialId={requestId} selected={selected} clear={() => setSelected([])} openOrders={() => navigate("Orders")} />
              : <SupplierRequests />)}
            {view === "Pools" && (mode === "buyer"
              ? <BuyerPools key={requestId} initialPool={requestId} openDraft={id => navigate("Requests", id)}
                openOrders={() => navigate("Orders")} />
              : <SupplierPools />)}
            {view === "Catalog" && <Catalog categories={categories} />}
            {view === "Orders" && <Orders mode={mode} tenantId={tenantId} />}
            {view === "Notifications" && <Notifications navigate={navigate} />}
            {view === "Team" && <Team />}
          </>}
      </main>
    </div>
  </div>;
}

function Overview({ mode, navigate }: { mode: Mode; navigate: (view: View) => void }) {
  const buyer = mode === "buyer";
  const results = useLoad(async () => {
    if (buyer) {
      const [items, low, orders] = await Promise.all([
        api.GET("/items").then(checked), api.GET("/inventory/low-stock").then(checked), api.GET("/pos").then(checked),
      ]);
      return { cards: [{ name: "Inventory items", value: items.length }, { name: "Low stock", value: low.length }], low, orders };
    }
    const [products, rfqs, orders] = await Promise.all([
      api.GET("/supplier/products").then(checked), api.GET("/supplier/rfqs").then(checked), api.GET("/pos").then(checked),
    ]);
    return { cards: [{ name: "Catalog products", value: products.length }, { name: "Open invitations", value: rfqs.filter((row) => row.status === "open").length }], low: [], orders };
  }, [mode]);
  if (!results.value) return <Loading error={results.error} />;
  return <div className="stack">
    <section className="welcome"><div><h2>{buyer ? "Purchasing" : "Supplier operations"}</h2>
      <p>{buyer ? "Find suppliers and send a request for quotation." : "Review invitations and respond with a quote."}</p></div>
      <button className="primary" onClick={() => navigate(buyer ? "Search" : "Requests")}>{buyer ? "Search suppliers" : "Review requests"}</button>
    </section>
    <div className="stat-grid">{results.value.cards.map((card) => <div className="stat panel" key={card.name}><span>{card.name}</span><strong>{card.value}</strong></div>)}</div>
    {buyer && <section className="panel"><div className="section-line"><h2>Low stock</h2><button onClick={() => navigate("Inventory")}>View inventory</button></div>
      {results.value.low.length === 0 ? <p className="muted">No items below their reorder threshold.</p> :
        results.value.low.map((item) => <div className="list-row" key={item.id}><strong>{item.name}</strong><span>{amount(item.quantity)} {item.base_unit}</span></div>)}
    </section>}
    <section className="panel"><div className="section-line"><h2>Recent orders</h2><button onClick={() => navigate("Orders")}>View orders</button></div>
      {results.value.orders.length === 0 ? <p className="muted">No purchase orders yet.</p> :
        results.value.orders.slice(0, 5).map((order) => <div className="list-row" key={order.id}>
          <strong>PO {shortId(order.id)}</strong><span>{date(order.created_at)}</span><Status value={order.status} />
        </div>)}
    </section>
  </div>;
}

function Notifications({ navigate }: { navigate: (view: View, id?: string) => void }) {
  const notices = useLoad(async () => checked(await api.GET("/notifications")), []);
  const names: Record<string, string> = {
    "po.delivery_reminder": "Delivery reminder", "verification.decided": "Supplier verification review",
    "pool.allocation_proposed": "Pool allocation ready to review", "pool.fallback": "Solo request draft ready",
    "pool.committed": "Pooled purchase order created",
  };
  return <section className="panel"><h2>Inbox</h2>
    {!notices.value ? <Loading error={notices.error} /> : notices.value.length === 0 ? <p className="muted">No notifications yet.</p> :
      notices.value.map((notification) => <div className="list-row" key={notification.id}>
        <div><strong>{names[notification.kind] ?? notification.kind}</strong><small>{date(notification.created_at)}</small>
          {notification.kind === "po.delivery_reminder" && typeof notification.payload?.po_id === "string" &&
            <p>PO {shortId(notification.payload.po_id)} awaits delivery confirmation.</p>}
          {notification.kind === "pool.allocation_proposed" && typeof notification.payload?.pool_id === "string" &&
            <button onClick={() => navigate("Pools", String(notification.payload.pool_id))}>Open pool</button>}
          {notification.kind === "pool.fallback" && typeof notification.payload?.rfq_id === "string" &&
            <button onClick={() => navigate("Requests", String(notification.payload.rfq_id))}>Open solo draft</button>}
          {notification.kind === "pool.committed" && <button onClick={() => navigate("Orders")}>View purchase orders</button>}
          {typeof notification.payload?.status === "string" && <p>{notification.payload.status}{typeof notification.payload.reason === "string" && ` · ${notification.payload.reason}`}</p>}
        </div>
        {!notification.read_at && <Action secondary action={async () => {
          await checked(await api.POST("/notifications/{notification_id}/read", {
            params: { ...mutation(), path: { notification_id: notification.id } },
          }));
          notices.reload();
        }}>Mark as read</Action>}
      </div>)}
  </section>;
}

function Team() {
  const [link, setLink] = useState("");
  const [copied, setCopied] = useState(false);
  const display = (kind: "invite" | "reset", token: string) => {
    const params = new URLSearchParams({ kind, token });
    setLink(`${window.location.origin}/#${params}`); setCopied(false);
  };
  return <div className="stack">
    <div className="split">
      <section className="panel"><h2>Invite a teammate</h2>
        <Form label="Create invite link" submit={async (values) => {
          const result = await checked(await api.POST("/auth/invite-links", {
            body: { role: text(values, "role") as Model<"InviteIssueBody">["role"] },
          }));
          display("invite", result.token);
        }}><label>Role<select name="role"><option value="buyer">Buyer</option><option value="supplier">Supplier</option><option value="owner">Owner</option></select></label></Form>
      </section>
      <section className="panel"><h2>Help a teammate reset a password</h2>
        <Form label="Create reset link" submit={async (values) => {
          const result = await checked(await api.POST("/auth/reset-links", { body: { user_id: text(values, "user") } }));
          display("reset", result.token);
        }}><label>Teammate user ID<input name="user" required /></label></Form>
      </section>
    </div>
    {link && <section className="panel"><h2>Single-use link</h2><label>Link<input readOnly value={link} onFocus={(event) => event.target.select()} /></label>
      <Action action={async () => { await navigator.clipboard.writeText(link); setCopied(true); }}>{copied ? "Copied" : "Copy link"}</Action></section>}
  </div>;
}
