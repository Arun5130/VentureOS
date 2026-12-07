"""Buyer-only HTTP entry points for Copilot."""
from collections.abc import Callable
import logging
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from ventureos.copilot import intake, provider, tools, workflow
from ventureos.identity.http import ActivePrincipal, TenantDB
from ventureos.platform import audit, idempotency
from ventureos.platform.observability import log_event, trace_id
from ventureos.platform.rate_limit import Bucket, LeaseBusy, Limit
from ventureos.procurement_http import IdempotencyKey, RfqCreate, _tenant

router = APIRouter(tags=["copilot"])
logger = logging.getLogger(__name__)
SSE = "text/event-stream"
COPILOT_LIMITS = {"session": Limit(10, 60), "message": Limit(30, 60)}
_LIMIT_RESPONSES = {
    429: {"description": "The buyer's Copilot request window is full.", "headers": {
        "Retry-After": {"schema": {"type": "integer"}, "description": "Seconds until the window resets."},
    }},
    503: {"description": "Copilot could not check the Redis request limit."},
}
Hash = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Session(BaseModel):
    session_id: UUID


class Proposal(BaseModel):
    approval_id: UUID
    payload: tools.Draft
    payload_hash: Hash
    expires_at: AwareDatetime


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload_hash: Hash


class Rejected(BaseModel):
    status: Literal["rejected"]


class HistoryMessage(BaseModel):
    id: UUID
    role: Literal["user", "assistant", "tool"]
    content: str | None
    payload: JsonValue
    created_at: AwareDatetime


class HistoryPage(BaseModel):
    messages: list[HistoryMessage]
    next_before: UUID | None


def _request(conn, principal, key, endpoint, body, status, operation):
    budget_exhausted = "COPILOT_BUDGET_EXHAUSTED"
    with _tenant(conn, principal, supply=False) as tenant_id:
        actor = tools.Actor(tenant_id, principal.user_id)

        def run():
            try:
                return operation(actor)
            except tools.Refusal as exc:
                # Commit tool audit rows and terminal decisions on expected refusals.
                return {"refusal": exc.code}

        response = idempotency.execute(conn, user_id=actor.user_id, tenant_id=tenant_id, endpoint=endpoint,
                                       key=key, body=body, operation=run,
                                       status=lambda result: 409 if result.get("refusal") == budget_exhausted else status,
                                       cache_when=lambda result: result.get("refusal") in (None, budget_exhausted))
    return _unwrap(response)


def _unwrap(response: dict) -> dict:
    if "refusal" in response:
        raise tools.Refusal(response["refusal"])
    return response


def _limit_new_work(request: Request, action: str, actor: tools.Actor) -> None:
    limit = request.app.state.copilot_rate_limits[action]
    subject = f"{actor.tenant_id}:{actor.user_id}"
    request.app.state.rate_limiter.consume(Bucket(f"copilot-{action}", subject, limit))


@router.post("/copilot/sessions", status_code=201, response_model=Session, responses=_LIMIT_RESPONSES)
def create_session(actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey, request: Request):
    def open_session(buyer: tools.Actor) -> dict:
        _limit_new_work(request, "session", buyer)
        return workflow.session(conn, buyer)

    return _request(conn, actor, key, "POST /copilot/sessions", {}, 201, open_session)


@router.get("/copilot/sessions/{session_id}/messages", response_model=HistoryPage)
def read_history(
    session_id: UUID, actor: ActivePrincipal, conn: TenantDB, response: Response,
    before: UUID | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    """List the buyer's saved session messages from newest to oldest."""
    with _tenant(conn, actor, supply=False):
        page = workflow.read_history(conn, session_id, before=before, limit=limit)
    response.headers["Cache-Control"] = "no-store"
    return page


TurnResult = Proposal | intake.Clarification
_turn_result = TypeAdapter(TurnResult)


def _accepts_events(value: str) -> bool:
    for entry in value.split(","):
        media, *parameters = (part.strip().lower() for part in entry.split(";"))
        if media != SSE:
            continue
        quality = next((part[2:] for part in parameters if part.startswith("q=")), "1")
        try:
            if 0 < float(quality) <= 1:
                return True
        except ValueError:
            continue
    return False


def _event(name: str, data: bytes) -> bytes:
    return b"event: " + name.encode() + b"\ndata: " + data + b"\n\n"


async def _events(request: Request, run: Callable[[], dict]):
    yield _event("started", b"{}")
    try:
        result = _turn_result.validate_python(await run_in_threadpool(run))
        name = "proposal" if isinstance(result, Proposal) else "clarification"
        yield _event(name, _turn_result.dump_json(result))
    except Exception as exc:
        handler = request.app.exception_handlers.get(type(exc))
        if handler is not None:
            error = await handler(request, exc)
        else:
            logger.error("Copilot stream failed", extra={"trace_id": trace_id.get(), "exception_type": type(exc).__name__})
            error = JSONResponse({"error": {
                "code": "INTERNAL_ERROR", "message": "The request could not be completed.",
                "details": {}, "trace_id": trace_id.get(),
            }}, status_code=500)
        yield _event("error", error.body)


@router.post(
    "/copilot/sessions/{session_id}/messages", status_code=201, response_model=TurnResult,
    responses={
        **_LIMIT_RESPONSES,
        503: {"description": "Copilot intake or the Redis request limit is temporarily unavailable."},
        409: {"description": "Session budget exhausted, turn in progress, or idempotency conflict."},
        200: {
            "description": "With Accept: text/event-stream, emits started and one terminal event. "
                           "Proposal and clarification use the same models as the JSON response. "
                           "Errors after the stream starts use an error event with the API error body. "
                           "Throttling includes the delay in details.retry_after.",
            "content": {SSE: {"schema": {"type": "string"}}},
        },
    },
)
def request_draft(
    session_id: UUID, body: RfqCreate | intake.BuyerMessage, actor: ActivePrincipal, conn: TenantDB,
    key: IdempotencyKey, request: Request, response: Response,
):
    trace = trace_id.get()
    backend = getattr(request.app.state, "copilot_intake", None)
    endpoint = f"POST /copilot/sessions/{session_id}/messages"
    payload = body.model_dump(mode="json")

    def propose(buyer: tools.Actor) -> dict:
        workflow.require_session(conn, session_id)
        _limit_new_work(request, "message", buyer)
        return workflow.propose(conn, buyer, session_id, body, trace)

    def run_with_provider() -> dict:
        with _tenant(conn, actor, supply=False) as tenant_id:
            replay_scope = {"user_id": actor.user_id, "tenant_id": tenant_id, "endpoint": endpoint, "key": key,
                            "body": payload}
            previous = idempotency.replay(conn, **replay_scope)
            if previous is not None:
                return _unwrap(previous)
            workflow.require_session(conn, session_id)

        limiter = request.app.state.rate_limiter
        with limiter.lease("copilot-turn", str(session_id), seconds=60):
            if not isinstance(body, intake.BuyerMessage):
                return _request(conn, actor, key, endpoint, payload, 201, propose)
            with _tenant(conn, actor, supply=False) as tenant_id:
                previous = idempotency.replay(conn, **replay_scope)
                if previous is not None:
                    return _unwrap(previous)
                available = workflow.remaining_budget(conn, session_id)
                if available < provider.minimum_budget(body.text):
                    raise tools.Refusal("COPILOT_BUDGET_EXHAUSTED")
                _limit_new_work(request, "message", tools.Actor(tenant_id, actor.user_id))

            # The vendor sees the buyer text only. No PostgreSQL transaction is held during the call.
            try:
                interpretation = backend.interpret(body.text, available)
            except intake.IntakeUnavailable as error:
                if error.tokens_used:
                    with _tenant(conn, actor, supply=False):
                        try:
                            workflow.account_provider_usage(conn, session_id, error.tokens_used)
                        except tools.Refusal:
                            # Commit capped usage and return the original outage to the buyer.
                            pass
                raise

            log_event(logger, "copilot.intake_usage", trace_id=trace, tokens_used=interpretation.tokens_used,
                      first_model_token_seconds=interpretation.first_model_token_seconds)

            def finish(buyer: tools.Actor) -> dict:
                workflow.require_session(conn, session_id)
                return workflow.propose(conn, buyer, session_id, body, trace, interpretation=interpretation)

            return _request(conn, actor, key, endpoint, payload, 201, finish)

    def run():
        try:
            if backend is not None:
                return run_with_provider()
            return _request(conn, actor, key, endpoint, payload, 201, propose)
        except LeaseBusy as exc:
            raise tools.Refusal("COPILOT_TURN_IN_FLIGHT") from exc
        except intake.IntakeUnavailable:
            log_event(logger, "copilot.intake_unavailable", level=logging.WARNING, trace_id=trace)
            raise

    if not _accepts_events(request.headers.get("accept", "")):
        response.headers["Vary"] = "Accept"
        return run()
    # Verify the scope before starting the response. The turn opens its own short transaction.
    with _tenant(conn, actor, supply=False):
        workflow.require_session(conn, session_id)
    return StreamingResponse(
        _events(request, run), media_type=SSE,
        headers={"Cache-Control": "no-store, no-transform", "Vary": "Accept", "X-Accel-Buffering": "no"},
    )


def _decide(conn, actor, key, approval_id, body, approve):
    def operation(buyer):
        result = workflow.decide(conn, buyer, approval_id, body.payload_hash, approve=approve,
                                 key=key, trace=trace_id.get())
        if approve:
            audit.record(conn, buyer.user_id, buyer.tenant_id, "tenant_user", "rfq.created", "rfq",
                         UUID(result["rfq_id"]), payload={"approval_id": str(approval_id)})
        return result

    endpoint = f"POST /approvals/{approval_id}/{'approve' if approve else 'reject'}"
    return _request(conn, actor, key, endpoint, body.model_dump(), 200, operation)


@router.post("/approvals/{approval_id}/approve", response_model=tools.SavedDraft)
def approve(approval_id: UUID, body: Decision, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _decide(conn, actor, key, approval_id, body, True)


@router.post("/approvals/{approval_id}/reject", response_model=Rejected)
def reject(approval_id: UUID, body: Decision, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _decide(conn, actor, key, approval_id, body, False)
