"""Buyer inventory operations and the stock ledger."""
from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP
import re
from unicodedata import normalize
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.business import consumption_csv
from ventureos.business.units import InvalidQuantity, ledger_quantity, to_base_quantity


MAX_ORDER_TOTAL = Decimal("999999999999.99")


def order_amounts(quantity: Decimal, unit_price: Decimal, gst_rate: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """Calculate INR amounts with the purchase order's line-level GST rounding."""
    cent = Decimal("0.01")
    net = (quantity * unit_price).quantize(cent, rounding=ROUND_HALF_UP)
    tax = (net * gst_rate / 100).quantize(cent, rounding=ROUND_HALF_UP)
    return net, tax, net + tax


class ItemNotFound(Exception):
    """The item is missing or archived."""


class InvalidSpecs(Exception):
    """The category or its specifications are invalid."""


class ItemUnitLocked(Exception):
    """An item with ledger history must retain its base unit."""


_ITEM = """
    SELECT i.id, i.tenant_id, i.category_code, i.name, i.specs, i.base_unit,
        i.pack_size, i.reorder_threshold, i.archived_at, i.created_at, i.updated_at,
        l.quantity, (l.quantity < 0) AS negative_stock
    FROM items i JOIN inventory_levels l ON (l.tenant_id, l.item_id) = (i.tenant_id, i.id)
"""


def get_item(conn: Connection, item_id: UUID, *, lock: bool = False, include_archived: bool = False) -> dict:
    active_filter = "" if include_archived else " AND i.archived_at IS NULL"
    if lock and conn.execute(
        "SELECT 1 FROM items i WHERE i.id = %s" + active_filter + " FOR UPDATE", (item_id,)
    ).fetchone() is None:
        raise ItemNotFound
    # A separate statement reads the latest cache if the item lock had to wait.
    with conn.cursor(row_factory=dict_row) as cursor:
        item = cursor.execute(_ITEM + " WHERE i.id = %s" + active_filter, (item_id,)).fetchone()
    if item is None:
        raise ItemNotFound
    return item


def match_active_item_name(conn: Connection, tenant_id: UUID, name: str) -> list[dict]:
    """Return at most two exact matches so a buyer must resolve ambiguous names."""
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT i.id, i.base_unit, t.timezone FROM items i JOIN tenants t ON i.tenant_id = t.id
            WHERE i.tenant_id = %s AND lower(i.name) = lower(%s) AND i.archived_at IS NULL
            ORDER BY i.id LIMIT 2 FOR UPDATE OF i
        """, (tenant_id, name)).fetchall()


def list_items(conn: Connection, *, low_stock: bool = False) -> list[dict]:
    low_stock_filter = " AND (l.quantity < 0 OR l.quantity <= i.reorder_threshold)" if low_stock else ""
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            _ITEM + " WHERE i.archived_at IS NULL" + low_stock_filter + " ORDER BY i.name, i.id"
        ).fetchall()


def _enum_key(value: str) -> str:
    return re.sub(r"[\s_-]+", "-", normalize("NFKC", value).strip().casefold())


def validate_specs(conn: Connection, category: str, specs: dict[str, str]) -> dict[str, str]:
    if conn.execute("SELECT 1 FROM categories WHERE code = %s", (category,)).fetchone() is None:
        raise InvalidSpecs
    rules = {
        key: (critical, allowed)
        for key, critical, allowed in conn.execute(
            "SELECT key, critical, allowed_values FROM category_spec_keys WHERE category_code = %s", (category,)
        )
    }
    if specs.keys() - rules.keys() or any(critical and key not in specs for key, (critical, _) in rules.items()):
        raise InvalidSpecs
    canonical = {}
    for key, value in specs.items():
        critical, allowed = rules[key]
        if critical:
            accepted = {_enum_key(entry): entry for entry in allowed}
            match = accepted.get(_enum_key(value))
            if match is None:
                raise InvalidSpecs
            canonical[key] = match
        else:
            canonical[key] = value.strip()
    return canonical


def _details(conn: Connection, values: dict) -> tuple:
    specs = validate_specs(conn, values["category_code"], values["specs"])
    pack_size = values["pack_size"]
    threshold = values["reorder_threshold"]
    if pack_size is not None:
        pack_size = ledger_quantity(pack_size)
        if pack_size <= 0:
            raise InvalidQuantity
    if threshold is not None:
        threshold = ledger_quantity(threshold)
    search_text = " ".join([values["name"], *[specs[key] for key in sorted(specs)]])
    return (
        values["category_code"], values["name"], Jsonb(specs), values["base_unit"],
        pack_size, threshold, search_text,
    )


def create_item(conn: Connection, tenant_id: UUID, values: dict) -> dict:
    with conn.transaction():
        item_id = uuid7()
        conn.execute(
            """
            INSERT INTO items
                (id, tenant_id, category_code, name, specs, base_unit, pack_size, reorder_threshold, search_text)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (item_id, tenant_id, *_details(conn, values)),
        )
        conn.execute("INSERT INTO inventory_levels (item_id, tenant_id) VALUES (%s, %s)", (item_id, tenant_id))
        return get_item(conn, item_id)


def update_item(conn: Connection, item_id: UUID, changes: dict) -> dict:
    with conn.transaction():
        item = get_item(conn, item_id, lock=True)
        values = item | changes
        if values["base_unit"] != item["base_unit"] and conn.execute(
            "SELECT 1 FROM stock_movements WHERE item_id = %s LIMIT 1", (item_id,)
        ).fetchone():
            raise ItemUnitLocked
        if not changes:
            return item
        conn.execute(
            """
            UPDATE items SET category_code = %s, name = %s, specs = %s, base_unit = %s,
                pack_size = %s, reorder_threshold = %s, search_text = %s, updated_at = clock_timestamp()
            WHERE id = %s
            """,
            (*_details(conn, values), item_id),
        )
        return get_item(conn, item_id)


def archive_item(conn: Connection, item_id: UUID) -> dict:
    with conn.transaction():
        item = get_item(conn, item_id, lock=True)
        archived_at, updated_at = conn.execute(
            """
            UPDATE items SET archived_at = statement_timestamp(), updated_at = statement_timestamp()
            WHERE id = %s RETURNING archived_at, updated_at
            """,
            (item_id,),
        ).fetchone()
        return item | {"archived_at": archived_at, "updated_at": updated_at}


def record_movement(
    conn: Connection, item_id: UUID, user_id: UUID, kind: str, quantity: Decimal, unit: str, *,
    note: str | None = None, trace: str | None = None,
    reference_type: str | None = None, reference_id: UUID | None = None, occurred_at: datetime | None = None,
) -> dict:
    with conn.transaction():
        order_receipt = kind == "receipt" and reference_type == "purchase_order" and reference_id is not None
        item = get_item(conn, item_id, lock=True, include_archived=order_receipt)
        canonical = to_base_quantity(quantity, unit, base_unit=item["base_unit"], pack_size=item["pack_size"])
        if canonical == 0 or (kind == "receipt" and canonical < 0) or (kind == "consumption" and canonical > 0):
            raise InvalidQuantity
        balance = ledger_quantity(item["quantity"] + canonical)
        movement_id = uuid7()
        created_at, movement_date = conn.execute(
            """
            INSERT INTO stock_movements
                (id, tenant_id, item_id, kind, quantity, note, created_by, trace_id, reference_type, reference_id,
                 occurred_at, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now()), clock_timestamp())
            RETURNING created_at, occurred_at
            """,
            (movement_id, item["tenant_id"], item_id, kind, canonical, note, user_id, trace,
             reference_type, reference_id, occurred_at),
        ).fetchone()
        conn.execute(
            "UPDATE inventory_levels SET quantity = %s, updated_at = clock_timestamp() WHERE item_id = %s",
            (balance, item_id),
        )
        conn.execute(
            "SELECT app_enqueue_outbox_event(%s, 'item', %s, 'stock.movement_recorded', 1, %s, %s)",
            (
                uuid7(), item_id, Jsonb({
                    "item_id": str(item_id), "movement_id": str(movement_id), "kind": kind,
                    "quantity": str(canonical), "base_unit": item["base_unit"],
                    "occurred_at": movement_date.astimezone(UTC).isoformat(),
                }),
                Jsonb({"trace_id": trace} if trace is not None else {}),
            ),
        )
    return {
        "id": movement_id, "item_id": item_id, "kind": kind, "quantity": canonical, "base_unit": item["base_unit"],
        "balance": balance, "negative_stock": balance < 0, "note": note,
        "created_at": created_at, "occurred_at": movement_date,
    }


def import_consumption(
    conn: Connection, tenant_id: UUID, user_id: UUID, raw: bytes, *, trace: str | None = None,
) -> list[dict]:
    with conn.transaction():
        timezone, = conn.execute("SELECT timezone FROM tenants WHERE id = %s", (tenant_id,)).fetchone()
        rows = consumption_csv.parse(raw, ZoneInfo(timezone), datetime.now(UTC))
        report = {
            row.line: {"line": row.line, "status": "rejected", "error_code": row.error}
            for row in rows if isinstance(row, consumption_csv.RejectedRow)
        }
        valid = [row for row in rows if isinstance(row, consumption_csv.ConsumptionRow)]
        # Each import acquires its item locks in the same order.
        for row in sorted(valid, key=lambda entry: entry.item_id):
            result = {"line": row.line, "status": "rejected"}
            try:
                movement = record_movement(
                    conn, row.item_id, user_id, "consumption", -row.quantity, row.unit,
                    trace=trace, occurred_at=row.occurred_at,
                )
            except ItemNotFound:
                result["error_code"] = "ITEM_NOT_FOUND"
            except InvalidQuantity:
                result["error_code"] = "INVALID_QUANTITY"
            else:
                result.update(status="imported", movement_id=movement["id"])
            report[row.line] = result
        return [report[line] for line in sorted(report)]


def planning_items(conn: Connection) -> list[tuple[UUID, UUID]]:
    return conn.execute("""
        SELECT i.tenant_id, i.id FROM items i JOIN tenants t ON t.id = i.tenant_id
        WHERE i.archived_at IS NULL AND t.can_buy ORDER BY i.id
    """).fetchall()


def planning_item(conn: Connection, tenant_id: UUID, item_id: UUID) -> dict | None:
    if conn.execute("""
        SELECT 1 FROM items WHERE tenant_id = %s AND id = %s AND archived_at IS NULL FOR SHARE SKIP LOCKED
    """, (tenant_id, item_id)).fetchone() is None:
        return None
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT i.id, i.tenant_id, i.name, i.base_unit, i.category_code, i.specs, t.timezone, l.quantity
            FROM items i JOIN tenants t ON t.id = i.tenant_id
            JOIN inventory_levels l ON (l.tenant_id, l.item_id) = (i.tenant_id, i.id)
            WHERE i.tenant_id = %s AND i.id = %s AND i.archived_at IS NULL AND t.can_buy
        """, (tenant_id, item_id)).fetchone()


def weekly_consumption(
    conn: Connection, tenant_id: UUID, item_id: UUID, timezone: str, *,
    start: datetime, cutoff: datetime, known_at: datetime,
) -> dict:
    return dict(conn.execute("""
        SELECT date_trunc('week', occurred_at AT TIME ZONE %s)::date AS week, -sum(quantity)
        FROM stock_movements
        WHERE tenant_id = %s AND item_id = %s AND kind = 'consumption'
          AND occurred_at >= %s AND occurred_at < %s AND created_at <= %s
        GROUP BY week ORDER BY week
    """, (timezone, tenant_id, item_id, start, cutoff, known_at)))


def planning_movement_recorded_at(conn: Connection, tenant_id: UUID, item_id: UUID, movement_id: UUID) -> datetime | None:
    row = conn.execute("""
        SELECT created_at FROM stock_movements WHERE tenant_id = %s AND item_id = %s AND id = %s
    """, (tenant_id, item_id, movement_id)).fetchone()
    return row[0] if row else None
