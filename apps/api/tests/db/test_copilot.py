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
