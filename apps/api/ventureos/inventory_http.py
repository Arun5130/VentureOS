"""HTTP composition for buyer inventory."""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from psycopg import Connection
from pydantic import BaseModel, Field, StringConstraints, model_validator

from ventureos.business import consumption_csv, service
from ventureos.identity.http import ActivePrincipal, TenantDB
from ventureos.identity.service import set_identity_context
from ventureos.identity.sessions import MembershipRequired, Principal
from ventureos.platform import audit, idempotency
from ventureos.platform.observability import trace_id

router = APIRouter(tags=["inventory"])
BaseUnit = Literal["kg", "L", "unit"]
InputUnit = Literal["kg", "L", "unit", "g", "ml", "bag"]
MovementKind = Literal["receipt", "consumption", "adjustment"]
Quantity = Annotated[Decimal, Field(max_digits=20, decimal_places=6)]
ItemName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
CategoryCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


class ItemCreate(BaseModel):
    name: ItemName
    category_code: CategoryCode
    base_unit: BaseUnit
    specs: dict[str, str] = Field(default_factory=dict)
    pack_size: Quantity | None = None
    reorder_threshold: Quantity | None = None


class ItemEdit(BaseModel):
    name: ItemName | None = None
    category_code: CategoryCode | None = None
    base_unit: BaseUnit | None = None
    specs: dict[str, str] | None = None
    pack_size: Quantity | None = None
    reorder_threshold: Quantity | None = None

    @model_validator(mode="after")
    def validate_patch(self):
        for field in self.model_fields_set & {"name", "category_code", "base_unit", "specs"}:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ItemResponse(ItemCreate):
    id: UUID
    tenant_id: UUID
    quantity: Decimal
    negative_stock: bool
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class MovementCreate(BaseModel):
    kind: MovementKind
    quantity: Quantity
    unit: InputUnit
    note: str | None = Field(default=None, max_length=500)


class MovementResponse(BaseModel):
    id: UUID
    item_id: UUID
    kind: MovementKind
    quantity: Decimal
    base_unit: BaseUnit
    balance: Decimal
    negative_stock: bool
    note: str | None
    created_at: datetime
    occurred_at: datetime


class CsvContentTypeRequired(Exception):
    """The endpoint expects text/csv."""


class CsvRowResponse(BaseModel):
    line: int
    status: Literal["imported", "rejected"]
    movement_id: UUID | None = None
    error_code: str | None = None


class CsvImportResponse(BaseModel):
    imported: int
    rejected: int
    rows: list[CsvRowResponse]


async def read_consumption_csv(request: Request) -> bytes:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "text/csv":
        raise CsvContentTypeRequired
    buffer = bytearray()
    async for chunk in request.stream():
        if len(buffer) + len(chunk) > consumption_csv.MAX_BYTES:
            raise consumption_csv.CsvTooLarge
        buffer.extend(chunk)
    return bytes(buffer)


@contextmanager
def _buyer(conn: Connection, actor: Principal) -> Iterator[UUID]:
    tenant_id = actor.tenant_id
    if tenant_id is None or actor.role not in ("owner", "buyer"):
        raise MembershipRequired
    with conn.transaction():
        set_identity_context(conn, actor.user_id, tenant_id)
        if conn.execute("SELECT 1 FROM tenants WHERE id = %s AND can_buy", (tenant_id,)).fetchone() is None:
            raise MembershipRequired
        yield tenant_id


def _mutate(
    conn: Connection, actor: Principal, key: str, *, endpoint: str, body: dict, status: int,
    action: str, entity: str, response_model: type[BaseModel], operation: Callable[[UUID], dict],
) -> dict:
    with _buyer(conn, actor) as tenant_id:
        def execute() -> dict:
            row = operation(tenant_id)
            audit.record(conn, actor.user_id, tenant_id, "tenant_user", action, entity, row["id"])
            return response_model.model_validate(row).model_dump(mode="json")

        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=tenant_id, endpoint=endpoint,
            key=key, body=body, status=status, operation=execute,
        )


@router.get("/items", response_model=list[ItemResponse])
def list_items(actor: ActivePrincipal, conn: TenantDB) -> list[dict]:
    with _buyer(conn, actor):
        return service.list_items(conn)


@router.get("/items/{item_id}", response_model=ItemResponse)
def get_item(item_id: UUID, actor: ActivePrincipal, conn: TenantDB) -> dict:
    with _buyer(conn, actor):
        return service.get_item(conn, item_id)


@router.get("/inventory/low-stock", response_model=list[ItemResponse])
def low_stock(actor: ActivePrincipal, conn: TenantDB) -> list[dict]:
    with _buyer(conn, actor):
        return service.list_items(conn, low_stock=True)


@router.post("/items", status_code=201, response_model=ItemResponse)
def create_item(body: ItemCreate, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint="POST /items", body=body.model_dump(mode="json"), status=201,
        action="item.created", entity="item", response_model=ItemResponse,
        operation=lambda tenant_id: service.create_item(conn, tenant_id, body.model_dump()),
    )


@router.patch("/items/{item_id}", response_model=ItemResponse)
def update_item(item_id: UUID, body: ItemEdit, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint=f"PATCH /items/{item_id}", body=body.model_dump(mode="json", exclude_unset=True),
        status=200, action="item.updated", entity="item", response_model=ItemResponse,
        operation=lambda _: service.update_item(conn, item_id, body.model_dump(exclude_unset=True)),
    )


@router.post("/items/{item_id}/archive", response_model=ItemResponse)
def archive_item(item_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint=f"POST /items/{item_id}/archive", body={}, status=200,
        action="item.archived", entity="item", response_model=ItemResponse,
        operation=lambda _: service.archive_item(conn, item_id),
    )


@router.post("/items/{item_id}/movements", status_code=201, response_model=MovementResponse)
def record_movement(item_id: UUID, body: MovementCreate, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey) -> dict:
    return _mutate(
        conn, actor, key, endpoint=f"POST /items/{item_id}/movements", body=body.model_dump(mode="json"),
        status=201, action="stock.movement.recorded", entity="stock_movement", response_model=MovementResponse,
        operation=lambda _: service.record_movement(
            conn, item_id, actor.user_id, body.kind, body.quantity, body.unit, note=body.note, trace=trace_id.get(),
        ),
    )


@router.post(
    "/items/import-csv", response_model=CsvImportResponse,
    openapi_extra={"requestBody": {"required": True, "content": {"text/csv": {"schema": {"type": "string"}}}}},
)
def import_consumption(
    actor: ActivePrincipal, key: IdempotencyKey, raw: Annotated[bytes, Depends(read_consumption_csv)], conn: TenantDB,
) -> dict:
    with _buyer(conn, actor) as tenant_id:
        def execute() -> dict:
            rows = service.import_consumption(conn, tenant_id, actor.user_id, raw, trace=trace_id.get())
            imported = 0
            for row in rows:
                if row["status"] == "imported":
                    imported += 1
                    audit.record(conn, actor.user_id, tenant_id, "tenant_user", "stock.movement.recorded",
                                 "stock_movement", row["movement_id"])
            return CsvImportResponse.model_validate({
                "imported": imported, "rejected": len(rows) - imported, "rows": rows,
            }).model_dump(mode="json")

        return idempotency.execute(
            conn, user_id=actor.user_id, tenant_id=tenant_id, endpoint="POST /items/import-csv",
            key=key, body={"sha256": sha256(raw).hexdigest()}, status=200, operation=execute,
        )


class CategorySpec(BaseModel):
    key: str
    critical: bool
    allowed_values: list[str] | None


class CategoryResponse(BaseModel):
    code: str
    name: str
    specs: list[CategorySpec]


@router.get("/categories", response_model=list[CategoryResponse])
def categories(actor: ActivePrincipal, conn: TenantDB) -> list[dict]:
    if actor.tenant_id is None:
        raise MembershipRequired
    with conn.transaction():
        set_identity_context(conn, actor.user_id, actor.tenant_id)
        rows = conn.execute("""
            SELECT c.code, c.name, k.key, k.critical, k.allowed_values
            FROM categories c LEFT JOIN category_spec_keys k ON k.category_code = c.code
            ORDER BY c.name, c.code, k.key
        """)
        categories = {}
        for code, name, key, critical, allowed in rows:
            category = categories.setdefault(code, {"code": code, "name": name, "specs": []})
            if key is not None:
                category["specs"].append({"key": key, "critical": critical, "allowed_values": allowed})
        return list(categories.values())
