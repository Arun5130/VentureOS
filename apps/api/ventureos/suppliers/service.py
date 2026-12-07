"""Supplier-owned profile, catalog, and pricing operations."""
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.business import service as inventory


class SupplierProfileNotFound(Exception):
    """No supplier profile exists for the active tenant."""


class ProductNotFound(Exception):
    """The product is unavailable to the active supplier."""


class InvalidCatalogQuantity(Exception):
    """The catalog quantity or price is outside its allowed range."""


class StockBelowReservation(Exception):
    """Supplier stock cannot fall below the quantity already reserved."""


class InvalidPriceTiers(Exception):
    """Tier bounds must be positive and non-overlapping."""


_PRODUCT = """
    SELECT id, supplier_tenant_id, category_code, name, specs, base_unit, pack_size,
        moq, allocation_step, lead_time_days, on_hand, reserved_qty, on_hand - reserved_qty AS available,
        gst_rate, embedding_status, embedding_revision, search_text, archived_at
    FROM catalog_products
"""


def get_profile(conn: Connection, tenant_id: UUID) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute("SELECT * FROM supplier_profiles WHERE tenant_id = %s", (tenant_id,)).fetchone()
    if row is None:
        raise SupplierProfileNotFound
    return row


def put_profile(conn: Connection, tenant_id: UUID, values: dict) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            INSERT INTO supplier_profiles (tenant_id, display_name, description, address_text, latitude, longitude, gstin)
            VALUES (%(tenant_id)s, %(display_name)s, %(description)s, %(address_text)s, %(latitude)s, %(longitude)s, %(gstin)s)
            ON CONFLICT (tenant_id) DO UPDATE SET display_name = EXCLUDED.display_name,
                description = EXCLUDED.description, address_text = EXCLUDED.address_text,
                latitude = EXCLUDED.latitude, longitude = EXCLUDED.longitude, gstin = EXCLUDED.gstin,
                updated_at = clock_timestamp()
            RETURNING *
            """,
            values | {"tenant_id": tenant_id},
        ).fetchone()


def get_product(conn: Connection, tenant_id: UUID, product_id: UUID, *, lock: bool = False) -> dict:
    suffix = " FOR UPDATE" if lock else ""
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            _PRODUCT + " WHERE supplier_tenant_id = %s AND id = %s AND archived_at IS NULL" + suffix,
            (tenant_id, product_id),
        ).fetchone()
    if row is None:
        raise ProductNotFound
    return row


def _include_tiers(conn: Connection, products: list[dict]) -> list[dict]:
    by_id = {product["id"]: product | {"tiers": []} for product in products}
    if by_id:
        with conn.cursor(row_factory=dict_row) as cursor:
            for tier in cursor.execute("""
                SELECT id, product_id, min_qty, max_qty, unit_price FROM price_tiers
                WHERE product_id = ANY(%s) ORDER BY product_id, min_qty
            """, (list(by_id),)):
                by_id[tier["product_id"]]["tiers"].append(tier)
    return list(by_id.values())


def list_products(conn: Connection, tenant_id: UUID) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        products = cursor.execute(
            _PRODUCT + " WHERE supplier_tenant_id = %s AND archived_at IS NULL ORDER BY name, id", (tenant_id,)
        ).fetchall()
    return _include_tiers(conn, products)


def price_for_quantity(conn: Connection, product_id: UUID, quantity: Decimal) -> Decimal | None:
    """Use the tier containing the offered quantity, with an exclusive upper bound."""
    row = conn.execute("""
        SELECT unit_price FROM price_tiers WHERE product_id = %s AND min_qty <= %s
          AND (max_qty IS NULL OR %s < max_qty)
    """, (product_id, quantity, quantity)).fetchone()
    return row[0] if row is not None else None


def replace_tiers(conn: Connection, tenant_id: UUID, product_id: UUID, tiers: list[dict]) -> dict:
    ordered = sorted(tiers, key=lambda tier: tier["min_qty"])
    previous_max = None
    for index, tier in enumerate(ordered):
        minimum = inventory.ledger_quantity(tier["min_qty"])
        maximum = inventory.ledger_quantity(tier["max_qty"]) if tier["max_qty"] is not None else None
        price = tier["unit_price"]
        if minimum <= 0 or (maximum is not None and maximum <= minimum):
            raise InvalidPriceTiers
        if index and (previous_max is None or minimum < previous_max):
            raise InvalidPriceTiers
        if (not price.is_finite() or price <= 0 or price > Decimal("9999999999.9999")
                or price != price.quantize(Decimal("0.0001"))):
            raise InvalidPriceTiers
        previous_max = maximum

    with conn.transaction():
        product = get_product(conn, tenant_id, product_id, lock=True)
        conn.execute("DELETE FROM price_tiers WHERE product_id = %s", (product_id,))
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO price_tiers (id, product_id, min_qty, max_qty, unit_price) VALUES (%s, %s, %s, %s, %s)",
                [(uuid7(), product_id, tier["min_qty"], tier["max_qty"], tier["unit_price"]) for tier in ordered],
            )
        return _include_tiers(conn, [product])[0]


def _product_details(conn: Connection, values: dict) -> dict:
    category = values["category_code"]
    specs = inventory.validate_specs(conn, category, values["specs"])
    step = values["allocation_step"]
    if step is None:
        step, = conn.execute(
            "SELECT default_allocation_step FROM categories WHERE code = %s", (category,)
        ).fetchone()
    pack = values["pack_size"]
    pack_size = inventory.ledger_quantity(pack) if pack is not None else None
    moq = inventory.ledger_quantity(values["moq"])
    on_hand = inventory.ledger_quantity(values["on_hand"])
    step = inventory.ledger_quantity(step)
    if moq <= 0 or step <= 0 or on_hand < 0 or (pack_size is not None and pack_size <= 0):
        raise InvalidCatalogQuantity
    return values | {
        "specs": Jsonb(specs), "pack_size": pack_size, "moq": moq, "allocation_step": step, "on_hand": on_hand,
        "search_text": " ".join([values["name"], category, *(specs[key] for key in sorted(specs))]),
    }


def _emit_catalog_event(
    conn: Connection, event_type: str, product: dict, trace: str | None,
) -> None:
    conn.execute(
        "SELECT app_enqueue_outbox_event(%s, 'product', %s, %s, 1, %s, %s)",
        (
            product["embedding_revision"], product["id"], event_type,
            Jsonb({"product_id": str(product["id"]), "search_text": product["search_text"]}),
            Jsonb({"trace_id": trace} if trace else {}),
        ),
    )


def create_product(conn: Connection, tenant_id: UUID, values: dict, *, trace: str | None) -> dict:
    with conn.transaction():
        product_id = uuid7()
        details = _product_details(conn, values)
        conn.execute("""
            INSERT INTO catalog_products (
                id, supplier_tenant_id, category_code, name, specs, base_unit, pack_size, moq,
                allocation_step, lead_time_days, on_hand, gst_rate, search_text, embedding_revision
            ) VALUES (
                %(id)s, %(tenant_id)s, %(category_code)s, %(name)s, %(specs)s, %(base_unit)s, %(pack_size)s, %(moq)s,
                %(allocation_step)s, %(lead_time_days)s, %(on_hand)s, %(gst_rate)s, %(search_text)s, %(embedding_revision)s
            )
        """, details | {"id": product_id, "tenant_id": tenant_id, "embedding_revision": uuid7()})
        product = get_product(conn, tenant_id, product_id)
        _emit_catalog_event(conn, "catalog.product_created", product, trace)
        return _include_tiers(conn, [product])[0]


def update_product(
    conn: Connection, tenant_id: UUID, product_id: UUID, changes: dict, *, trace: str | None,
) -> dict:
    with conn.transaction():
        previous = get_product(conn, tenant_id, product_id, lock=True)
        if not changes:
            return _include_tiers(conn, [previous])[0]
        details = _product_details(conn, previous | changes)
        if details["on_hand"] < previous["reserved_qty"] or (
            previous["reserved_qty"] > 0 and details["base_unit"] != previous["base_unit"]
        ):
            raise StockBelowReservation
        text_changed = previous["search_text"] != details["search_text"]
        if text_changed:
            details["embedding_revision"] = uuid7()
        conn.execute("""
            UPDATE catalog_products SET category_code = %(category_code)s, name = %(name)s,
                specs = %(specs)s, base_unit = %(base_unit)s, pack_size = %(pack_size)s, moq = %(moq)s,
                allocation_step = %(allocation_step)s, lead_time_days = %(lead_time_days)s, on_hand = %(on_hand)s,
                gst_rate = %(gst_rate)s, search_text = %(search_text)s, embedding_revision = %(embedding_revision)s,
                updated_at = clock_timestamp()
            WHERE id = %(id)s AND supplier_tenant_id = %(supplier_tenant_id)s
        """, details)
        product = get_product(conn, tenant_id, product_id)
        if text_changed:
            _emit_catalog_event(conn, "catalog.product_updated", product, trace)
        return _include_tiers(conn, [product])[0]


def archive_product(conn: Connection, tenant_id: UUID, product_id: UUID) -> dict:
    with conn.transaction():
        product = get_product(conn, tenant_id, product_id, lock=True)
        archived_at, = conn.execute("""
            UPDATE catalog_products SET archived_at = statement_timestamp(), updated_at = statement_timestamp()
            WHERE id = %s RETURNING archived_at
        """, (product_id,)).fetchone()
        return _include_tiers(conn, [product | {"archived_at": archived_at}])[0]


def store_embedding(
    conn: Connection, *, product_id: UUID, tenant_id: UUID, revision: UUID, search_text: str,
    model: str, vector: str,
) -> None:
    conn.execute("""
        UPDATE catalog_products SET embedding = %s::vector, embedding_model = %s, embedding_status = 'ready'
        WHERE id = %s AND supplier_tenant_id = %s AND embedding_revision = %s AND search_text = %s
          AND archived_at IS NULL
    """, (vector, model, product_id, tenant_id, revision, search_text))


_SEARCH_FILTERS = """
    WHERE archived_at IS NULL
      AND (%(category)s::text IS NULL OR category_code = %(category)s)
      AND (%(unit)s::text IS NULL OR base_unit = %(unit)s)
      AND (%(quantity)s::numeric IS NULL OR (moq <= %(quantity)s AND on_hand - reserved_qty >= %(quantity)s))
"""


_KEYWORD_MATCH = "(search_text %% %(query)s OR search_text ILIKE %(pattern)s)"
_KEYWORD_ORDER = "similarity(search_text, %(query)s) DESC, id"
_VECTOR_MATCH = "embedding_status = 'ready' AND embedding_model = %(model)s AND embedding IS NOT NULL"
_VECTOR_ORDER = "embedding <=> %(embedding)s::vector, id"


def _search_args(
    query: str, category_code: str | None, base_unit: str | None, quantity: Decimal | None, limit: int,
) -> dict:
    pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if quantity is not None:
        quantity = inventory.ledger_quantity(quantity)
        if quantity <= 0:
            raise InvalidCatalogQuantity
    return {"query": query, "pattern": pattern, "category": category_code, "unit": base_unit,
            "quantity": quantity, "limit": limit}


def _marketplace_details(conn: Connection, results: list[dict]) -> list[dict]:
    if not results:
        return []
    tenant_ids = list({result["supplier_tenant_id"] for result in results})
    with conn.cursor(row_factory=dict_row) as cursor:
        profiles = {
            profile["tenant_id"]: profile for profile in cursor.execute(
                """
                SELECT tenant_id, display_name, address_text, latitude, longitude, verification_status
                FROM supplier_profiles WHERE tenant_id = ANY(%s)
                """,
                (tenant_ids,),
            )
        }
    return [
        product | {"supplier": profiles.get(product["supplier_tenant_id"])}
        for product in _include_tiers(conn, results)
    ]


def has_ready_embeddings(
    conn: Connection, *, category_code: str | None, base_unit: str | None,
    quantity: Decimal | None, model: str,
) -> bool:
    args = _search_args("", category_code, base_unit, quantity, 1) | {"model": model}
    exists, = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM catalog_products" + _SEARCH_FILTERS + f"""
            AND {_VECTOR_MATCH}
        )
        """, args,
    ).fetchone()
    return exists


def nearest_products(
    conn: Connection, *, embedding: str, model: str, category_code: str | None, base_unit: str | None,
    quantity: Decimal | None, limit: int,
) -> list[dict]:
    args = _search_args("", category_code, base_unit, quantity, limit) | {"model": model, "embedding": embedding}
    with conn.cursor(row_factory=dict_row) as cursor:
        results = cursor.execute(_PRODUCT + _SEARCH_FILTERS + f"""
            AND {_VECTOR_MATCH}
            ORDER BY {_VECTOR_ORDER} LIMIT %(limit)s
        """, args).fetchall()
    return _marketplace_details(conn, results)


def search_products(
    conn: Connection, *, query: str, category_code: str | None, base_unit: str | None,
    quantity: Decimal | None, limit: int,
) -> list[dict]:
    args = _search_args(query, category_code, base_unit, quantity, limit)
    with conn.cursor(row_factory=dict_row) as cursor:
        results = cursor.execute(_PRODUCT + _SEARCH_FILTERS + f"""
            AND {_KEYWORD_MATCH}
            ORDER BY {_KEYWORD_ORDER} LIMIT %(limit)s
        """, args).fetchall()
    return _marketplace_details(conn, results)


def hybrid_products(
    conn: Connection, *, query: str, embedding: str, model: str, category_code: str | None,
    base_unit: str | None, quantity: Decimal | None, limit: int,
) -> list[dict]:
    args = _search_args(query, category_code, base_unit, quantity, limit) | {"model": model, "embedding": embedding}
    # Rank the entire filtered set so changing the response limit preserves the ordering.
    sql = f"""
        WITH keywords AS (
            SELECT id, row_number() OVER (ORDER BY {_KEYWORD_ORDER}) AS keyword_rank
            FROM catalog_products {_SEARCH_FILTERS} AND {_KEYWORD_MATCH}
        ), semantic AS (
            SELECT id, row_number() OVER (ORDER BY {_VECTOR_ORDER}) AS semantic_rank
            FROM catalog_products {_SEARCH_FILTERS} AND {_VECTOR_MATCH}
        ), ranked AS (
            SELECT id, keyword_rank,
                coalesce(1.0 / (60 + keyword_rank), 0) + coalesce(1.0 / (60 + semantic_rank), 0) AS score
            FROM keywords FULL JOIN semantic USING (id)
            WHERE EXISTS (SELECT 1 FROM semantic)
        )
        {_PRODUCT} JOIN ranked USING (id)
        ORDER BY score DESC, keyword_rank NULLS LAST, id LIMIT %(limit)s
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        results = cursor.execute(sql, args).fetchall()
    return _marketplace_details(conn, results)


def quote_product_facts(conn: Connection, product_ids: list[UUID]) -> dict[UUID, dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return {
            row["id"]: row for row in cursor.execute("""
                SELECT p.id, p.category_code, p.base_unit, p.specs, p.moq, p.allocation_step,
                       p.on_hand - p.reserved_qty AS available,
                       s.verification_status
                FROM catalog_products p LEFT JOIN supplier_profiles s ON s.tenant_id = p.supplier_tenant_id
                WHERE p.id = ANY(%s) AND p.archived_at IS NULL
            """, (product_ids,))
        }


def reserve_individual_quote(conn: Connection, quote_id: UUID, po_id: UUID) -> str:
    result, = conn.execute("SELECT app_reserve_individual_quote(%s, %s)", (quote_id, po_id)).fetchone()
    return result


def consume_order_hold(conn: Connection, po_id: UUID) -> bool:
    consumed, = conn.execute("SELECT app_consume_order_hold(%s)", (po_id,)).fetchone()
    return consumed


def release_order_hold(conn: Connection, po_id: UUID, *, supply: bool) -> datetime | None:
    released_at, = conn.execute("SELECT app_release_order_hold(%s, %s)", (po_id, supply)).fetchone()
    return released_at


def pool_catalog(conn: Connection, pool: dict, excluded_buyers: list[UUID]) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT p.supplier_tenant_id, p.moq, p.specs
            FROM catalog_products p
            JOIN supplier_profiles s ON s.tenant_id = p.supplier_tenant_id
            JOIN tenants t ON t.id = p.supplier_tenant_id AND t.can_supply
            WHERE p.category_code = %s AND p.base_unit = %s AND p.archived_at IS NULL
              AND NOT (p.supplier_tenant_id = ANY(%s))
              AND app_haversine_km(s.latitude, s.longitude, %s, %s) <= %s
            ORDER BY p.moq, p.supplier_tenant_id
        """, (pool["category_code"], pool["base_unit"], excluded_buyers, pool["region_center_lat"],
              pool["region_center_lng"], pool["radius_km"])).fetchall()


def reserve_pool_stock(conn: Connection, quote: dict, pool_id: UUID, deadline: datetime) -> UUID | None:
    if not conn.execute("""
        UPDATE catalog_products SET reserved_qty = reserved_qty + %s
        WHERE id = %s AND supplier_tenant_id = %s AND archived_at IS NULL AND on_hand - reserved_qty >= %s
    """, (quote["quantity"], quote["product_id"], quote["supplier_tenant_id"], quote["quantity"])).rowcount:
        return None
    hold_id = uuid7()
    conn.execute("""
        INSERT INTO stock_holds (id, kind, supplier_tenant_id, product_id, reference_id, quantity, expires_at)
        VALUES (%s, 'pool_acceptance', %s, %s, %s, %s, %s)
    """, (hold_id, quote["supplier_tenant_id"], quote["product_id"], pool_id, quote["quantity"], deadline))
    return hold_id


def release_pool_stock(conn: Connection, hold_id: UUID, *, reason: str, convert: bool = False) -> None:
    row = conn.execute("""
        UPDATE stock_holds SET status = 'released', released_at = clock_timestamp(), release_reason = %s
        WHERE id = %s AND kind = 'pool_acceptance' AND status = 'active'
        RETURNING product_id, quantity
    """, (reason, hold_id)).fetchone()
    if row is None:
        raise RuntimeError("Pool acceptance hold unavailable")
    if not convert:
        conn.execute("UPDATE catalog_products SET reserved_qty = reserved_qty - %s WHERE id = %s", (row[1], row[0]))


def insert_pool_order_hold(conn: Connection, order_id: UUID, quote: dict, quantity: Decimal) -> None:
    conn.execute("""
        INSERT INTO stock_holds (id, kind, supplier_tenant_id, product_id, reference_id, quantity)
        VALUES (%s, 'po', %s, %s, %s, %s)
    """, (order_id, quote["supplier_tenant_id"], quote["product_id"], order_id, quantity))


def held_pool_product(conn: Connection, product_id: UUID) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT category_code, base_unit, specs
            FROM catalog_products WHERE id = %s FOR NO KEY UPDATE
        """, (product_id,)).fetchone()


def reorder_products(conn: Connection, item: dict) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("""
            SELECT p.id, p.supplier_tenant_id, p.name, p.moq, p.allocation_step, p.gst_rate,
                p.lead_time_days, p.on_hand - p.reserved_qty AS available, s.display_name AS supplier_name,
                coalesce(m.lead_time_count, 0) AS receipt_count, m.lead_time_sum_days
            FROM catalog_products p JOIN supplier_profiles s ON s.tenant_id = p.supplier_tenant_id
            JOIN tenants t ON t.id = p.supplier_tenant_id AND t.can_supply
            LEFT JOIN supplier_metrics m ON m.supplier_tenant_id = p.supplier_tenant_id
            WHERE p.supplier_tenant_id <> %s AND p.category_code = %s AND p.base_unit = %s
                AND p.archived_at IS NULL AND p.on_hand - p.reserved_qty >= p.moq
                AND NOT EXISTS (
                    SELECT 1 FROM category_spec_keys k WHERE k.category_code = p.category_code AND k.critical
                      AND p.specs->>k.key IS DISTINCT FROM %s::jsonb->>k.key
                )
            ORDER BY p.id
        """, (item["tenant_id"], item["category_code"], item["base_unit"], Jsonb(item["specs"]))).fetchall()
    return _include_tiers(conn, rows)
