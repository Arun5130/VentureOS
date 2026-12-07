"""HTTP composition for manual RFQs and supplier quotes."""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query
from psycopg import Connection
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ventureos.identity.http import ActivePrincipal, AdminDB, TenantDB
from ventureos.identity.service import set_identity_context
from ventureos.identity.sessions import MembershipRequired, Principal
from ventureos.identity.verification_http import PlatformAdmin
from ventureos.platform import audit, idempotency
from ventureos.platform.observability import trace_id
from ventureos.procurement import service
from ventureos.procurement.terms import Money, Quantity, RfqCreate

router = APIRouter(tags=["procurement"])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
LeadDays = Annotated[int, Field(ge=0, le=2_147_483_647)]
Message = Annotated[str, Field(max_length=2000)]


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Invitations(RequestBody):
    supplier_tenant_ids: Annotated[list[UUID], Field(min_length=1, max_length=100)]


class QuoteCreate(RequestBody):
    product_id: UUID
    quantity: Quantity
    unit_price: Money
    lead_time_days: LeadDays
    delivery_by: AwareDatetime
    valid_until: AwareDatetime | None = None
    message: Message | None = None


class QuotePatch(RequestBody):
    product_id: UUID | None = None
    quantity: Quantity | None = None
    unit_price: Money | None = None
    lead_time_days: LeadDays | None = None
    delivery_by: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None
    message: Message | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        if not self.model_fields_set:
            raise ValueError("Supply at least one quote field")
        for field in self.model_fields_set - {"valid_until", "message"}:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class QuoteResponse(QuoteCreate):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    rfq_id: UUID
    supplier_tenant_id: UUID
    version: int
    status: Literal["active", "superseded", "expired", "accepted", "rejected"]
    gst_rate: Decimal
    valid_until: AwareDatetime
    created_at: datetime
    superseded_at: datetime | None


class CounterRecommendationRequest(RequestBody):
    quote_id: UUID


class SupplierCounterOffer(BaseModel):
    id: UUID
    rfq_id: UUID
    quote_id: UUID
    recommended_unit_price: Decimal
    sent_at: datetime


class CounterRecommendation(BaseModel):
    id: UUID
    rfq_id: UUID
    quote_id: UUID
    supplier_tenant_id: UUID
    recommended_unit_price: Decimal
    rationale: dict[str, str | None]
    created_by: UUID
    created_at: datetime
    sent_by: UUID | None
    sent_at: datetime | None


class RfqSummary(BaseModel):
    id: UUID
    kind: Literal["individual"]
    category_code: str
    specs: dict[str, str]
    base_unit: Literal["kg", "L", "unit"]
    quantity: Decimal
    needed_by: datetime
    response_deadline: datetime
    status: Literal["draft", "open", "accepted", "closed_expired", "cancelled"]
    quotes: list[QuoteResponse]


class SupplierRfq(RfqSummary):
    counter_offers: list[SupplierCounterOffer]


class BuyerRfq(RfqSummary):
    buyer_item_id: UUID
    budget_unit_price: Decimal | None
    supplier_tenant_ids: list[UUID]
    scoring_weights: dict[str, Decimal]
    accepted_quote_id: UUID | None
    counter_recommendations: list[CounterRecommendation]


class BuyerRfqListEntry(BaseModel):
    id: UUID
    buyer_item_id: UUID
    category_code: str
    base_unit: str
    quantity: Decimal
    status: str
    response_deadline: datetime


class RankedQuote(BaseModel):
    quote_id: UUID
    score: Decimal
    contributions: dict[str, Decimal]


class ExcludedQuote(BaseModel):
    quote_id: UUID
    reasons: list[str]


class QuoteComparison(BaseModel):
    ranked: list[RankedQuote]
    excluded: list[ExcludedQuote]


class PurchaseOrder(BaseModel):
    id: UUID
    quote_id: UUID
    rfq_id: UUID
    pool_id: UUID | None = None
    buyer_tenant_id: UUID
    buyer_item_id: UUID | None = None
    supplier_tenant_id: UUID
    product_id: UUID
    status: str
    quantity: Decimal
    unit_price: Decimal
    gst_rate: Decimal
    line_net: Decimal
    line_tax: Decimal
    line_total: Decimal
    currency: Literal["INR"]
    delivery_deadline: datetime
    created_at: datetime
    received_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancel_reason: str | None = None
    reminder_sent_at: datetime | None = None
    flagged_at: datetime | None = None
    flag_reason: str | None = None
    admin_sla_deadline: datetime | None = None
    resolved_at: datetime | None = None
    resolution_reason: str | None = None
    expired_at: datetime | None = None


class AdminPurchaseOrder(PurchaseOrder):
    resolved_by: UUID | None = None


class OrderIssue(RequestBody):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class ReceiveOrder(RequestBody):
    note: Annotated[str, Field(max_length=500)] | None = None


class CancelOrder(RequestBody):
    reason: Annotated[str, Field(max_length=500)] | None = None


class GoodsReceipt(BaseModel):
    id: UUID
    po_id: UUID
    movement_id: UUID
    quantity: Decimal
    note: str | None
    received_at: datetime


@contextmanager
def _tenant(conn: Connection, actor: Principal, *, supply: bool | None) -> Iterator[UUID]:
    tenant_id = actor.tenant_id
    allow_buy = supply is not True and actor.role in ("owner", "buyer")
    allow_supply = supply is not False and actor.role in ("owner", "supplier")
    if tenant_id is None or not (allow_buy or allow_supply):
        raise MembershipRequired
    with conn.transaction():
        set_identity_context(conn, actor.user_id, tenant_id)
        if conn.execute("""
            SELECT 1 FROM tenants WHERE id = %s AND ((can_buy AND %s) OR (can_supply AND %s))
        """, (tenant_id, allow_buy, allow_supply)).fetchone() is None:
            raise MembershipRequired
        yield tenant_id


def _mutate(
    conn: Connection, actor: Principal, key: str, *, supply: bool, endpoint: str, body: dict,
    status: int, action: str, response_model: type[BaseModel], operation: Callable[[UUID], dict],
    entity: str | None = None,
) -> dict:
    with _tenant(conn, actor, supply=supply) as tenant_id:
        def execute() -> dict:
            row = operation(tenant_id)
            audit.record(conn, actor.user_id, tenant_id, "tenant_user", action, entity or ("quote" if supply else "rfq"), row["id"])
            return response_model.model_validate(row).model_dump(mode="json")

        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=tenant_id, endpoint=endpoint, key=key,
            body=body, status=status, operation=execute,
        )


@router.post("/rfqs", response_model=BuyerRfq, status_code=201)
def create_rfq(body: RfqCreate, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint="POST /rfqs", body=body.model_dump(mode="json"),
        status=201, action="rfq.created", response_model=BuyerRfq,
        operation=lambda tenant_id: service.create_rfq(conn, tenant_id, actor.user_id, body.model_dump()),
    )


@router.get("/rfqs", response_model=list[BuyerRfqListEntry])
def list_rfqs(
    actor: ActivePrincipal, conn: TenantDB, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    with _tenant(conn, actor, supply=False) as tenant_id:
        return service.list_buyer_rfqs(conn, tenant_id, limit=limit, offset=offset)


@router.get("/rfqs/{rfq_id}", response_model=BuyerRfq)
def get_rfq(rfq_id: UUID, actor: ActivePrincipal, conn: TenantDB) -> dict:
    with _tenant(conn, actor, supply=False) as tenant_id:
        return service.buyer_rfq(conn, tenant_id, rfq_id)


@router.post("/rfqs/{rfq_id}/invitations", response_model=BuyerRfq)
def invite_suppliers(rfq_id: UUID, body: Invitations, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /rfqs/{rfq_id}/invitations",
        body=body.model_dump(mode="json"), status=200, action="rfq.suppliers_invited", response_model=BuyerRfq,
        operation=lambda tenant_id: service.invite_suppliers(
            conn, tenant_id, rfq_id, body.supplier_tenant_ids, trace=trace_id.get(),
        ),
    )


@router.post("/rfqs/{rfq_id}/cancel", response_model=BuyerRfq)
def cancel_rfq(rfq_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /rfqs/{rfq_id}/cancel", body={},
        status=200, action="rfq.cancelled", response_model=BuyerRfq,
        operation=lambda tenant_id: service.cancel_rfq(conn, tenant_id, rfq_id, trace=trace_id.get()),
    )


@router.get("/supplier/rfqs", response_model=list[SupplierRfq])
def supplier_rfqs(actor: ActivePrincipal, conn: TenantDB) -> list[dict]:
    with _tenant(conn, actor, supply=True) as tenant_id:
        return service.supplier_rfqs(conn, tenant_id)


@router.post("/rfqs/{rfq_id}/quotes", response_model=QuoteResponse, status_code=201)
def submit_quote(rfq_id: UUID, body: QuoteCreate, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=True, endpoint=f"POST /rfqs/{rfq_id}/quotes", body=body.model_dump(mode="json"),
        status=201, action="quote.submitted", response_model=QuoteResponse,
        operation=lambda tenant_id: service.submit_quote(
            conn, tenant_id, actor.user_id, rfq_id, body.model_dump(), trace=trace_id.get(),
        ),
    )


@router.patch("/quotes/{quote_id}", response_model=QuoteResponse)
def revise_quote(quote_id: UUID, body: QuotePatch, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=True, endpoint=f"PATCH /quotes/{quote_id}",
        body=body.model_dump(mode="json", exclude_unset=True), status=200,
        action="quote.revised", response_model=QuoteResponse,
        operation=lambda tenant_id: service.revise_quote(
            conn, tenant_id, actor.user_id, quote_id, body.model_dump(exclude_unset=True), trace=trace_id.get(),
        ),
    )


@router.post("/rfqs/{rfq_id}/close", response_model=BuyerRfq)
def close_rfq(rfq_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /rfqs/{rfq_id}/close", body={},
        status=200, action="rfq.closed", response_model=BuyerRfq,
        operation=lambda tenant_id: service.close_rfq(conn, tenant_id, rfq_id, trace=trace_id.get()),
    )


@router.get("/rfqs/{rfq_id}/quote-comparison", response_model=QuoteComparison)
def compare_quotes(rfq_id: UUID, actor: ActivePrincipal, conn: TenantDB) -> dict:
    with _tenant(conn, actor, supply=False) as tenant_id:
        return service.compare_quotes(conn, tenant_id, rfq_id)


@router.post("/quotes/{quote_id}/accept", response_model=PurchaseOrder, status_code=201)
def accept_quote(quote_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /quotes/{quote_id}/accept", body={},
        status=201, action="po.created", entity="purchase_order", response_model=PurchaseOrder,
        operation=lambda tenant_id: service.accept_quote(conn, tenant_id, quote_id, trace=trace_id.get()),
    )


@router.get("/pos", response_model=list[PurchaseOrder])
def list_orders(
    actor: ActivePrincipal, conn: TenantDB, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    with _tenant(conn, actor, supply=None) as tenant_id:
        return service.list_orders(
            conn, tenant_id, buy=actor.role in ("owner", "buyer"), supply=actor.role in ("owner", "supplier"),
            limit=limit, offset=offset,
        )


@router.get("/pos/{po_id}", response_model=PurchaseOrder)
def get_order(po_id: UUID, actor: ActivePrincipal, conn: TenantDB) -> dict:
    with _tenant(conn, actor, supply=None) as tenant_id:
        order = service.get_order(conn, po_id)
        if tenant_id == order["buyer_tenant_id"]:
            if actor.role == "supplier":
                raise service.PurchaseOrderNotFound
        elif actor.role == "buyer":
            raise service.PurchaseOrderNotFound
        else:
            order["buyer_item_id"] = None
        return order


@router.post("/pos/{po_id}/receive", response_model=GoodsReceipt, status_code=201)
def receive_order(
    po_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey, body: ReceiveOrder | None = None,
) -> dict:
    body = body or ReceiveOrder()
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /pos/{po_id}/receive", body=body.model_dump(mode="json"),
        status=201, action="po.received", entity="goods_receipt", response_model=GoodsReceipt,
        operation=lambda tenant_id: service.receive_order(
            conn, tenant_id, actor.user_id, po_id, note=body.note, trace=trace_id.get(),
        ),
    )


def _cancel_order(
    po_id: UUID, actor: Principal, conn: Connection, key: str, body: CancelOrder | None, *, supply: bool,
) -> dict:
    body = body or CancelOrder()
    suffix = "supplier-cancel" if supply else "cancel"

    def cancel(tenant_id: UUID) -> dict:
        order = service.cancel_order(conn, tenant_id, po_id, supply=supply, reason=body.reason, trace=trace_id.get())
        if supply:
            order["buyer_item_id"] = None
        return order

    return _mutate(
        conn, actor, key, supply=supply, endpoint=f"POST /pos/{po_id}/{suffix}", body=body.model_dump(mode="json"),
        status=200, action="po.cancelled", entity="purchase_order", response_model=PurchaseOrder, operation=cancel,
    )


@router.post("/pos/{po_id}/cancel", response_model=PurchaseOrder)
def cancel_order(
    po_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey, body: CancelOrder | None = None,
) -> dict:
    return _cancel_order(po_id, actor, conn, key, body, supply=False)


@router.post("/pos/{po_id}/supplier-cancel", response_model=PurchaseOrder)
def supplier_cancel_order(
    po_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey, body: CancelOrder | None = None,
) -> dict:
    return _cancel_order(po_id, actor, conn, key, body, supply=True)


@router.post("/pos/{po_id}/flag", response_model=PurchaseOrder)
def flag_order(po_id: UUID, body: OrderIssue, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /pos/{po_id}/flag", body=body.model_dump(mode="json"),
        status=200, action="po.flagged", entity="purchase_order", response_model=PurchaseOrder,
        operation=lambda tenant_id: service.flag_order(
            conn, tenant_id, po_id, reason=body.reason, trace=trace_id.get(),
        ),
    )


@router.get("/admin/flagged-pos", response_model=list[AdminPurchaseOrder])
def list_flagged_orders(
    actor: PlatformAdmin, conn: AdminDB, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict]:
    return service.list_flagged_orders(conn, limit=limit, offset=offset)


@router.post("/admin/pos/{po_id}/resolve", response_model=AdminPurchaseOrder)
def resolve_flagged_order(
    po_id: UUID, body: OrderIssue, actor: PlatformAdmin, conn: AdminDB, key: IdempotencyKey,
) -> dict:
    with conn.transaction():
        set_identity_context(conn, actor.user_id, None)

        def resolve() -> dict:
            order = service.resolve_flagged_order(conn, po_id, reason=body.reason, trace=trace_id.get())
            audit.record(
                conn, actor.user_id, order["buyer_tenant_id"], "platform_admin", "po.resolved",
                "purchase_order", po_id, payload={"status": order["status"], "reason": body.reason},
            )
            return AdminPurchaseOrder.model_validate(order).model_dump(mode="json")

        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=None, endpoint=f"POST /admin/pos/{po_id}/resolve",
            key=key, body=body.model_dump(mode="json"), status=200, operation=resolve,
        )


@router.post("/rfqs/{rfq_id}/counter-recommendations", response_model=CounterRecommendation, status_code=201)
def create_counter_recommendation(
    rfq_id: UUID, body: CounterRecommendationRequest, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey,
) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /rfqs/{rfq_id}/counter-recommendations",
        body=body.model_dump(mode="json"), status=201, action="counter_recommendation.created",
        entity="counter_recommendation", response_model=CounterRecommendation,
        operation=lambda tenant_id: service.create_counter_recommendation(
            conn, tenant_id, actor.user_id, rfq_id, body.quote_id,
        ),
    )


@router.post("/counter-recommendations/{recommendation_id}/send", response_model=CounterRecommendation)
def send_counter_recommendation(
    recommendation_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey,
) -> dict:
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /counter-recommendations/{recommendation_id}/send",
        body={}, status=200, action="counter_recommendation.sent", entity="counter_recommendation",
        response_model=CounterRecommendation,
        operation=lambda tenant_id: service.send_counter_recommendation(
            conn, tenant_id, actor.user_id, recommendation_id, trace=trace_id.get(),
        ),
    )
