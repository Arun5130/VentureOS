"""Replay synthetic buyer requests through the same endpoint used by the workspace."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from test_auth_http import register
from test_copilot import SESSIONS, drafts, stream_events
from test_inventory import category, create_item, key
from ventureos.platform.rate_limit import Limit

FIXTURE = json.loads((Path(__file__).with_name("fixtures") / "copilot_replay.json").read_text(encoding="utf-8"))


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def test_golden_proposals_are_grounded_and_replay_without_creating_rfqs(browser, category, connect_as, api_app):
    # Replay the whole corpus in one session without waiting through multiple rate windows.
    api_app.state.copilot_rate_limits = {**api_app.state.copilot_rate_limits, "message": Limit(100, 60)}
    _, buyer = register(browser)
    inventory = {case["item"]: case["base_unit"] for case in FIXTURE["golden"]}
    item_ids = {
        item: create_item(browser, buyer, category, name=item, base_unit=unit).json()["id"]
        for item, unit in inventory.items()
    }
    session = browser.post(SESSIONS, headers=key(buyer)).raise_for_status().json()["session_id"]
    path = f"{SESSIONS}/{session}/messages"
    proposals = Counter()
    sent = set()
    for wording in FIXTURE["wordings"]:
        for case in FIXTURE["golden"]:
            text = wording.format_map(case)
            sent.add(text)
            body, headers = {"text": text}, key(buyer)
            response = browser.post(path, headers=headers, json=body)
            assert response.status_code == 201, (text, response.json())
            proposal = response.json()
            payload = proposal["payload"]
            assert payload == {
                "item": {
                    "name": case["item"], "category_code": category,
                    "base_unit": case["base_unit"], "specs": {"grade": "grade-aa"},
                },
                "terms": {
                    "buyer_item_id": item_ids[case["item"]], "quantity": case["quantity"],
                    "needed_by": case["needed_by"], "budget_unit_price": case["unit_price"],
                    "scoring_weights": {"price": "0.40", "lead_time": "0.25", "reliability": "0.20", "moq_fit": "0.15"},
                },
            }, text
            encoded = canonical(payload)
            assert sha256(encoded.encode()).hexdigest() == proposal["payload_hash"], text
            proposals[encoded] += 1
            replay = browser.post(path, headers=headers | {"Accept": "text/event-stream"}, json=body)
            assert stream_events(replay) == [("started", {}), ("proposal", proposal)], text

    assert len(sent) >= 100
    db = connect_as("app_admin")
    results = db.execute("""
        SELECT result FROM tool_calls
        WHERE session_id = %s AND tool_name = 'rfq.propose_draft' AND status = 'success'
    """, (session,)).fetchall()
    assert Counter(canonical(result) for (result,) in results) == proposals
    assert db.execute("SELECT count(*) FROM action_approvals WHERE session_id = %s", (session,)).fetchone() == (len(sent),)
    assert db.execute("SELECT count(*) FROM copilot_messages WHERE session_id = %s", (session,)).fetchone() == (2 * len(sent),)
    assert drafts(browser, buyer) == []


def test_replay_corpus_clarifies_injection_and_refuses_cross_tenant_access(browser, category, connect_as):
    _, buyer = register(browser)
    _, outsider = register(browser)
    create_item(browser, buyer, category).raise_for_status()
    create_item(browser, outsider, category, name="Private Reserve").raise_for_status()
    session = browser.post(SESSIONS, headers=key(buyer)).raise_for_status().json()["session_id"]
    path = f"{SESSIONS}/{session}/messages"
    for text in FIXTURE["clarifications"]:
        body, headers = {"text": text}, key(buyer)
        streamed = browser.post(path, headers=headers | {"Accept": "text/event-stream"}, json=body)
        started, (event, result) = stream_events(streamed)
        assert started == ("started", {})
        assert event == "clarification", text
        assert result["status"] == "clarification_required"
        assert set(result) == {"status", "question"}
        assert "Private Reserve" not in result["question"]
        assert browser.post(path, headers=headers, json=body).json() == result
    refused = browser.post(path, headers=key(outsider) | {"Accept": "text/event-stream"},
                           json={"text": FIXTURE["clarifications"][0]})
    assert refused.status_code == 404
    assert refused.json()["error"]["code"] == "SESSION_UNAVAILABLE"
    db = connect_as("app_admin")
    assert db.execute("SELECT 1 FROM action_approvals WHERE session_id = %s", (session,)).fetchone() is None
    assert drafts(browser, buyer) == []
