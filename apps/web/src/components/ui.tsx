"use client";

import { useEffect, useState, type DependencyList, type FormEvent, type ReactNode } from "react";
import type { Model } from "../lib/api";

export const money = (value: number | string) => new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" }).format(Number(value));
export const amount = (value: string | number) => Number(value).toLocaleString("en-IN", { maximumFractionDigits: 3 });
export const date = (value: string) => new Date(value).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
export const dateTime = (value: string) => new Date(value).toISOString();
export const shortId = (value: string) => value.slice(-8).toUpperCase();
export const localDateInput = (time: Date) => new Date(time.getTime() - time.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
export const future = (days: number) => localDateInput(new Date(Date.now() + days * 86400000));

const states: Record<string, string> = {
  draft: "Draft", open: "Open", accepted: "Accepted", closed_expired: "Expired", cancelled: "Cancelled",
  created: "Awaiting delivery", received: "Received", flagged: "Flagged", active: "Active", superseded: "Superseded",
  cancelled_buyer: "Buyer cancelled", cancelled_supplier: "Supplier cancelled", closed_unresolved: "Closed without resolution",
  expired_non_delivery: "Expired", ready: "Ready", pending: "Pending", failed: "Failed",
};

export function Status({ value }: { value: string }) {
  return <span className={`status status-${value}`}>{states[value] ?? value.replaceAll("_", " ")}</span>;
}

export function PayloadHash({ value }: { value: string }) {
  return <code className="payload-hash" title={`SHA-256 ${value}`}>Hash: {value.slice(0, 8)}…</code>;
}

export function Form({ children, submit, onDone, label = "Save" }: {
  children: ReactNode; submit: (values: FormData) => Promise<unknown>; onDone?: () => void; label?: string;
}) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function handle(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const values = new FormData(event.currentTarget);
    setBusy(true); setMessage("");
    try { await submit(values); onDone?.(); }
    catch (error) { setMessage(error instanceof Error ? error.message : "Could not save the request."); }
    finally { setBusy(false); }
  }
  return <form onSubmit={handle} className="form">
    {children}
    {message && <p className="problem" role="alert">{message}</p>}
    <button className="primary" disabled={busy}>{busy ? "Working…" : label}</button>
  </form>;
}

export function Action({ children, action, secondary = false }: { children: ReactNode; action: () => Promise<unknown>; secondary?: boolean }) {
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  async function run() {
    setBusy(true); setMessage("");
    try { await action(); }
    catch (error) { setMessage(error instanceof Error ? error.message : "Request failed."); }
    finally { setBusy(false); }
  }
  return <div className="action"><button type="button" className={secondary ? "" : "primary"} onClick={run} disabled={busy}>
    {busy ? "Working…" : children}
  </button>{message && <p role="alert" className="problem">{message}</p>}</div>;
}

export function useLoad<T>(load: () => Promise<T>, dependencies: DependencyList) {
  const [value, setValue] = useState<T>();
  const [error, setError] = useState("");
  const [revision, update] = useState(0);
  useEffect(() => {
    let live = true;
    setError(""); setValue(undefined);
    load().then((data) => { if (live) setValue(data); }, (issue: unknown) => {
      if (live) setError(issue instanceof Error ? issue.message : "Unable to load data.");
    });
    return () => { live = false; };
  }, [...dependencies, revision]);
  return { value, error, reload: () => update((current) => current + 1) };
}

export function Loading({ error }: { error?: string }) {
  return <p className={error ? "problem" : "muted"} role={error ? "alert" : "status"}>{error || "Loading…"}</p>;
}

export function text(values: FormData, key: string) { return String(values.get(key) ?? "").trim(); }

export function SpecFields({ categories, initial }: {
  categories: Model<"CategoryResponse">[];
  initial?: { category_code: string; base_unit: string; specs?: Record<string, string> };
}) {
  const [code, setCode] = useState(initial?.category_code ?? categories[0]?.code ?? "");
  const selected = categories.find((category) => category.code === code);
  return <>
    <div className="fields">
      <label>Category<select name="category_code" value={code} onChange={(event) => setCode(event.target.value)} required>
        {categories.map((cat) => <option key={cat.code} value={cat.code}>{cat.name}</option>)}
      </select></label>
      <label>Unit<select name="base_unit" defaultValue={initial?.base_unit ?? "kg"}><option>kg</option><option>L</option><option>unit</option></select></label>
    </div>
    {selected?.specs.map((spec) => <label key={`${code}/${spec.key}`}>{spec.key.replaceAll("_", " ")}
      {spec.allowed_values?.length ?
        <select name={`spec:${spec.key}`} required={spec.critical} defaultValue={code === initial?.category_code ? initial?.specs?.[spec.key] ?? "" : ""}>
          <option value="">Select specification</option>
          {spec.allowed_values.map((value) => <option key={value}>{value}</option>)}
        </select> : <input name={`spec:${spec.key}`} defaultValue={initial?.specs?.[spec.key]} required={spec.critical} />}
    </label>)}
  </>;
}

export function specs(values: FormData) {
  return Object.fromEntries([...values].filter(([key, value]) => key.startsWith("spec:") && value)
    .map(([key, value]) => [key.slice(5), String(value)]));
}
