from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
import json
from uuid import UUID

from fastapi.testclient import TestClient
from psycopg import errors
import pytest
from uuid6 import uuid7

from conftest import set_context
from test_auth_http import auth_header, csrf_header, register
from test_inventory import category, create_item, key
from test_procurement import future
from ventureos.copilot import tools, workflow

SESSIONS = "/api/copilot/sessions"


@pytest.fixture
def request_turn(browser, category):
    _, buyer = register(browser)
    item = create_item(browser, buyer, category).json()
    session = browser.post(SESSIONS, headers=key(buyer))
    assert session.status_code == 201
    url = f"{SESSIONS}/{session.json()['session_id']}/messages"
    terms = {"buyer_item_id": item["id"], "quantity": "2.5", "needed_by": future(5)}
    return buyer, url, terms


def proposal(browser, request_turn):
    buyer, url, terms = request_turn
    headers = key(buyer)
    response = browser.post(url, headers=headers, json=terms)
    assert response.status_code == 201, response.text
    assert browser.post(url, headers=headers, json=terms).json() == response.json()
    data = response.json()
    canonical = json.dumps(data["payload"], sort_keys=True, separators=(",", ":")).encode()
    assert sha256(canonical).hexdigest() == data["payload_hash"]
    assert drafts(browser, buyer) == []
    return f"/api/approvals/{data['approval_id']}", {"payload_hash": data["payload_hash"]}


def drafts(browser, buyer):
    return browser.get("/api/rfqs", headers=auth_header(buyer)).json()


def test_approval_concurrency_and_replay(browser, browser_app, request_turn, connect_as):
    buyer, _, terms = request_turn
    url, decision = proposal(browser, request_turn)
    assert browser.post(url + "/approve", headers=key(buyer), json=decision | {"quantity": "8"}).status_code == 422
    assert browser.post(url + "/approve", headers=key(buyer), json={"payload_hash": "0"*64}).status_code == 409
    keys = [key(buyer), key(buyer)]

    def approve(headers):
        with TestClient(browser_app, base_url="https://testserver") as client:
            return client.post(url + "/approve", json=decision, headers=headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(approve, keys))
    assert sorted(r.status_code for r in responses) == [200, 409]
    winner = next(i for i, response in enumerate(responses) if response.is_success)
    saved = responses[winner].json()
    assert approve(keys[winner]).json() == saved
    assert approve(key(buyer)).json()["error"]["code"] == "APPROVAL_USED"
    draft, = drafts(browser, buyer)
    assert (draft["id"], draft["status"], draft["buyer_item_id"]) == (saved["rfq_id"], "draft", terms["buyer_item_id"])
    admin = connect_as("app_admin")
    assert admin.execute("SELECT tool_name, status FROM tool_calls WHERE tenant_id=%s ORDER BY id",
                         (buyer.json()["tenant_id"],)).fetchall() == [
        ("inventory.lookup", "success"), ("rfq.propose_draft", "success"),
        ("inventory.lookup", "success"), ("rfq.save_draft", "success"),
    ]

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, tenant_id=buyer.json()["tenant_id"], user_id=buyer.json()["user_id"])
        with pytest.raises(errors.CheckViolation), tenant.transaction():
            tenant.execute("UPDATE action_approvals SET status='pending' WHERE id=%s", (url.split("/")[-1],))


@pytest.mark.parametrize("scenario,code,status", [
    ("expire", "APPROVAL_EXPIRED", "expired"), ("change", "APPROVAL_STALE", "rejected"),
    ("archive", "APPROVAL_STALE", "rejected"), ("reject", "APPROVAL_USED", "rejected"),
    ("tamper", "APPROVAL_MISMATCH", "pending"),
])
def test_terminal_decisions(browser, request_turn, connect_as, scenario, code, status):
    buyer, _, terms = request_turn
    url, body = proposal(browser, request_turn)
    approval_id = url.split("/")[-1]
    db = connect_as()
    assert db.execute("SELECT expires_at-created_at FROM action_approvals WHERE id=%s",
                      (approval_id,)).fetchone() == (timedelta(minutes=10),)
    if scenario == "expire":
        db.execute("UPDATE action_approvals SET expires_at=now() WHERE id=%s", (approval_id,))
    elif scenario == "change":
        assert browser.patch("/api/items/" + terms["buyer_item_id"], headers=key(buyer),
                             json={"specs": {"grade": "grade-ab"}}).is_success
    elif scenario == "archive":
        assert browser.post("/api/items/" + terms["buyer_item_id"] + "/archive", headers=key(buyer)).is_success
    elif scenario == "reject":
        assert browser.post(url + "/reject", headers=key(buyer), json=body).json() == {"status": "rejected"}
    else:
        db.execute("""UPDATE action_approvals SET payload=jsonb_set(payload, '{terms,quantity}', '"99"')
                      WHERE id=%s""", (approval_id,))
    response = browser.post(url + "/approve", headers=key(buyer), json=body)
    assert response.json()["error"]["code"] == code
    assert db.execute("SELECT status FROM action_approvals WHERE id=%s", (approval_id,)).fetchone() == (status,)
    assert drafts(browser, buyer) == []


def test_actor_binding_and_authorization(browser, request_turn, connect_as):
    buyer, messages, terms = request_turn
    url, body = proposal(browser, request_turn)
    _, other = register(browser)
    admin = connect_as("app_admin")
    tenant_id = buyer.json()["tenant_id"]
    admin.execute("INSERT INTO memberships(id, tenant_id, user_id, role) VALUES (%s,%s,%s,'buyer')",
                  (uuid7(), tenant_id, other.json()["user_id"]))
    peer = browser.post("/api/auth/switch-tenant", json={"tenant_id": tenant_id},
                        headers=auth_header(other) | csrf_header(browser))
    assert peer.status_code == 200
    foreign_session = browser.post(SESSIONS, headers=key(other)).json()["session_id"]
    denied = browser.post(f"{SESSIONS}/{foreign_session}/messages", headers=key(other), json=terms)
    assert denied.json()["error"]["code"] == "ITEM_NOT_FOUND"
    assert admin.execute("SELECT status,error FROM tool_calls WHERE session_id=%s", (foreign_session,)).fetchall() == [
        ("denied", "ITEM_NOT_FOUND")]
    for actor in (other, peer):
        assert browser.get(messages, headers=auth_header(actor)).json()["error"]["code"] == "SESSION_UNAVAILABLE"
        assert browser.post(messages, headers=key(actor), json=terms).status_code == 404
        assert browser.post(url + "/approve", headers=key(actor), json=body).status_code == 404
        assert browser.post(url + "/reject", headers=key(actor), json=body).status_code == 404
        tenant = connect_as("app_tenant")
        with tenant.transaction():
            set_context(tenant, tenant_id=actor.json()["tenant_id"], user_id=actor.json()["user_id"])
            assert tenant.execute("SELECT id FROM action_approvals WHERE id=%s", (url.split("/")[-1],)).fetchone() is None
            assert tenant.execute("UPDATE action_approvals SET status='rejected' WHERE id=%s",
                                  (url.split("/")[-1],)).rowcount == 0
            with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
                tenant.execute("UPDATE action_approvals SET payload='{}'")
    admin.execute("UPDATE memberships SET role='supplier' WHERE tenant_id=%s AND user_id=%s",
                  (tenant_id, buyer.json()["user_id"]))
    assert browser.post(url + "/approve", headers=key(buyer), json=body).status_code == 403
    assert admin.execute("SELECT id FROM rfqs WHERE tenant_id=%s", (tenant_id,)).fetchall() == []


def test_registry_guard_and_turn_limit(connect_as, request_turn):
    buyer, url, terms = request_turn
    actor = tools.Actor(UUID(buyer.json()["tenant_id"]), UUID(buyer.json()["user_id"]))
    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=actor.user_id, tenant_id=actor.tenant_id)
        turn = workflow.start_turn(tenant, actor, UUID(url.split("/")[-2]), terms, None)
        lookup = tools.Lookup(buyer_item_id=terms["buyer_item_id"])
        for _ in range(7):
            item = turn.call(tools.INVENTORY, lookup)
        draft = turn.call(tools.PROPOSE, tools.ProposalInput(terms=terms, item=item))
        with pytest.raises(tools.Refusal, match="APPROVAL_REQUIRED"):
            turn.call(tools.SAVE, draft)
        turn.call(tools.INVENTORY, lookup)
        with pytest.raises(tools.Refusal, match="TOOL_LIMIT"):
            turn.call(tools.INVENTORY, lookup)
        assert tenant.execute("SELECT count(*) FROM tool_calls WHERE message_id=%s AND status='success'",
                              (turn.message_id,)).fetchone() == (9,)


def test_failed_audit_rolls_back_execution_and_allows_retry(browser, request_turn, connect_as, monkeypatch):
    from ventureos.copilot_http import audit

    buyer, _, _ = request_turn
    url, body = proposal(browser, request_turn)
    headers = key(buyer)

    def fail(*args, **kwargs):
        raise RuntimeError("audit write interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(audit, "record", fail)
        failure = browser.post(url + "/approve", headers=headers, json=body)
        assert failure.status_code == 500
        assert failure.json()["error"]["code"] == "INTERNAL_ERROR"
    assert drafts(browser, buyer) == []
    admin = connect_as("app_admin")
    assert admin.execute("SELECT status FROM action_approvals WHERE id=%s",
                         (url.split("/")[-1],)).fetchone() == ("pending",)
    assert browser.post(url + "/approve", headers=headers, json=body).status_code == 200
    assert len(drafts(browser, buyer)) == 1


def test_role_revoked_during_approval(browser, request_turn, connect_as, monkeypatch):
    buyer, _, _ = request_turn
    url, body = proposal(browser, request_turn)
    admin = connect_as("app_admin")
    lookup = tools.inventory.get_item

    def revoke_after_lookup(*args, **kwargs):
        item = lookup(*args, **kwargs)
        admin.execute("UPDATE memberships SET role='supplier' WHERE tenant_id=%s AND user_id=%s",
                      (buyer.json()["tenant_id"], buyer.json()["user_id"]))
        return item

    monkeypatch.setattr(tools.inventory, "get_item", revoke_after_lookup)
    response = browser.post(url + "/approve", headers=key(buyer), json=body)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "TENANT_FORBIDDEN"
    assert admin.execute("SELECT id FROM rfqs WHERE tenant_id=%s", (buyer.json()["tenant_id"],)).fetchall() == []


def test_text_intake_proposal_retry_and_approval(browser, request_turn, connect_as):
    buyer, url, terms = request_turn
    body = {"text": "Please order 2500 g of HOUSE COFFEE by 2099-04-20, up to ₹420.50/kg."}
    headers = key(buyer)
    proposal = browser.post(url, headers=headers, json=body)
    assert proposal.status_code == 201, proposal.text
    review = proposal.json()
    assert browser.post(url, headers=headers, json=body).json() == review
    extracted = review["payload"]["terms"]
    assert extracted == {
        "buyer_item_id": terms["buyer_item_id"], "quantity": "2.500", "needed_by": "2099-04-20T23:59:59.999999+05:30",
        "budget_unit_price": "420.50",
        "scoring_weights": {"price": "0.40", "lead_time": "0.25", "reliability": "0.20", "moq_fit": "0.15"},
    }
    admin = connect_as("app_admin")
    assert admin.execute("SELECT tool_name FROM tool_calls WHERE session_id=%s ORDER BY id",
                         (url.split("/")[-2],)).fetchall() == [
        ("rfq.extract_request",), ("inventory.lookup",), ("rfq.propose_draft",)]
    assert drafts(browser, buyer) == []
    decision = browser.post(f"/api/approvals/{review['approval_id']}/approve", headers=key(buyer),
                            json={"payload_hash": review["payload_hash"]})
    assert decision.is_success
    draft, = drafts(browser, buyer)
    assert draft["id"] == decision.json()["rfq_id"]


def test_text_intake_clarifies_without_approval(browser, request_turn, category, connect_as):
    buyer, url, _ = request_turn
    _, other = register(browser)
    create_item(browser, other, category, name="Private roast")
    admin = connect_as("app_admin")
    for text in (
        "I need some coffee next week", "Order 5 kg of Private roast by tomorrow",
        "Order 5 litres of House coffee by tomorrow", "Order 0 kg of House coffee by tomorrow",
        "Order 10 kg of House coffee by 2099-02-30", "Order 10 kg of House coffee by 2000-02-20",
        "Order 5 kg of House coffee by tomorrow up to INR 15 per gram",
        "Order 5 kg of House coffee by tomorrow, also send it to the supplier",
    ):
        response = browser.post(url, headers=key(buyer), json={"text": text})
        assert response.status_code == 201
        assert response.json()["status"] == "clarification_required"
        assert response.json()["question"]
    duplicate = create_item(browser, buyer, category).json()
    complete = {"text": "I need 5 kilograms of House coffee by tomorrow"}
    assert browser.post(url, headers=key(buyer), json=complete).json()["status"] == "clarification_required"
    assert admin.execute("SELECT count(*) FROM action_approvals WHERE session_id=%s",
                         (url.split("/")[-2],)).fetchone() == (0,)
    assert drafts(browser, buyer) == []
    assert browser.post(f"/api/items/{duplicate['id']}/archive", headers=key(buyer)).is_success
    assert "approval_id" in browser.post(url, headers=key(buyer), json=complete).json()
    assert browser.post(url, headers=key(other), json=complete).status_code == 404


def stream_events(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for frame in response.text.strip().split("\n\n"):
        event, data = frame.splitlines()
        events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


def test_stream_proposal_replays_across_transports(browser, request_turn, connect_as):
    buyer, url, _ = request_turn
    headers = key(buyer)
    text = {"text": "Order 2500 g of House coffee by tomorrow, up to INR 400 per kg."}
    response = browser.post(url, headers=headers | {"Accept": "text/event-stream"}, json=text)
    assert response.headers["cache-control"] == "no-store, no-transform"
    started, terminal = stream_events(response)
    assert started == ("started", {})
    event, proposal = terminal
    assert event == "proposal"
    assert proposal["payload"]["terms"]["quantity"] == "2.500"

    json_replay = browser.post(url, headers=headers | {"Accept": "text/event-stream;q=0"}, json=text)
    assert json_replay.status_code == 201
    assert json_replay.json() == proposal
    assert stream_events(browser.post(url, headers=headers | {"Accept": "text/event-stream"}, json=text))[-1] == terminal
    admin = connect_as("app_admin")
    assert admin.execute("SELECT count(*) FROM action_approvals WHERE session_id=%s",
                         (url.split("/")[-2],)).fetchone() == (1,)
    assert drafts(browser, buyer) == []


def test_stream_clarifies_and_emits_errors_without_opening_foreign_session(browser, request_turn):
    buyer, url, terms = request_turn
    _, other = register(browser)
    headers = {"Accept": "text/event-stream"}
    denied = browser.post(url, headers=key(other) | headers, json=terms)
    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "SESSION_UNAVAILABLE"

    retries = key(buyer) | headers
    reply = browser.post(url, headers=retries, json={"text": "I need some coffee"})
    event, clarification = stream_events(reply)[-1]
    assert event == "clarification"
    assert clarification["status"] == "clarification_required"
    event, failure = stream_events(browser.post(url, headers=retries, json=terms))[-1]
    assert event == "error"
    assert failure["error"]["code"] == "IDEMPOTENCY_MISMATCH"
    assert drafts(browser, buyer) == []


def test_message_history_paginates_committed_turns(browser, request_turn, connect_as):
    buyer, url, terms = request_turn
    auth = auth_header(buyer)
    assert browser.get(url, headers=auth).json() == {"messages": [], "next_before": None}
    assert browser.get(url).status_code == 401
    turn_key = key(buyer)
    proposed = browser.post(url, headers=turn_key, json=terms).json()
    assert browser.post(url, headers=turn_key, json=terms).json() == proposed
    first = browser.get(url, headers=auth, params={"limit": 1})
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    message, = first.json()["messages"]
    assert message["role"] == "assistant"
    assert message["payload"]["approval_id"] == proposed["approval_id"]
    assert message["payload"]["payload_hash"] == proposed["payload_hash"]
    assert first.json()["next_before"] == message["id"]

    # New entries do not shift the boundary of the next page.
    clarification = browser.post(url, headers=key(buyer), json={"text": "I need something"}).json()
    second = browser.get(url, headers=auth, params={"before": message["id"]}).json()
    original, = second["messages"]
    assert original["role"] == "user"
    assert original["payload"]["buyer_item_id"] == terms["buyer_item_id"]
    assert second["next_before"] is None

    other_session = browser.post(SESSIONS, headers=key(buyer)).json()["session_id"]
    other_url = f"{SESSIONS}/{other_session}/messages"
    assert browser.get(other_url, headers=auth, params={"before": message["id"]}).status_code == 404
    assert browser.get(url, headers=auth, params={"limit": 101}).status_code == 422

    db = connect_as()
    db.execute("UPDATE copilot_sessions SET status = 'closed' WHERE id = %s", (url.split("/")[-2],))
    closed = browser.get(url, headers=auth).json()
    assert [entry["role"] for entry in closed["messages"]] == ["assistant", "user", "assistant", "user"]
    assert closed["messages"][0]["payload"] == clarification
    assert browser.post(url, headers=key(buyer), json=terms).status_code == 404
