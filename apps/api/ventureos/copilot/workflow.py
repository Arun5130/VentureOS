"""A deterministic assistant turn and its explicit, single-use decision."""
from dataclasses import dataclass
from hashlib import sha256
import json
from time import monotonic
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel
from uuid6 import uuid7

from ventureos.copilot import intake, provider, tools


def digest(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return sha256(canonical).hexdigest()


def session(conn: Connection, actor: tools.Actor) -> dict:
    session_id = uuid7()
    conn.execute("INSERT INTO copilot_sessions (id, tenant_id, user_id) VALUES (%s,%s,%s)",
                 (session_id, actor.tenant_id, actor.user_id))
    return {"session_id": str(session_id)}


def message(conn, actor, session_id, role, payload):
    message_id = uuid7()
    conn.execute("""
        INSERT INTO copilot_messages (id, session_id, tenant_id, user_id, role, payload)
        VALUES (%s,%s,%s,%s,%s,%s)
    """, (message_id, session_id, actor.tenant_id, actor.user_id, role, Jsonb(payload)))
    return message_id


@dataclass
class Turn:
    conn: Connection
    actor: tools.Actor
    session_id: UUID
    message_id: UUID
    trace: str | None
    calls: int = 0

    def call[I: BaseModel, O: BaseModel](self, tool: tools.Tool[I, O], args: I) -> O:
        return self._invoke(tool, args, approved=False)

    def _invoke[I: BaseModel, O: BaseModel](self, tool: tools.Tool[I, O], args: I, *, approved: bool) -> O:
        started = monotonic()
        result = error = None
        status = "error"
        try:
            if tools.REGISTRY.get(tool.name) is not tool:
                raise tools.Refusal("UNKNOWN_TOOL")
            if self.calls >= 10:
                raise tools.Refusal("TOOL_LIMIT")
            self.calls += 1
            if tool.kind == "mutate" and not approved:
                raise tools.Refusal("APPROVAL_REQUIRED")
            with self.conn.transaction():
                result = tool.run(self.conn, self.actor, tool.arguments.model_validate(args))
            status = "success"
            return result
        except tools.Refusal as exc:
            error = exc.code
            status = "denied"
            raise
        finally:
            self.conn.execute("""
                INSERT INTO tool_calls (id, session_id, message_id, tenant_id, user_id, tool_name, tool_class,
                                        args, result, status, error, latency_ms, trace_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (uuid7(), self.session_id, self.message_id, self.actor.tenant_id, self.actor.user_id,
                  tool.name, tool.kind, Jsonb(args.model_dump(mode="json")),
                  Jsonb(result.model_dump(mode="json")) if result is not None else None,
                  status, error, int((monotonic() - started) * 1000), self.trace))


def require_session(conn: Connection, session_id: UUID) -> None:
    if conn.execute("SELECT 1 FROM copilot_sessions WHERE id = %s AND status = 'active'",
                    (session_id,)).fetchone() is None:
        raise tools.Refusal("SESSION_UNAVAILABLE")


def read_history(
    conn: Connection, session_id: UUID, *, before: UUID | None, limit: int,
) -> dict:
    # Both lookups run under the requesting actor's RLS context, including for closed sessions.
    if conn.execute("SELECT 1 FROM copilot_sessions WHERE id = %s", (session_id,)).fetchone() is None:
        raise tools.Refusal("SESSION_UNAVAILABLE")
    boundary = ""
    parameters: list = [session_id]
    if before is not None:
        anchor = conn.execute(
            "SELECT created_at FROM copilot_messages WHERE session_id = %s AND id = %s",
            (session_id, before),
        ).fetchone()
        if anchor is None:
            raise tools.Refusal("MESSAGE_CURSOR_UNAVAILABLE")
        boundary = "AND (created_at, id) < (%s, %s)"
        parameters.extend((anchor[0], before))

    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(f"""
            SELECT id, role, content, payload, created_at FROM copilot_messages
            WHERE session_id = %s {boundary}
            ORDER BY created_at DESC, id DESC
            LIMIT %s
        """, (*parameters, limit + 1)).fetchall()
    return {"messages": rows[:limit], "next_before": rows[limit - 1]["id"] if len(rows) > limit else None}


def start_turn(conn, actor, session_id, payload, trace) -> Turn:
    require_session(conn, session_id)
    return Turn(conn, actor, session_id, message(conn, actor, session_id, "user", payload), trace)


def _charge_stub_usage(conn: Connection, session_id: UUID, payload: dict) -> None:
    # Provider-free estimate. A model integration must account for its actual token usage.
    size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    units = (size + 3) // 4
    row = conn.execute("""
        UPDATE copilot_sessions
        SET tokens_used = tokens_used + %s
        WHERE id = %s AND status = 'active' AND token_budget - tokens_used >= %s
        RETURNING tokens_used
    """, (units, session_id, units)).fetchone()
    if row is None:
        raise tools.Refusal("COPILOT_BUDGET_EXHAUSTED")


def remaining_budget(conn: Connection, session_id: UUID) -> int:
    row = conn.execute("""
        SELECT token_budget - tokens_used FROM copilot_sessions WHERE id = %s AND status = 'active'
    """, (session_id,)).fetchone()
    if row is None:
        raise tools.Refusal("SESSION_UNAVAILABLE")
    return row[0]


def account_provider_usage(conn: Connection, session_id: UUID, units: int) -> None:
    # Reconcile the vendor total under the row lock even if a concurrent local turn spent capacity.
    available = conn.execute("""
        SELECT token_budget - tokens_used FROM copilot_sessions WHERE id = %s FOR UPDATE
    """, (session_id,)).fetchone()
    if available is None:
        raise tools.Refusal("SESSION_UNAVAILABLE")
    conn.execute("""
        UPDATE copilot_sessions SET tokens_used = tokens_used + %s WHERE id = %s
    """, (min(units, available[0]), session_id))
    if units > available[0]:
        raise tools.Refusal("COPILOT_BUDGET_EXHAUSTED")


def propose(conn, actor, session_id, terms, trace, *, interpretation: provider.Interpretation | None = None) -> dict:
    incoming = terms.model_dump(mode="json")
    if interpretation is None:
        _charge_stub_usage(conn, session_id, incoming)
    else:
        account_provider_usage(conn, session_id, interpretation.tokens_used)
    # The usage update serializes turns in this session through commit.
    turn = Turn(conn, actor, session_id, message(conn, actor, session_id, "user", incoming), trace)
    if isinstance(terms, intake.BuyerMessage):
        if interpretation is None:
            terms = turn.call(tools.EXTRACT, terms)
        else:
            terms = turn.call(tools.RESOLVE, tools.ExtractedRequest(result=interpretation.result))
        if isinstance(terms, intake.Clarification):
            response = terms.model_dump(mode="json")
            if interpretation is None:
                _charge_stub_usage(conn, session_id, response)
            message(conn, actor, session_id, "assistant", response)
            return response
    item = turn.call(tools.INVENTORY, tools.Lookup(buyer_item_id=terms.buyer_item_id))
    draft = turn.call(tools.PROPOSE, tools.ProposalInput(terms=terms, item=item))
    payload = draft.model_dump(mode="json")
    if interpretation is None:
        _charge_stub_usage(conn, session_id, payload)
    response = issue_approval(conn, actor, session_id, tools.SAVE.name, payload)
    message(conn, actor, session_id, "assistant", response)
    return response


def issue_approval(conn, actor, session_id, action, payload) -> dict:
    approval_id, payload_hash = uuid7(), digest(payload)
    expires_at, = conn.execute("""
        INSERT INTO action_approvals (id, session_id, user_id, tenant_id, action, payload, payload_hash)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING expires_at
    """, (approval_id, session_id, actor.user_id, actor.tenant_id, action,
          Jsonb(payload), payload_hash)).fetchone()
    return {"approval_id": str(approval_id), "payload": payload, "payload_hash": payload_hash,
            "expires_at": expires_at.isoformat()}


def check_expiry(conn, approval_id):
    if conn.execute("""
        UPDATE action_approvals SET status = 'expired'
        WHERE id = %s AND expires_at <= clock_timestamp() RETURNING id
    """, (approval_id,)).fetchone():
        raise tools.Refusal("APPROVAL_EXPIRED")


def lock_approval(conn, approval_id, expected_hash, *, action_name: str) -> tuple:
    row = conn.execute("""
        SELECT session_id, action, payload, payload_hash, status
        FROM action_approvals WHERE id = %s FOR UPDATE
    """, (approval_id,)).fetchone()
    if row is None:
        raise tools.Refusal("APPROVAL_UNAVAILABLE")
    session_id, action, payload, stored_hash, status = row
    if status == "expired":
        raise tools.Refusal("APPROVAL_EXPIRED")
    if status != "pending":
        raise tools.Refusal("APPROVAL_USED")
    check_expiry(conn, approval_id)
    if action != action_name or stored_hash != expected_hash or digest(payload) != stored_hash:
        raise tools.Refusal("APPROVAL_MISMATCH")
    return session_id, payload


def decide(conn, actor, approval_id, expected_hash, *, approve, key, trace) -> dict:
    session_id, payload = lock_approval(conn, approval_id, expected_hash, action_name=tools.SAVE.name)
    turn = start_turn(conn, actor, session_id, {"approval_id": str(approval_id),
                      "decision": "approve" if approve else "reject", "payload_hash": expected_hash}, trace)
    if not approve:
        conn.execute("UPDATE action_approvals SET status = 'rejected', idempotency_key = %s WHERE id = %s",
                     (key, approval_id))
        return {"status": "rejected"}

    draft = tools.Draft.model_validate(payload)
    try:
        current = turn.call(tools.INVENTORY, tools.Lookup(buyer_item_id=draft.terms.buyer_item_id))
        if current != draft.item:
            raise tools.Refusal("APPROVAL_STALE")
        # Inventory lookup holds the item lock through creation. Check time after waiting for it.
        check_expiry(conn, approval_id)
        result = turn._invoke(tools.SAVE, draft, approved=True)
    except tools.Refusal as exc:
        if exc.code in ("ITEM_NOT_FOUND", "APPROVAL_STALE"):
            conn.execute("UPDATE action_approvals SET status = 'rejected' WHERE id = %s", (approval_id,))
            raise tools.Refusal("APPROVAL_STALE") from exc
        raise
    conn.execute("""
        UPDATE action_approvals SET status = 'executed', approved_at = statement_timestamp(),
            executed_at = statement_timestamp(), idempotency_key = %s WHERE id = %s
    """, (key, approval_id))
    return result.model_dump(mode="json")
