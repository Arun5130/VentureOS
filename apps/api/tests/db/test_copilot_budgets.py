from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json

from fastapi.testclient import TestClient
from psycopg import errors
import pytest

from conftest import mount_api, set_context
from test_auth_http import auth_header, csrf_header, register
from test_copilot import SESSIONS, drafts, request_turn, stream_events
from test_inventory import category, key
from ventureos.main import create_app
from ventureos.platform.rate_limit import Limit


def test_session_budget_serializes_concurrent_turns_and_replays_once(browser, browser_app, request_turn, connect_as):
    buyer, url, terms = request_turn
    session_id = url.split("/")[-2]
    db = connect_as()
    assert db.execute("SELECT token_budget, tokens_used FROM copilot_sessions WHERE id = %s",
                      (session_id,)).fetchone() == (20000, 0)

    original_key = key(buyer)
    proposal = browser.post(url, headers=original_key, json=terms).raise_for_status().json()
    (usage,) = db.execute("SELECT tokens_used FROM copilot_sessions WHERE id = %s", (session_id,)).fetchone()
    assert usage > 0
    db.execute("UPDATE copilot_sessions SET token_budget = %s WHERE id = %s", (usage * 2, session_id))

    def send(_):
        with TestClient(browser_app, base_url="https://testserver") as client:
            return client.post(url, headers=key(buyer), json=terms)

    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(send, range(6)))
    assert sorted(reply.status_code for reply in responses) == [201, 409, 409, 409, 409, 409]
    for reply in responses:
        if reply.status_code == 409:
            assert reply.json()["error"]["code"] == "COPILOT_BUDGET_EXHAUSTED"
    assert browser.post(url, headers=original_key, json=terms).json() == proposal
    assert db.execute("SELECT tokens_used FROM copilot_sessions WHERE id = %s", (session_id,)).fetchone() == (usage * 2,)
    assert db.execute("SELECT count(*) FROM copilot_messages WHERE session_id = %s", (session_id,)).fetchone() == (4,)
    assert db.execute("SELECT count(*) FROM action_approvals WHERE session_id = %s", (session_id,)).fetchone() == (2,)

    approved = browser.post(f"/api/approvals/{proposal['approval_id']}/approve", headers=key(buyer),
                            json={"payload_hash": proposal["payload_hash"]})
    assert approved.status_code == 200

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=buyer.json()["user_id"], tenant_id=buyer.json()["tenant_id"])
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute("UPDATE copilot_sessions SET token_budget = 1000000 WHERE id = %s", (session_id,))


def test_session_budget_stops_oversized_output_and_preserves_tool_audit(browser, request_turn, connect_as):
    buyer, url, _ = request_turn
    session_id = url.split("/")[-2]
    body = {"text": "Order 1 kg of House coffee by tomorrow"}
    size = len(json.dumps(body, separators=(",", ":")).encode())
    input_units = (size + 3) // 4
    db = connect_as()
    db.execute("UPDATE copilot_sessions SET token_budget = %s WHERE id = %s", (input_units * 2, session_id))

    headers = key(buyer)
    streamed = browser.post(url, headers=headers | {"Accept": "text/event-stream"}, json=body)
    started, (event, data) = stream_events(streamed)
    assert started == ("started", {})
    assert event == "error"
    assert data["error"]["code"] == "COPILOT_BUDGET_EXHAUSTED"
    retry = browser.post(url, headers=headers, json=body)
    assert retry.status_code == 409
    assert retry.json()["error"]["code"] == "COPILOT_BUDGET_EXHAUSTED"
    assert db.execute("SELECT tokens_used FROM copilot_sessions WHERE id=%s", (session_id,)).fetchone() == (input_units,)
    assert db.execute("SELECT count(*) FROM tool_calls WHERE session_id=%s", (session_id,)).fetchone() == (3,)
    assert db.execute("SELECT role FROM copilot_messages WHERE session_id=%s", (session_id,)).fetchall() == [("user",)]
    assert db.execute("SELECT 1 FROM action_approvals WHERE session_id=%s", (session_id,)).fetchone() is None
    assert drafts(browser, buyer) == []


def test_copilot_limits_are_shared_across_sessions_and_instances(browser, api_app, browser_settings, request_turn, connect_as):
    buyer, url, terms = request_turn
    limits = {"session": Limit(2, 60), "message": Limit(1, 60)}
    api_app.state.copilot_rate_limits = limits
    second_app = create_app(browser_settings)
    second_app.state.copilot_rate_limits = limits

    with TestClient(mount_api(second_app), base_url="https://testserver") as second:
        session_key = key(buyer)
        opened = browser.post(SESSIONS, headers=session_key).raise_for_status().json()
        second_url = f"{SESSIONS}/{opened['session_id']}/messages"
        assert second.post(SESSIONS, headers=session_key).json() == opened
        assert second.post(SESSIONS, headers=key(buyer)).status_code == 429

        message_key = key(buyer)
        proposal = browser.post(url, headers=message_key, json=terms).raise_for_status().json()
        limited = second.post(second_url, headers=key(buyer), json=terms)
        assert limited.status_code == 429
        assert 1 <= int(limited.headers["Retry-After"]) <= 60
        error_event = stream_events(second.post(
            second_url, headers=key(buyer) | {"Accept": "text/event-stream"}, json=terms,
        ))[-1]
        assert error_event[0] == "error"
        assert error_event[1]["error"]["code"] == "RATE_LIMITED"
        assert 1 <= error_event[1]["error"]["details"]["retry_after"] <= 60
        assert second.post(url, headers=message_key, json=terms).json() == proposal
        assert second.get(second_url, headers=auth_header(buyer)).json()["messages"] == []

        _, other = register(second)
        db = connect_as()
        db.execute("INSERT INTO memberships(id, tenant_id, user_id, role) VALUES (gen_random_uuid(),%s,%s,'buyer')",
                   (buyer.json()["tenant_id"], other.json()["user_id"]))
        # Account-keyed buckets do not share an allowance with another buyer on the same client IP.
        peer = second.post("/api/auth/switch-tenant", headers=auth_header(other) | csrf_header(second),
                           json={"tenant_id": buyer.json()["tenant_id"]}).raise_for_status()
        assert second.post(SESSIONS, headers=key(peer)).status_code == 201


def test_copilot_redis_outage_preserves_review_replay_and_manual_rfqs(browser, browser_settings, request_turn, tmp_path):
    buyer, url, terms = request_turn
    message_key = key(buyer)
    proposal = browser.post(url, headers=message_key, json=terms).raise_for_status().json()
    settings = replace(browser_settings, redis_url=f"unix://{tmp_path}/missing.sock")
    with TestClient(mount_api(create_app(settings)), base_url="https://testserver") as offline:
        assert offline.post(SESSIONS, headers=key(buyer)).status_code == 503
        denied = offline.post(url, headers=key(buyer), json=terms)
        assert denied.status_code == 503
        assert denied.json()["error"]["code"] == "RATE_LIMIT_UNAVAILABLE"
        assert offline.post(url, headers=message_key, json=terms).json() == proposal
        assert offline.get(url, headers=auth_header(buyer)).status_code == 200
        assert offline.post(f"/api/approvals/{proposal['approval_id']}/approve", headers=key(buyer),
                            json={"payload_hash": proposal["payload_hash"]}).status_code == 200
        assert offline.post("/api/rfqs", headers=key(buyer), json=terms).status_code == 201
