"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, ApiError, checked, mutation, type Model } from "../lib/api";
import { CopilotStreamError, readCopilotTurn } from "../lib/copilot-stream";
import { proposalHash } from "../lib/proposal-hash";
import { PayloadHash, shortId } from "./ui";

type Proposal = Model<"Proposal">;
type Decision = "approve" | "reject";

export function Copilot({ openRequests }: { openRequests: (id?: string) => void }) {
  const [text, setText] = useState("");
  const [feedback, setFeedback] = useState("");
  const [working, setWorking] = useState(false);
  const [budgetExhausted, setBudgetExhausted] = useState(false);
  const [problem, setProblem] = useState("");
  const [proposal, setProposal] = useState<Proposal>();
  const [saved, setSaved] = useState("");
  const [busy, setBusy] = useState(false);
  const session = useRef<{ id?: string; params: ReturnType<typeof mutation> } | null>(null);
  const pending = useRef<{ text: string; params: ReturnType<typeof mutation> } | null>(null);
  const flight = useRef<AbortController | null>(null);
  useEffect(() => () => flight.current?.abort(), []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const request = text.trim();
    if (!request || flight.current || budgetExhausted) return;
    const controller = new AbortController();
    flight.current = controller;
    const { signal } = controller;
    setBusy(true); setFeedback(""); setProblem(""); setSaved("");
    try {
      session.current ??= { params: mutation() };
      const scope = session.current;
      if (!scope.id) scope.id = (await checked(await api.POST("/copilot/sessions", { params: scope.params, signal }))).session_id;
      signal.throwIfAborted();
      if (pending.current?.text !== request) pending.current = { text: request, params: mutation() };
      const stream = await checked(await api.POST("/copilot/sessions/{session_id}/messages", {
        params: { ...pending.current.params, path: { session_id: scope.id } },
        headers: { Accept: "text/event-stream" }, parseAs: "stream", body: { text: request }, signal,
      }));
      if (!stream) throw new Error("The proposal stream was unavailable. Retry the same request.");
      const response = await readCopilotTurn(stream, () => setWorking(true));
      signal.throwIfAborted();
      pending.current = null;
      if ("approval_id" in response) {
        if (await proposalHash(response.payload) !== response.payload_hash) {
          throw new Error("The proposal failed its integrity check. Request a new proposal.");
        }
        setProposal(response);
      } else setFeedback(response.question);
    } catch (error) {
      if (!signal.aborted) {
        if ((error instanceof CopilotStreamError || error instanceof ApiError) && error.code === "COPILOT_BUDGET_EXHAUSTED") {
          setBudgetExhausted(true);
        }
        setProblem(error instanceof Error ? error.message : "Could not prepare the proposal.");
      }
    } finally {
      flight.current = null; setBusy(false); setWorking(false);
    }
  }

  return <section className="panel copilot-intake">
    <h2>Draft a request for quotation</h2>
    {proposal ? <Review key={proposal.approval_id} proposal={proposal} done={(message, id) => {
      setProposal(undefined); setFeedback(message); setSaved(id ?? "");
      if (id) setText("");
    }} /> : <>
      <form className="form" onSubmit={submit}>
        <label>What do you need?
          <textarea value={text} onChange={event => setText(event.target.value)} required maxLength={2000}
            disabled={busy} placeholder="Order 5 kg of House coffee by tomorrow, up to INR 400 per kg." />
        </label>
        <small>Use the item’s inventory name, quantity, unit and deadline.</small>
        <button className="primary" disabled={busy || budgetExhausted || !text.trim()}>{busy ? "Preparing proposal…" : "Prepare proposal"}</button>
      </form>
      {working && <p role="status" className="muted">Checking the request against your inventory…</p>}
      {feedback && <p role="status" className="callout">{feedback}</p>}
      {problem && <p role="alert" className="problem">{problem}</p>}
      {budgetExhausted && <button type="button" onClick={() => {
        session.current = null; pending.current = null; setBudgetExhausted(false); setProblem("");
      }}>Start a new session</button>}
      {saved && <button onClick={() => openRequests(saved)}>Open saved draft</button>}
    </>}
    <button className="text-button" onClick={() => openRequests()}>Open manual RFQ form</button>
  </section>;
}

function Review({ proposal, done }: { proposal: Proposal; done: (message: string, id?: string) => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const [expired, setExpired] = useState(() => Date.parse(proposal.expires_at) <= Date.now());
  const [attempt, setAttempt] = useState<Decision>();
  const key = useRef<ReturnType<typeof mutation> | null>(null);
  const flight = useRef<AbortController | null>(null);
  const { item, terms } = proposal.payload;
  useEffect(() => {
    const modal = dialog.current!;
    modal.showModal();
    const timer = window.setTimeout(() => setExpired(true), Math.max(0, Date.parse(proposal.expires_at) - Date.now()));
    return () => { clearTimeout(timer); flight.current?.abort(); modal.close(); };
  }, [proposal]);

  async function decide(choice: Decision) {
    if (flight.current || (attempt && choice !== attempt)) return;
    const controller = new AbortController();
    flight.current = controller;
    setBusy(true); setProblem(""); setAttempt(choice);
    key.current ??= mutation();
    const params = { ...key.current, path: { approval_id: proposal.approval_id } };
    const options = { params, body: { payload_hash: proposal.payload_hash }, signal: controller.signal };
    try {
      if (choice === "approve") {
        const receipt = await checked(await api.POST("/approvals/{approval_id}/approve", options));
        done(`Saved RFQ ${shortId(receipt.rfq_id)} as a draft.`, receipt.rfq_id);
      } else {
        await checked(await api.POST("/approvals/{approval_id}/reject", options));
        done("Proposal rejected.");
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && ["APPROVAL_STALE", "APPROVAL_USED", "APPROVAL_EXPIRED",
        "APPROVAL_UNAVAILABLE", "APPROVAL_MISMATCH", "TENANT_FORBIDDEN"].includes(error.code ?? "")) {
        done(error.message);
      } else setProblem("The decision could not be confirmed. Retry the same decision.");
    } finally {
      flight.current = null; setBusy(false);
    }
  }

  return <>
    <div className="approval-card">
      <div><h3>{item.name}</h3><p className="muted">{terms.quantity} {item.base_unit} requested</p></div>
      <div className="inline">
        <PayloadHash value={proposal.payload_hash} />
        <button className="primary" onClick={() => dialog.current?.showModal()}>Review proposal</button>
      </div>
    </div>
    <dialog ref={dialog} className="proposal-dialog panel" aria-labelledby="proposal-title"
      onCancel={event => { if (busy) event.preventDefault(); }}>
      <div className="section-line"><h2 id="proposal-title">Review RFQ proposal</h2>
        <button disabled={busy} onClick={() => dialog.current?.close()}>Close</button></div>
      <h3>{item.name}</h3>
      <dl className="proposal-terms">
        <dt>Quantity</dt><dd>{terms.quantity} {item.base_unit}</dd>
        <dt>Needed by</dt><dd><time dateTime={terms.needed_by}>{terms.needed_by}</time></dd>
        <dt>Unit budget, ex-GST</dt><dd>{terms.budget_unit_price == null ? "Unspecified" : `INR ${terms.budget_unit_price} / ${item.base_unit}`}</dd>
        <dt>Category</dt><dd>{item.category_code}</dd>
        {Object.entries(item.specs).map(([name, value]) => <div className="proposal-term" key={name}><dt>{name}</dt><dd>{value}</dd></div>)}
        <dt>Scoring weights</dt><dd>{Object.entries(terms.scoring_weights)
          .map(([name, value]) => name.replaceAll("_", " ") + " " + value).join(" · ")}</dd>
      </dl>
      <details><summary>Exact payload and SHA-256 hash</summary>
        <pre>{JSON.stringify(proposal.payload, null, 2)}</pre><code>{proposal.payload_hash}</code>
      </details>
      <p className="muted">{expired ? "The review period has expired." : `Approve by ${new Date(proposal.expires_at).toLocaleTimeString()}.`}</p>
      {problem && <p role="alert" className="problem">{problem}</p>}
      <div className="inline approval-actions">
        <PayloadHash value={proposal.payload_hash} />
        {expired && !attempt ? <button onClick={() => done("The proposal expired. Submit your request again.")}>Return to request</button> : <>
          <button className="primary" disabled={busy || attempt === "reject"} onClick={() => decide("approve")}>
            {attempt === "approve" ? (busy ? "Saving…" : "Retry approval") : "Approve and save draft"}</button>
          <button disabled={busy || attempt === "approve"} onClick={() => decide("reject")}>
            {attempt === "reject" ? (busy ? "Rejecting…" : "Retry rejection") : "Reject proposal"}</button>
        </>}
      </div>
    </dialog>
  </>;
}
