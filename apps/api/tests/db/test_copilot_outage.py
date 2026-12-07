"""Exercise both Copilot transports with a failing text intake boundary."""

import pytest

from test_auth_http import auth_header
from test_copilot import drafts, request_turn, stream_events
from test_inventory import category, key
from ventureos.copilot import intake

REQUEST = {"text": "Order 2.5 kg of House coffee by 2090-06-01"}
FAILURE_DETAIL = "synthetic backend error"


@pytest.mark.parametrize("failure", [TimeoutError, intake.IntakeUnavailable], ids=["timeout", "upstream_error"])
def test_intake_outage_preserves_approval_and_manual_workflow(browser, request_turn, connect_as, monkeypatch, failure):
    buyer, url, manual_terms = request_turn
    session_id = url.split("/")[-2]
    proposal_key = key(buyer)
    saved = browser.post(url, headers=proposal_key, json=REQUEST).raise_for_status().json()
    failed_key = key(buyer)
    auth = auth_header(buyer)
    db = connect_as()

    def session_state():
        return db.execute("""
            SELECT tokens_used,
                   (SELECT count(*) FROM copilot_messages WHERE session_id = s.id),
                   (SELECT count(*) FROM tool_calls WHERE session_id = s.id),
                   (SELECT count(*) FROM action_approvals WHERE session_id = s.id)
            FROM copilot_sessions AS s WHERE id = %s
        """, (session_id,)).fetchone()

    before = session_state()

    def intake_offline(_text):
        raise failure(FAILURE_DETAIL)

    with monkeypatch.context() as patched:
        patched.setattr(intake, "parse", intake_offline)
        failed = browser.post(url, headers=failed_key, json=REQUEST)
        assert failed.status_code == 503
        assert failed.json()["error"]["code"] == "COPILOT_INTAKE_UNAVAILABLE"
        assert "manual RFQ form" in failed.json()["error"]["message"]
        assert FAILURE_DETAIL not in failed.text
        streamed = browser.post(url, headers=failed_key | {"Accept": "text/event-stream"}, json=REQUEST)
        started, (event, payload) = stream_events(streamed)
        assert started == ("started", {})
        assert event == "error"
        assert payload["error"]["code"] == "COPILOT_INTAKE_UNAVAILABLE"
        assert payload["error"]["trace_id"] == streamed.headers["x-trace-id"]
        assert FAILURE_DETAIL not in streamed.text

        assert session_state() == before
        assert drafts(browser, buyer) == []
        assert browser.post(url, headers=proposal_key, json=REQUEST).json() == saved
        history = browser.get(url, headers=auth).raise_for_status().json()["messages"]
        assert [entry["role"] for entry in history] == ["assistant", "user"]

        manual = browser.post("/api/rfqs", headers=key(buyer), json=manual_terms).raise_for_status().json()
        approved = browser.post(f"/api/approvals/{saved['approval_id']}/approve", headers=key(buyer),
                                json={"payload_hash": saved["payload_hash"]}).raise_for_status().json()
        assert {row["id"] for row in drafts(browser, buyer)} == {manual["id"], approved["rfq_id"]}

    recovered = browser.post(url, headers=failed_key, json=REQUEST).raise_for_status().json()
    assert recovered["approval_id"] != saved["approval_id"]
    assert recovered["payload"] == saved["payload"]
    assert browser.post(url, headers=failed_key, json=REQUEST).json() == recovered
    assert {row["id"] for row in drafts(browser, buyer)} == {manual["id"], approved["rfq_id"]}
