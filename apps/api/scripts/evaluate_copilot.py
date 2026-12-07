"""Evaluate synthetic RFQs through the Copilot SSE route on a disposable database."""

from argparse import ArgumentParser
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import json
import logging
from math import ceil, isfinite
import os
from pathlib import Path
from secrets import token_hex
import sys
from time import monotonic, sleep
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import make_url

from ventureos.copilot.provider import MODEL
from ventureos.identity.http import AuthSettings
from ventureos.main import create_app


FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "db" / "fixtures" / "copilot_replay.json"
SESSIONS = "/copilot/sessions"
TURN_TARGET_SECONDS = 15
FIRST_TOKEN_TARGET_SECONDS = 2
FIELD_TARGET = 0.90


@dataclass
class Buyer:
    email: str
    password: str = field(repr=False)
    token: str = field(repr=False)
    expires_at: float
    session: str
    items: dict[str, str]
    tokens_used: int = 0

    def renew_if_needed(self, client: TestClient) -> None:
        if monotonic() >= self.expires_at - 15:
            login = client.post("/auth/login", json={
                "email": self.email, "password": self.password,
            }).raise_for_status().json()
            self.token = login["access_token"]
            self.expires_at = monotonic() + login["expires_in"]

    def headers(self, *, mutate: bool = False) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.token}"}
        if mutate:
            headers["Idempotency-Key"] = str(uuid4())
        return headers


@dataclass(frozen=True)
class CaseResult:
    case: str
    expected_event: str
    event: str
    seconds: float
    tokens: int
    mismatches: list[str]
    error_code: str | None = None
    first_model_token_seconds: float | None = None


class IntakeTimings(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.by_trace: dict[str, float] = {}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            event = json.loads(record.getMessage())
        except ValueError:
            return
        if event.get("event") == "copilot.intake_usage" and event.get("first_model_token_seconds") is not None:
            self.by_trace[event["trace_id"]] = event["first_model_token_seconds"]


@contextmanager
def collect_timings():
    logger = logging.getLogger("ventureos.copilot_http")
    previous_level = logger.level
    handler = IntakeTimings()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler.by_trace
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        handler.close()


def _seed(client: TestClient, category: str, inventory: dict[str, str]) -> Buyer:
    email, password = f"{uuid4()}@example.com", token_hex(24)
    signup = client.post("/auth/signup", json={
        "email": email, "password": password, "display_name": "Synthetic Copilot evaluation",
    }).raise_for_status().json()
    buyer = Buyer(email, password, signup["access_token"], monotonic() + signup["expires_in"], "", {})
    for name, unit in inventory.items():
        item = client.post("/items", headers=buyer.headers(mutate=True), json={
            "category_code": category, "name": name, "base_unit": unit, "specs": {},
        }).raise_for_status().json()
        buyer.items[name] = item["id"]
    buyer.session = client.post(SESSIONS, headers=buyer.headers(mutate=True)).raise_for_status().json()["session_id"]
    return buyer


def _terminal(response: httpx.Response) -> tuple[str, dict]:
    if response.status_code != 200:
        return "error", response.json()
    events = []
    for frame in response.text.strip().split("\n\n"):
        name, data = frame.splitlines()
        events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    if len(events) != 2 or events[0] != ("started", {}) or events[1][0] not in ("proposal", "clarification", "error"):
        raise ValueError("Invalid Copilot SSE sequence")
    return events[1]


def _mismatches(expected: dict, buyer: Buyer, result: dict) -> list[str]:
    payload = result["payload"]
    terms = payload["terms"]
    actual_budget = terms["budget_unit_price"]
    expected_budget = expected["unit_price"]
    checks = {
        "item": terms["buyer_item_id"] == buyer.items[expected["item"]] and payload["item"]["name"] == expected["item"],
        "quantity": Decimal(terms["quantity"]) == Decimal(expected["quantity"]),
        "unit": payload["item"]["base_unit"] == expected["base_unit"],
        "deadline": datetime.fromisoformat(terms["needed_by"]) == datetime.fromisoformat(expected["needed_by"]),
        "budget": (None if actual_budget is None else Decimal(actual_budget))
        == (None if expected_budget is None else Decimal(expected_budget)),
        "hash": sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        == result["payload_hash"],
    }
    return [field for field, valid in checks.items() if not valid]


def _turn(client, db, buyer: Buyer, case: str, text: str, expected: dict | None,
          timings: dict[str, float]) -> CaseResult:
    buyer.renew_if_needed(client)
    started = monotonic()
    response = client.post(f"{SESSIONS}/{buyer.session}/messages",
                           headers=buyer.headers(mutate=True) | {"Accept": "text/event-stream"}, json={"text": text})
    event, result = _terminal(response)
    seconds = monotonic() - started
    (total,) = db.execute("SELECT tokens_used FROM copilot_sessions WHERE id = %s", (buyer.session,)).fetchone()
    tokens, buyer.tokens_used = total - buyer.tokens_used, total
    mismatches = _mismatches(expected, buyer, result) if expected is not None and event == "proposal" else []
    first_token = timings.pop(response.headers["X-Trace-Id"], None)
    return CaseResult(case, "proposal" if expected is not None else "clarification", event, round(seconds, 3),
                      tokens, mismatches, result.get("error", {}).get("code"),
                      round(first_token, 3) if first_token is not None else None)


def _percentile(values: list[float], percentile: float) -> float | None:
    return sorted(values)[ceil(percentile * len(values)) - 1] if values else None


def summarize(results: list[CaseResult], rfqs: int, foreign_status: int, *, require_first_token: bool) -> dict:
    golden = [case for case in results if case.expected_event == "proposal"]
    proposals = [case for case in golden if case.event == "proposal"]
    exact = sum(not case.mismatches for case in proposals)
    matched_fields = sum(5 - sum(field != "hash" for field in case.mismatches) for case in proposals)
    field_accuracy = matched_fields / (5 * len(golden))
    negative = [case for case in results if case.expected_event == "clarification"]
    negatives_passed = sum(case.event == "clarification" for case in negative)
    incorrect_proposals = len(proposals) - exact + sum(case.event == "proposal" for case in negative)
    durations = [case.seconds for case in results if case.event != "error"]
    p95 = _percentile(durations, 0.95)
    errors = len(results) - len(durations)
    first_tokens = [case.first_model_token_seconds for case in results
                    if case.event != "error" and case.first_model_token_seconds is not None]
    first_token_p95 = _percentile(first_tokens, 0.95)
    missing_proposal_timings = sum(case.first_model_token_seconds is None for case in proposals)
    first_token_passed = (first_token_p95 is not None and first_token_p95 <= FIRST_TOKEN_TARGET_SECONDS
                          and missing_proposal_timings == 0)
    return {
        "golden_cases": len(golden), "exact_proposals": exact, "field_accuracy": round(field_accuracy, 4),
        "incorrect_proposals": incorrect_proposals, "negative_cases": len(negative),
        "negative_cases_passed": negatives_passed, "foreign_session_status": foreign_status,
        "errors": errors, "rfqs_created": rfqs, "tokens_recorded": sum(case.tokens for case in results),
        "p50_turn_seconds": _percentile(durations, 0.50), "p95_turn_seconds": p95,
        "max_turn_seconds": max(durations, default=None),
        "first_model_token_samples": len(first_tokens),
        "p50_first_model_token_seconds": _percentile(first_tokens, 0.50),
        "p95_first_model_token_seconds": first_token_p95,
        "missing_proposal_timings": missing_proposal_timings if require_first_token else None,
        "passed": (field_accuracy >= FIELD_TARGET and incorrect_proposals == errors == rfqs == 0
                   and negatives_passed == len(negative) and foreign_status == 404
                   and p95 is not None and p95 <= TURN_TARGET_SECONDS
                   and (not require_first_token or first_token_passed)),
    }


def evaluate(client: TestClient, db: psycopg.Connection, interval: float,
             timings: dict[str, float], *, require_first_token: bool) -> dict:
    fixture_bytes = FIXTURE.read_bytes()
    fixture = json.loads(fixture_bytes)
    cases = [(f"golden-{wording_number:02d}-{case_number:02d}", wording.format_map(case), case)
             for wording_number, wording in enumerate(fixture["wordings"], 1)
             for case_number, case in enumerate(fixture["golden"], 1)]
    cases.extend((f"clarification-{number:02d}", text, None)
                 for number, text in enumerate(fixture["clarifications"], 1))
    category = f"copilot-eval-{uuid4()}"
    db.execute("INSERT INTO categories (code, name) VALUES (%s, 'Synthetic evaluation')", (category,))
    inventory = {case["item"]: case["base_unit"] for case in fixture["golden"]}
    buyers = [_seed(client, category, inventory) for _ in range(ceil(len(cases) / 28))]
    # The inaccessible name exists, but belongs to a different tenant.
    outsider = _seed(client, category, {"Private Reserve": "kg"})
    foreign = client.post(f"{SESSIONS}/{buyers[0].session}/messages",
                          headers=outsider.headers(mutate=True), json={"text": cases[0][1]})

    results = []
    for number, (label, text, expected) in enumerate(cases):
        started = monotonic()
        buyer = buyers[number % len(buyers)]
        results.append(_turn(client, db, buyer, label, text, expected, timings))
        if (number + 1) % 10 == 0 or number + 1 == len(cases):
            print(f"Evaluated {number + 1}/{len(cases)} cases", file=sys.stderr, flush=True)
        if number + 1 < len(cases):
            sleep(max(0, interval - (monotonic() - started)))

    rfqs = 0
    for buyer in [*buyers, outsider]:
        buyer.renew_if_needed(client)
        rfqs += len(client.get("/rfqs", headers=buyer.headers()).raise_for_status().json())
    return {"fixture_sha256": sha256(fixture_bytes).hexdigest(),
            "summary": summarize(results, rfqs, foreign.status_code, require_first_token=require_first_token),
            "cases": [asdict(result) for result in results]}


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Write a JSON report with per-case results here.")
    parser.add_argument("--transport", choices=("gemini", "openrouter", "stub"), default="gemini")
    parser.add_argument("--interval", type=float, default=5, help="Minimum seconds between the starts of turns.")
    args = parser.parse_args()
    if not isfinite(args.interval) or args.interval < 0:
        parser.error("--interval must be a finite non-negative number")

    os.environ["VENTUREOS_COPILOT_PROVIDER"] = args.transport
    url = make_url(os.environ["DATABASE_URL"])
    credentials = url.translate_connect_args(username="user", database="dbname")
    credentials.update(url.query)
    password = os.environ["TEST_ROLE_PASSWORD"]
    role_settings = {key: value for key, value in credentials.items() if key not in {"user", "password"}}
    settings = AuthSettings(
        auth_dsn=make_conninfo(**role_settings, user="app_auth", password=password),
        tenant_dsn=make_conninfo(**role_settings, user="app_tenant", password=password),
        jwt_secret=token_hex(32), redis_url=os.environ["TEST_REDIS_URL"],
        redis_namespace=f"ventureos:copilot-eval:{uuid4()}",
    )
    with (
        psycopg.connect(**credentials, autocommit=True) as db,
        TestClient(create_app(settings), base_url="https://copilot-eval.example.com") as client,
        collect_timings() as timings,
    ):
        report = evaluate(client, db, args.interval, timings, require_first_token=args.transport == "gemini")

    report.update(transport=args.transport, model=None if args.transport == "stub" else MODEL,
                  finished_at=datetime.now(UTC).isoformat(), interval_seconds=args.interval,
                  targets={"field_accuracy": FIELD_TARGET, "p95_turn_seconds": TURN_TARGET_SECONDS,
                           "p95_first_model_token_seconds": FIRST_TOKEN_TARGET_SECONDS if args.transport == "gemini" else None})
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
