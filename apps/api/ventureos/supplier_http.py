"""HTTP composition for the supplier catalog and marketplace search."""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request
from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ventureos.embedding_provider import EmbeddingUnavailable
from ventureos.identity.http import ActivePrincipal, TenantDB
from ventureos.identity.service import set_identity_context
from ventureos.identity.sessions import MembershipRequired, Principal
from ventureos.platform import audit, idempotency
from ventureos.platform.observability import trace_id
from ventureos.suppliers import service

router = APIRouter(tags=["suppliers"])
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
BaseUnit = Literal["kg", "L", "unit"]
Quantity = Annotated[Decimal, Field(max_digits=14, decimal_places=3)]
Money = Annotated[Decimal, Field(max_digits=14, decimal_places=4, gt=0)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
CategoryCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
VerificationStatus = Literal["unverified", "pending", "verified", "rejected"]
GstRate = Literal[0, 5, 12, 18, 28]


class ProfileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: Title
    description: Annotated[str, Field(max_length=2000)] | None = None
    address_text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    latitude: Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
    longitude: Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
    gstin: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)] | None = None


class ProfileResponse(ProfileBody):
    model_config = ConfigDict(extra="ignore")

    tenant_id: UUID
    verification_status: VerificationStatus
    verified_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ProductBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Title
    category_code: CategoryCode
    specs: dict[str, str] = Field(default_factory=dict)
    base_unit: BaseUnit
    pack_size: Quantity | None = None
    moq: Quantity
    allocation_step: Quantity | None = None
    lead_time_days: Annotated[int, Field(ge=0, le=2_147_483_647)]
    on_hand: Quantity = Decimal(0)
    gst_rate: GstRate = 0


class ProductPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Title | None = None
    category_code: CategoryCode | None = None
    specs: dict[str, str] | None = None
    base_unit: BaseUnit | None = None
    pack_size: Quantity | None = None
    moq: Quantity | None = None
    allocation_step: Quantity | None = None
    lead_time_days: Annotated[int, Field(ge=0, le=2_147_483_647)] | None = None
    on_hand: Quantity | None = None
    gst_rate: GstRate | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        for field in self.model_fields_set - {"pack_size"}:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class TierBody(BaseModel):
    min_qty: Quantity
    max_qty: Quantity | None = None
    unit_price: Money


class TierResponse(TierBody):
    id: UUID


class TierReplacement(BaseModel):
    tiers: Annotated[list[TierBody], Field(max_length=100)]


class ProductResponse(ProductBody):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    supplier_tenant_id: UUID
    reserved_qty: Decimal
    available: Decimal
    embedding_status: Literal["pending", "ready", "failed"]
    archived_at: datetime | None
    tiers: list[TierResponse]


class MarketplaceProfile(BaseModel):
    tenant_id: UUID
    display_name: str
    address_text: str
    latitude: float
    longitude: float
    verification_status: VerificationStatus


class MarketplaceProduct(ProductResponse):
    supplier: MarketplaceProfile | None


class SearchResponse(BaseModel):
    mode: Literal["hybrid", "trigram"] = "trigram"
    products: list[MarketplaceProduct]


@contextmanager
def _tenant(conn: Connection, actor: Principal, *, supply: bool = True) -> Iterator[UUID]:
    tenant_id = actor.tenant_id
    role = "supplier" if supply else "buyer"
    if tenant_id is None or actor.role not in ("owner", role):
        raise MembershipRequired
    with conn.transaction():
        set_identity_context(conn, actor.user_id, tenant_id)
        capability = conn.execute(
            "SELECT CASE WHEN %s THEN can_supply ELSE can_buy END FROM tenants WHERE id = %s",
            (supply, tenant_id),
        ).fetchone()
        if capability != (True,):
            raise MembershipRequired
        yield tenant_id


def _mutate(
    conn: Connection, actor: Principal, key: str, *, endpoint: str, body: dict, status: int,
    action: str, entity: str, response_model: type[BaseModel], operation: Callable[[UUID], dict],
) -> dict:
    with _tenant(conn, actor) as tenant_id:
        def execute() -> dict:
            row = operation(tenant_id)
            audit.record(conn, actor.user_id, tenant_id, "tenant_user", action, entity, row.get("id", tenant_id))
            return response_model.model_validate(row).model_dump(mode="json")

        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=tenant_id, endpoint=endpoint,
            key=key, body=body, status=status, operation=execute,
        )


@router.get("/supplier/profile", response_model=ProfileResponse)
def get_profile(actor: ActivePrincipal, conn: TenantDB) -> dict:
    with _tenant(conn, actor) as tenant_id:
        return service.get_profile(conn, tenant_id)


@router.put("/supplier/profile", response_model=ProfileResponse)
def put_profile(body: ProfileBody, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint="PUT /supplier/profile", body=body.model_dump(mode="json"), status=200,
        action="supplier.profile.updated", entity="supplier_profile", response_model=ProfileResponse,
        operation=lambda tenant_id: service.put_profile(conn, tenant_id, body.model_dump()),
    )


@router.get("/supplier/products", response_model=list[ProductResponse])
def list_products(actor: ActivePrincipal, conn: TenantDB) -> list[dict]:
    with _tenant(conn, actor) as tenant_id:
        return service.list_products(conn, tenant_id)


@router.post("/supplier/products", status_code=201, response_model=ProductResponse)
def create_product(body: ProductBody, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint="POST /supplier/products", body=body.model_dump(mode="json"), status=201,
        action="catalog.product.created", entity="catalog_product", response_model=ProductResponse,
        operation=lambda tenant_id: service.create_product(conn, tenant_id, body.model_dump(), trace=trace_id.get()),
    )


@router.patch("/supplier/products/{product_id}", response_model=ProductResponse)
def update_product(product_id: UUID, body: ProductPatch, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint=f"PATCH /supplier/products/{product_id}",
        body=body.model_dump(mode="json", exclude_unset=True), status=200,
        action="catalog.product.updated", entity="catalog_product", response_model=ProductResponse,
        operation=lambda tenant_id: service.update_product(
            conn, tenant_id, product_id, body.model_dump(exclude_unset=True), trace=trace_id.get(),
        ),
    )


@router.put("/supplier/products/{product_id}/tiers", response_model=ProductResponse)
def replace_tiers(
    product_id: UUID, body: TierReplacement, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey,
) -> dict:
    return _mutate(
        conn, actor, key, endpoint=f"PUT /supplier/products/{product_id}/tiers",
        body=body.model_dump(mode="json"), status=200,
        action="catalog.price_tiers.replaced", entity="catalog_product", response_model=ProductResponse,
        operation=lambda tenant_id: service.replace_tiers(
            conn, tenant_id, product_id, [tier.model_dump() for tier in body.tiers],
        ),
    )


@router.delete("/supplier/products/{product_id}", response_model=ProductResponse)
def archive_product(product_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint=f"DELETE /supplier/products/{product_id}", body={}, status=200,
        action="catalog.product.archived", entity="catalog_product", response_model=ProductResponse,
        operation=lambda tenant_id: service.archive_product(conn, tenant_id, product_id),
    )


@router.get("/suppliers/search", response_model=SearchResponse)
def search(
    request: Request, actor: ActivePrincipal, conn: TenantDB, q: Annotated[str, Query(max_length=160)] = "",
    category_code: CategoryCode | None = None, base_unit: BaseUnit | None = None,
    quantity: Quantity | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> dict:
    query = q.strip()
    filters = dict(category_code=category_code, base_unit=base_unit, quantity=quantity)
    embeddings = request.app.state.embeddings

    def keyword_results() -> dict:
        return {"mode": "trigram", "products": service.search_products(conn, query=query, limit=limit, **filters)}

    with _tenant(conn, actor, supply=False):
        if not query or embeddings is None or not service.has_ready_embeddings(conn, model=embeddings.model_key, **filters):
            return keyword_results()

    try:
        vector = embeddings.embed(query)
    except EmbeddingUnavailable:
        vector = None

    with _tenant(conn, actor, supply=False):
        if vector is not None:
            products = service.hybrid_products(
                conn, query=query, embedding=vector, model=embeddings.model_key, limit=limit, **filters,
            )
            if products:
                return {"mode": "hybrid", "products": products}
        return keyword_results()
