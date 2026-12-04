"""Buyer-only HTTP entry points for the structured Copilot stub."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from ventureos.copilot import tools, workflow
from ventureos.identity.http import ActivePrincipal, TenantDB
from ventureos.platform import audit, idempotency
from ventureos.platform.observability import trace_id
from ventureos.procurement_http import IdempotencyKey, RfqCreate, _tenant

router = APIRouter(tags=["copilot"])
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


def _request(conn, principal, key, endpoint, body, status, operation):
    with _tenant(conn, principal, supply=False) as tenant_id:
        actor = tools.Actor(tenant_id, principal.user_id)

        def run():
            try:
                return operation(actor)
            except tools.Refusal as exc:
                # Commit tool audit rows and terminal decisions on expected refusals.
                return {"refusal": exc.code}

        response = idempotency.execute(conn, user_id=actor.user_id, tenant_id=tenant_id, endpoint=endpoint,
                                       key=key, body=body, status=status, operation=run,
                                       cache_when=lambda result: "refusal" not in result)
    if "refusal" in response:
        raise tools.Refusal(response["refusal"])
    return response


@router.post("/copilot/sessions", status_code=201, response_model=Session)
def create_session(actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _request(conn, actor, key, "POST /copilot/sessions", {}, 201,
                    lambda buyer: workflow.session(conn, buyer))


@router.post("/copilot/sessions/{session_id}/messages", status_code=201, response_model=Proposal)
def request_draft(session_id: UUID, body: RfqCreate, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _request(conn, actor, key, f"POST /copilot/sessions/{session_id}/messages", body.model_dump(mode="json"),
                    201, lambda buyer: workflow.propose(conn, buyer, session_id, body, trace_id.get()))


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
