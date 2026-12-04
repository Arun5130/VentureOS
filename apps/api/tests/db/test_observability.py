import json
import logging
from uuid import UUID

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from uuid6 import uuid7

from conftest import mount_api
from test_auth_http import AUTH
from ventureos.main import create_app


def test_http_trace_reaches_response_logs_and_metrics(browser, caplog):
    trace = str(uuid7())
    private = "private-password-example"
    caplog.set_level(logging.INFO, logger="ventureos.platform.http_observability")
    response = browser.post(
        f"{AUTH}/login", headers={"X-Trace-Id": trace},
        json={"email": "unknown@example.com", "password": private},
    )
    assert response.status_code == 401
    assert response.headers["x-trace-id"] == trace
    assert response.json()["error"]["trace_id"] == trace

    unmatched_path = f"/api/no-route-{uuid7()}"
    missing = browser.get(unmatched_path)
    assert missing.status_code == 404
    UUID(missing.headers["x-trace-id"])

    entries = [json.loads(record.message) for record in caplog.records if record.name.endswith(".http_observability")]
    assert any(entry["route"] == "/auth/login" and entry["trace_id"] == trace and entry["status"] == 401 for entry in entries)
    assert any(entry["route"] == "<unmatched>" and entry["status"] == 404 for entry in entries)
    assert private not in caplog.text
    assert unmatched_path not in caplog.text

    scrape = browser.get("/api/metrics")
    assert scrape.status_code == 200
    assert "text/plain" in scrape.headers["content-type"]
    samples = [sample for family in text_string_to_metric_families(scrape.text) for sample in family.samples]
    assert any(
        sample.name == "ventureos_http_requests_total"
        and sample.labels == {"method": "POST", "route": "/auth/login", "status": "401"}
        and sample.value == 1
        for sample in samples
    )
    assert any(sample.name == "ventureos_http_request_duration_seconds_bucket" for sample in samples)
    assert private not in scrape.text and trace not in scrape.text and unmatched_path not in scrape.text


def test_unhandled_error_keeps_trace_and_omits_exception_details(browser_settings, caplog):
    app = create_app(browser_settings)
    private = "sensitive provider failure details"

    @app.get("/test/failure")
    async def fail():
        raise ValueError(private)

    caplog.set_level(logging.ERROR, logger="ventureos.platform.http_observability")
    with TestClient(mount_api(app), base_url="https://testserver") as client:
        response = client.get("/api/test/failure", headers={"X-Trace-Id": "invalid-trace-value"})
    assert response.status_code == 500
    trace = response.headers["x-trace-id"]
    UUID(trace)
    assert response.json()["error"]["trace_id"] == trace
    assert private not in response.text and private not in caplog.text
    assert "ValueError" in caplog.text
