"""Buyer-only pool commitments and reviews, plus the supplier aggregate projection."""
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import AwareDatetime, BaseModel, Field

from ventureos.copilot import tools, workflow
from ventureos.copilot_http import Decision, Hash, _request
from ventureos.fairmatch import service
from ventureos.identity.http import ActivePrincipal, TenantDB
from ventureos.platform import audit
from ventureos.platform.observability import trace_id
from ventureos.procurement import service as procurement
from ventureos.procurement.terms import Quantity
from ventureos.procurement_http import IdempotencyKey, QuoteCreate, QuoteResponse, RequestBody, _mutate, _tenant

router = APIRouter(tags=["fairmatch"])
_POOL_ACTION = "pool.decide_allocation"


class CommitmentCreate(RequestBody):
    buyer_item_id: UUID
    desired_qty: Quantity
    min_qty: Quantity | None = None
    needed_by: AwareDatetime
    latitude: Annotated[float, Field(ge=-90, le=90)]
    longitude: Annotated[float, Field(ge=-180, le=180)]


class Commitment(BaseModel):
    id: UUID
    pool_id: UUID | None
    buyer_item_id: UUID
    item_name: str
    category_code: str
    base_unit: Literal["kg", "L", "unit"]
    desired_qty: Decimal
    min_qty: Decimal
    needed_by: AwareDatetime
    status: str
    fallback_rfq_id: UUID | None
    created_at: AwareDatetime


class AllocationPayload(BaseModel):
    pool_id: UUID
    allocation_id: UUID
    quote_id: UUID
    supplier_tenant_id: UUID
    buyer_item_id: UUID
    item_name: str
    category_code: str
    specs: dict[str, str]
    base_unit: Literal["kg", "L", "unit"]
    # Keep the exact strings used for the approval hash.
    quantity: str
    unit_price: str
    gst_rate: str
    line_net: str
    line_tax: str
    line_total: str
    currency: Literal["INR"]
    delivery_by: str
    acceptance_deadline: str


class Allocation(BaseModel):
    id: UUID
    allocated_qty: Decimal
    allocation_step: Decimal
    unit_price: Decimal
    gst_rate: Decimal
    status: str
    rule_version: str


class Pool(BaseModel):
    id: UUID
    category_code: str
    base_unit: Literal["kg", "L", "unit"]
    target_qty: Decimal
    needed_by: AwareDatetime
    status: str
    acceptance_deadline: AwareDatetime | None
    expiry_reason: str | None
    commitment: Commitment
    allocation: Allocation | None


class PoolReview(BaseModel):
    approval_id: UUID
    payload: AllocationPayload
    payload_hash: Hash
    expires_at: AwareDatetime


class PoolDecision(Decision):
    approval_id: UUID


class PoolDecisionReceipt(BaseModel):
    pool_id: UUID
    status: Literal["approved", "declined"]


class SupplierPoolRfq(BaseModel):
    id: UUID
    category_code: str
    specs: dict[str, str]
    base_unit: Literal["kg", "L", "unit"]
    quantity: Decimal
    needed_by: AwareDatetime
    response_deadline: AwareDatetime
    status: str
    region_lat: Decimal
    region_lng: Decimal
    region_radius_km: Decimal


@router.post("/pools/commitments", response_model=Commitment, status_code=201)
def create_commitment(body: CommitmentCreate, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _mutate(
        conn, actor, key, supply=False, endpoint="POST /pools/commitments", body=body.model_dump(mode="json"),
        status=201, action="pool.commitment_created", entity="pool_commitment", response_model=Commitment,
        operation=lambda tenant: service.create_commitment(conn, tenant, actor.user_id, body.model_dump()),
    )


@router.get("/pools/commitments", response_model=list[Commitment])
def list_commitments(actor: ActivePrincipal, conn: TenantDB, limit: Annotated[int, Query(ge=1, le=100)] = 25,
                     offset: Annotated[int, Query(ge=0)] = 0):
    with _tenant(conn, actor, supply=False) as tenant:
        return service.list_commitments(conn, tenant, limit=limit, offset=offset)


@router.delete("/pools/commitments/{commitment_id}", response_model=Commitment)
def withdraw_commitment(commitment_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"DELETE /pools/commitments/{commitment_id}", body={},
        status=200, action="pool.commitment_withdrawn", entity="pool_commitment", response_model=Commitment,
        operation=lambda tenant: service.withdraw_commitment(conn, tenant, commitment_id),
    )


@router.get("/pools/{pool_id}", response_model=Pool)
def get_pool(pool_id: UUID, actor: ActivePrincipal, conn: TenantDB):
    with _tenant(conn, actor, supply=False) as tenant:
        return service.get_pool(conn, tenant, pool_id)


@router.post("/pools/{pool_id}/allocations/review", response_model=PoolReview, status_code=201)
def review(pool_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    def issue(buyer):
        payload = service.review_payload(conn, buyer.tenant_id, pool_id)
        session_id = workflow.session(conn, buyer)["session_id"]
        return workflow.issue_approval(conn, buyer, session_id, _POOL_ACTION, payload)

    return _request(conn, actor, key, f"POST /pools/{pool_id}/allocations/review", {}, 201, issue)


def _decide(conn, actor, key, pool_id, body, approve):
    def decide(buyer):
        _, payload = workflow.lock_approval(conn, body.approval_id, body.payload_hash, action_name=_POOL_ACTION)
        if payload["pool_id"] != str(pool_id):
            raise tools.Refusal("APPROVAL_MISMATCH")
        outcome = service.decide_allocation(conn, body.approval_id, body.payload_hash, approve=approve, key=key)
        if outcome != "recorded":
            raise tools.Refusal({"missing": "APPROVAL_UNAVAILABLE", "stale": "POOL_APPROVAL_STALE",
                                 "used": "APPROVAL_USED", "expired": "APPROVAL_EXPIRED",
                                 "forbidden": "TENANT_FORBIDDEN"}[outcome])
        decision = "approved" if approve else "declined"
        audit.record(conn, buyer.user_id, buyer.tenant_id, "tenant_user", f"pool.allocation_{decision}", "pool",
                     pool_id, payload={"approval_id": str(body.approval_id), "payload_hash": body.payload_hash})
        return {"pool_id": str(pool_id), "status": decision}

    action = "approve" if approve else "decline"
    return _request(conn, actor, key, f"POST /pools/{pool_id}/allocations/{action}", body.model_dump(mode="json"),
                    200, decide)


@router.post("/pools/{pool_id}/allocations/approve", response_model=PoolDecisionReceipt)
def approve(pool_id: UUID, body: PoolDecision, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _decide(conn, actor, key, pool_id, body, True)


@router.post("/pools/{pool_id}/allocations/decline", response_model=PoolDecisionReceipt)
def decline(pool_id: UUID, body: PoolDecision, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _decide(conn, actor, key, pool_id, body, False)


@router.get("/supplier/pool-rfqs", response_model=list[SupplierPoolRfq])
def supplier_pool_rfqs(actor: ActivePrincipal, conn: TenantDB):
    with _tenant(conn, actor, supply=True) as tenant:
        return procurement.supplier_pool_rfqs(conn, tenant)


@router.post("/pool-rfqs/{rfq_id}/quotes", response_model=QuoteResponse, status_code=201)
def submit_quote(rfq_id: UUID, body: QuoteCreate, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _mutate(
        conn, actor, key, supply=True, endpoint=f"POST /pool-rfqs/{rfq_id}/quotes", body=body.model_dump(mode="json"),
        status=201, action="quote.submitted", response_model=QuoteResponse,
        operation=lambda tenant: procurement.submit_quote(
            conn, tenant, actor.user_id, rfq_id, body.model_dump(), trace=trace_id.get(), kind="pool"),
    )


@router.get("/pool-rfqs/{rfq_id}/quotes", response_model=list[QuoteResponse])
def supplier_pool_quotes(rfq_id: UUID, actor: ActivePrincipal, conn: TenantDB):
    with _tenant(conn, actor, supply=True) as tenant:
        return procurement.supplier_pool_quotes(conn, tenant, rfq_id)
