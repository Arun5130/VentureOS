"""Individual buyer RFQs and supplier quote revisions."""
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.business import service as inventory
from ventureos.procurement import scoring
from ventureos.procurement.terms import ResolvedTerms, RfqCreate
from ventureos.suppliers import service as catalog


_RESPONSE_WINDOW = timedelta(days=7)
_QUOTE_VALIDITY = timedelta(days=7)


class RfqNotFound(Exception):
    """The request is unavailable to the current participant."""


class RfqClosed(Exception):
    """The request is no longer accepting changes."""


class InvalidRequestTerms(Exception):
    """The request deadline or invitation targets are invalid."""


class QuoteNotFound(Exception):
    """The quote is unavailable to the current supplier."""


class QuoteExists(Exception):
    """The supplier must revise its existing quote."""


class QuoteSuperseded(Exception):
    """The quote is no longer the current revision."""


class InvalidQuoteTerms(Exception):
    """The product, quantity, or timing is incompatible with the request."""


def _event(
    conn: Connection, event: str, aggregate_id: UUID, payload: dict, trace: str | None, *, event_id: UUID | None = None,
) -> None:
    conn.execute(
        "SELECT app_enqueue_outbox_event(%s, %s, %s, %s, 1, %s, %s)",
        (event_id or uuid7(), event.split(".")[0], aggregate_id, event, Jsonb(payload),
         Jsonb({"trace_id": trace} if trace else {})),
    )


def _lock_rfq(conn: Connection, rfq_id: UUID) -> None:
    # Quote writers share this lock with buyer transitions without gaining RFQ write privileges.
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"rfq:{rfq_id}",))


def _now(conn: Connection) -> datetime:
    now, = conn.execute("SELECT clock_timestamp()").fetchone()
    return now


def _rfq(conn: Connection, rfq_id: UUID, *, buyer_id: UUID | None = None) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute("""
            SELECT * FROM rfqs WHERE id = %s AND (%s::uuid IS NULL OR tenant_id = %s)
        """, (rfq_id, buyer_id, buyer_id)).fetchone()
    if row is None:
        raise RfqNotFound
    return row


def _quotes(conn: Connection, rfq_ids: list[UUID], supplier_id: UUID | None = None) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT * FROM quotes
            WHERE rfq_id = ANY(%s) AND (%s::uuid IS NULL OR supplier_tenant_id = %s)
            ORDER BY rfq_id, supplier_tenant_id, version DESC
        """, (rfq_ids, supplier_id, supplier_id)).fetchall()


def list_buyer_rfqs(conn: Connection, buyer_id: UUID, *, limit: int, offset: int) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT id, buyer_item_id, category_code, base_unit, quantity, status, response_deadline
            FROM rfqs WHERE tenant_id = %s ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
        """, (buyer_id, limit, offset)).fetchall()


def buyer_rfq(conn: Connection, buyer_id: UUID, rfq_id: UUID) -> dict:
    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    supplier_ids = [
        supplier_id for supplier_id, in conn.execute("""
            SELECT supplier_tenant_id FROM rfq_invitations WHERE rfq_id = %s ORDER BY supplier_tenant_id
        """, (rfq_id,))
    ]
    with conn.cursor(row_factory=dict_row) as cursor:
        counters = cursor.execute("""
            SELECT * FROM counter_recommendations WHERE rfq_id = %s ORDER BY created_at DESC, id
        """, (rfq_id,)).fetchall()
    return rfq | {"supplier_tenant_ids": supplier_ids, "quotes": _quotes(conn, [rfq_id]), "counter_recommendations": counters}


def supplier_rfqs(conn: Connection, supplier_id: UUID) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("""
            SELECT r.* FROM rfqs r JOIN rfq_invitations i ON i.rfq_id = r.id
            WHERE i.supplier_tenant_id = %s AND r.status <> 'draft'
            ORDER BY r.created_at DESC, r.id
        """, (supplier_id,)).fetchall()
    requests = {row["id"]: row | {"quotes": [], "counter_offers": []} for row in rows}
    if requests:
        for quote in _quotes(conn, list(requests), supplier_id):
            requests[quote["rfq_id"]]["quotes"].append(quote)
        with conn.cursor(row_factory=dict_row) as cursor:
            for offer in cursor.execute("""
                SELECT * FROM app_sent_counter_offers(%s) ORDER BY sent_at DESC, id
            """, (list(requests),)):
                requests[offer["rfq_id"]]["counter_offers"].append(offer)
    return list(requests.values())


def draft_terms(conn: Connection, request: RfqCreate) -> ResolvedTerms:
    if request.needed_by <= _now(conn):
        raise InvalidRequestTerms
    return ResolvedTerms(**(request.model_dump() | {"scoring_weights": request.scoring_weights or scoring.DEFAULT_WEIGHTS}))


def create_rfq(conn: Connection, buyer_id: UUID, user_id: UUID, terms: dict) -> dict:
    item = inventory.get_item(conn, terms["buyer_item_id"], lock=True)
    now = _now(conn)
    if terms["needed_by"] <= now:
        raise InvalidRequestTerms
    weights = terms.get("scoring_weights") or scoring.DEFAULT_WEIGHTS
    scoring.validate_weights(weights)
    rfq_id = uuid7()
    conn.execute("""
        INSERT INTO rfqs (id, tenant_id, buyer_item_id, created_by, category_code, specs, base_unit,
                          quantity, budget_unit_price, needed_by, response_deadline, scoring_weights)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (rfq_id, buyer_id, item["id"], user_id, item["category_code"], Jsonb(item["specs"]), item["base_unit"],
          terms["quantity"], terms["budget_unit_price"], terms["needed_by"], now + _RESPONSE_WINDOW,
          Jsonb({key: str(weight) for key, weight in weights.items()})))
    return buyer_rfq(conn, buyer_id, rfq_id)


def invite_suppliers(conn: Connection, buyer_id: UUID, rfq_id: UUID, supplier_ids: list[UUID], *, trace: str | None) -> dict:
    _lock_rfq(conn, rfq_id)
    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    now = _now(conn)
    if rfq["status"] not in ("open", "draft") or (
        rfq["status"] == "open" and rfq["response_deadline"] <= now
    ):
        raise RfqClosed
    if rfq["needed_by"] <= now:
        raise InvalidRequestTerms

    invites = set(supplier_ids)
    eligible, = conn.execute("""
        SELECT bool_and(app_can_invite_supplier(supplier_id))
        FROM unnest(%s::uuid[]) AS supplied(supplier_id)
    """, (list(invites),)).fetchone()
    if not eligible:
        raise InvalidRequestTerms

    for supplier_id in sorted(invites):
        conn.execute("""
            INSERT INTO rfq_invitations (id, rfq_id, supplier_tenant_id) VALUES (%s, %s, %s)
            ON CONFLICT (rfq_id, supplier_tenant_id) DO NOTHING
        """, (uuid7(), rfq_id, supplier_id))
    if rfq["status"] == "draft":
        conn.execute("""
            UPDATE rfqs SET status = 'open', response_deadline = %s, updated_at = %s WHERE id = %s
        """, (now + _RESPONSE_WINDOW, now, rfq_id))
        _event(conn, "rfq.opened", rfq_id, {"rfq_id": str(rfq_id)}, trace)
    return buyer_rfq(conn, buyer_id, rfq_id)


def cancel_rfq(conn: Connection, buyer_id: UUID, rfq_id: UUID, *, trace: str | None) -> dict:
    _lock_rfq(conn, rfq_id)
    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    if rfq["status"] not in ("draft", "open") or (
        rfq["status"] == "open" and rfq["response_deadline"] <= _now(conn)
    ):
        raise RfqClosed
    conn.execute("""
        UPDATE rfqs SET status = 'cancelled', closed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s
    """, (rfq_id,))
    _event(conn, "rfq.closed", rfq_id, {"rfq_id": str(rfq_id), "status": "cancelled"}, trace)
    return buyer_rfq(conn, buyer_id, rfq_id)


def _quote(conn: Connection, supplier_id: UUID, quote_id: UUID) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT * FROM quotes WHERE id = %s AND supplier_tenant_id = %s", (quote_id, supplier_id),
        ).fetchone()
    if row is None:
        raise QuoteNotFound
    return row


def submit_quote(
    conn: Connection, supplier_id: UUID, user_id: UUID, rfq_id: UUID, terms: dict, *,
    trace: str | None, previous_id: UUID | None = None,
) -> dict:
    _lock_rfq(conn, rfq_id)
    rfq = _rfq(conn, rfq_id)
    if not conn.execute("SELECT app_is_rfq_supplier(%s)", (rfq_id,)).fetchone()[0]:
        raise RfqNotFound
    now = _now(conn)
    if rfq["status"] != "open" or rfq["response_deadline"] <= now:
        raise RfqClosed

    with conn.cursor(row_factory=dict_row) as cursor:
        latest = cursor.execute("""
            SELECT * FROM quotes WHERE rfq_id = %s AND supplier_tenant_id = %s ORDER BY version DESC LIMIT 1
        """, (rfq_id, supplier_id)).fetchone()
    version = 1
    if previous_id is not None:
        if latest is None or latest["id"] != previous_id or latest["status"] != "active":
            raise QuoteSuperseded
        version = latest["version"] + 1
        terms = latest | {"valid_until": None} | terms
    elif latest is not None:
        raise QuoteExists

    product = catalog.get_product(conn, supplier_id, terms["product_id"], lock=True)
    valid_until = terms["valid_until"] or now + _QUOTE_VALIDITY
    if (
        product["category_code"] != rfq["category_code"] or product["base_unit"] != rfq["base_unit"]
        or terms["quantity"] < product["moq"]
        or terms["delivery_by"] <= now or valid_until <= now
    ):
        raise InvalidQuoteTerms

    if previous_id is not None:
        conn.execute("""
            UPDATE quotes SET status = 'superseded', superseded_at = %s WHERE id = %s
        """, (now, previous_id))
        _event(conn, "quote.superseded", previous_id, {"rfq_id": str(rfq_id)}, trace)
    quote_id = uuid7()
    conn.execute("""
        INSERT INTO quotes (id, rfq_id, supplier_tenant_id, product_id, version, unit_price, gst_rate,
                            quantity, lead_time_days, delivery_by, valid_until, message, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (quote_id, rfq_id, supplier_id, product["id"], version, terms["unit_price"], product["gst_rate"],
          terms["quantity"], terms["lead_time_days"], terms["delivery_by"], valid_until, terms["message"], user_id))
    _event(conn, "quote.submitted", quote_id, {"rfq_id": str(rfq_id), "version": version}, trace)
    return _quote(conn, supplier_id, quote_id)


def revise_quote(
    conn: Connection, supplier_id: UUID, user_id: UUID, quote_id: UUID, terms: dict, *, trace: str | None,
) -> dict:
    previous = _quote(conn, supplier_id, quote_id)
    return submit_quote(conn, supplier_id, user_id, previous["rfq_id"], terms, trace=trace, previous_id=quote_id)


class QuoteExpired(Exception):
    """The offer validity window has expired."""


class QuoteIneligible(Exception):
    """The current quote terms cannot fulfill the request."""


class InsufficientStock(Exception):
    """The supplier no longer has enough stock to accept the quote."""


class PurchaseOrderNotFound(Exception):
    """The order is unavailable to the current participant."""


def _expire(conn: Connection, rfq_id: UUID) -> bool:
    return conn.execute("""
        UPDATE rfqs SET status = 'closed_expired', closed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s AND status = 'open' AND response_deadline <= clock_timestamp()
    """, (rfq_id,)).rowcount == 1


def close_rfq(conn: Connection, buyer_id: UUID, rfq_id: UUID, *, trace: str | None) -> dict:
    _lock_rfq(conn, rfq_id)
    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    if rfq["status"] == "closed_expired":
        return buyer_rfq(conn, buyer_id, rfq_id)
    if not _expire(conn, rfq_id):
        raise RfqClosed
    _event(conn, "rfq.closed", rfq_id, {"rfq_id": str(rfq_id), "status": "closed_expired"}, trace)
    return buyer_rfq(conn, buyer_id, rfq_id)


def expire_due_rfqs(conn: Connection) -> None:
    due = conn.execute("""
        SELECT id, tenant_id FROM rfqs WHERE status = 'open' AND response_deadline <= statement_timestamp()
        ORDER BY response_deadline, id LIMIT 100
    """).fetchall()
    for rfq_id, tenant_id in due:
        with conn.transaction():
            locked, = conn.execute(
                "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (f"rfq:{rfq_id}",),
            ).fetchone()
            if locked and _expire(conn, rfq_id):
                conn.execute("""
                    INSERT INTO outbox_events (id, aggregate_type, aggregate_id, event_type, tenant_id, payload)
                    VALUES (%s, 'rfq', %s, 'rfq.closed', %s, %s)
                """, (uuid7(), rfq_id, tenant_id, Jsonb({"rfq_id": str(rfq_id), "status": "closed_expired"})))


def _critical_keys(conn: Connection, category_code: str) -> set[str]:
    return {
        key for key, in conn.execute("""
            SELECT key FROM category_spec_keys WHERE category_code = %s AND critical
        """, (category_code,))
    }


def compare_quotes(conn: Connection, buyer_id: UUID, rfq_id: UUID) -> dict:
    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    quotes = _quotes(conn, [rfq_id])
    products = catalog.quote_product_facts(conn, [quote["product_id"] for quote in quotes])
    metrics = {
        supplier: (on_time, total) for supplier, on_time, total in conn.execute("""
            SELECT supplier_tenant_id, on_time_full_receipts, terminal_outcomes FROM supplier_metrics
            WHERE supplier_tenant_id = ANY(%s)
        """, ([quote["supplier_tenant_id"] for quote in quotes],))
    }
    return scoring.rank_quotes(rfq, quotes, products, metrics, _critical_keys(conn, rfq["category_code"]), _now(conn))


def list_orders(
    conn: Connection, tenant_id: UUID, *, buy: bool, supply: bool, limit: int, offset: int,
) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("""
            SELECT p.* FROM purchase_orders p JOIN tenants t ON t.id = %(tenant)s
            WHERE (%(buy)s AND t.can_buy AND p.buyer_tenant_id = t.id)
               OR (%(supply)s AND t.can_supply AND p.supplier_tenant_id = t.id)
            ORDER BY p.created_at DESC, p.id DESC LIMIT %(limit)s OFFSET %(offset)s
        """, {"tenant": tenant_id, "buy": buy, "supply": supply, "limit": limit, "offset": offset}).fetchall()
    for row in rows:
        if row["buyer_tenant_id"] != tenant_id:
            row["buyer_item_id"] = None
    return rows


def get_order(conn: Connection, po_id: UUID) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        order = cursor.execute("SELECT * FROM purchase_orders WHERE id = %s", (po_id,)).fetchone()
    if order is None:
        raise PurchaseOrderNotFound
    return order


def _buyer_quote(conn: Connection, buyer_id: UUID, quote_id: UUID) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        quote = cursor.execute("""
            SELECT q.* FROM quotes q JOIN rfqs r ON r.id = q.rfq_id WHERE q.id = %s AND r.tenant_id = %s
        """, (quote_id, buyer_id)).fetchone()
    if quote is None:
        raise QuoteNotFound
    return quote


def _order_totals(quote: dict) -> tuple[Decimal, Decimal, Decimal]:
    cent = Decimal("0.01")
    net = (quote["unit_price"] * quote["quantity"]).quantize(cent, rounding=ROUND_HALF_UP)
    tax = (net * quote["gst_rate"] / 100).quantize(cent, rounding=ROUND_HALF_UP)
    total = net + tax
    if total >= Decimal("1000000000000"):
        raise QuoteIneligible
    return net, tax, total


def accept_quote(conn: Connection, buyer_id: UUID, quote_id: UUID, *, trace: str | None) -> dict:
    rfq_id = _buyer_quote(conn, buyer_id, quote_id)["rfq_id"]
    _lock_rfq(conn, rfq_id)
    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    quote = _buyer_quote(conn, buyer_id, quote_id)
    now = _now(conn)
    if rfq["status"] != "open" or rfq["response_deadline"] <= now:
        raise RfqClosed
    if quote["status"] != "active":
        raise QuoteSuperseded
    if quote["valid_until"] <= now:
        raise QuoteExpired

    item = inventory.get_item(conn, rfq["buyer_item_id"], lock=True)
    if (item["category_code"], item["base_unit"]) != (rfq["category_code"], rfq["base_unit"]):
        raise QuoteIneligible
    net, tax, total = _order_totals(quote)
    po_id = uuid7()
    result = catalog.reserve_individual_quote(conn, quote_id, po_id)
    failure_types = {
        "missing": QuoteNotFound, "closed": RfqClosed, "stale": QuoteExpired, "unavailable": InsufficientStock,
    }
    if result != "reserved":
        raise failure_types[result]

    # The reservation holds the product row lock while eligibility is rechecked.
    products = catalog.quote_product_facts(conn, [quote["product_id"]])
    reasons = scoring.rejection_reasons(
        rfq, quote, products.get(quote["product_id"]), _critical_keys(conn, rfq["category_code"]), _now(conn),
    )
    if reasons:
        raise {"RFQ_CLOSED": RfqClosed, "QUOTE_INACTIVE": QuoteExpired}.get(reasons[0], QuoteIneligible)

    conn.execute("""
        INSERT INTO purchase_orders (id, quote_id, rfq_id, buyer_tenant_id, buyer_item_id, supplier_tenant_id,
                                     product_id, quantity, unit_price, gst_rate, line_net, line_tax, line_total,
                                     delivery_deadline)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (po_id, quote_id, rfq_id, buyer_id, item["id"], quote["supplier_tenant_id"], quote["product_id"],
          quote["quantity"], quote["unit_price"], quote["gst_rate"], net, tax, total, quote["delivery_by"]))
    with conn.cursor() as cursor:
        superseded = cursor.execute("""
            UPDATE quotes SET status = 'superseded', superseded_at = clock_timestamp()
            WHERE rfq_id = %s AND id <> %s AND status = 'active' RETURNING id
        """, (rfq_id, quote_id)).fetchall()
    for losing_id, in superseded:
        _event(conn, "quote.superseded", losing_id, {"rfq_id": str(rfq_id)}, trace)
    conn.execute("UPDATE quotes SET status = 'accepted' WHERE id = %s", (quote_id,))
    conn.execute("""
        UPDATE rfqs SET status = 'accepted', accepted_quote_id = %s,
                        closed_at = clock_timestamp(), updated_at = clock_timestamp()
        WHERE id = %s
    """, (quote_id, rfq_id))
    _event(conn, "quote.accepted", quote_id, {"rfq_id": str(rfq_id), "po_id": str(po_id)}, trace)
    _event(conn, "po.created", po_id, {"rfq_id": str(rfq_id), "quote_id": str(quote_id)}, trace)
    _event(conn, "rfq.closed", rfq_id, {"rfq_id": str(rfq_id), "status": "accepted"}, trace)
    return get_order(conn, po_id)


class PurchaseOrderNotReceivable(Exception):
    """The order cannot be received in its current state."""


class ReceiptItemMismatch(Exception):
    """The buyer item no longer matches the order's inventory unit or category."""


class OrderHoldUnavailable(Exception):
    """The order does not have a matching active stock reservation."""


class PurchaseOrderNotCancellable(Exception):
    """The order cannot be cancelled in its current state."""


def _lock_party_order(
    conn: Connection, po_id: UUID, tenant_id: UUID, *, supply: bool,
    states: tuple[str, ...], invalid_state: type[Exception],
) -> dict:
    party = "supplier_tenant_id" if supply else "buyer_tenant_id"
    sql = f"SELECT * FROM purchase_orders WHERE id = %s AND {party} = %s"
    with conn.cursor(row_factory=dict_row) as cursor:
        order = cursor.execute(sql + " AND status = ANY(%s) FOR UPDATE", (po_id, tenant_id, list(states))).fetchone()
        if order is not None:
            return order
        if cursor.execute(sql, (po_id, tenant_id)).fetchone() is None:
            raise PurchaseOrderNotFound
        raise invalid_state


def receive_order(
    conn: Connection, buyer_id: UUID, user_id: UUID, po_id: UUID, *, note: str | None, trace: str | None,
) -> dict:
    order = _lock_party_order(
        conn, po_id, buyer_id, supply=False, states=("created", "flagged"), invalid_state=PurchaseOrderNotReceivable,
    )
    request = _rfq(conn, order["rfq_id"], buyer_id=buyer_id)
    item = inventory.get_item(conn, order["buyer_item_id"], lock=True, include_archived=True)
    if (item["category_code"], item["base_unit"]) != (request["category_code"], request["base_unit"]):
        raise ReceiptItemMismatch
    if not catalog.consume_order_hold(conn, po_id):
        raise OrderHoldUnavailable

    received_at = _now(conn)
    movement = inventory.record_movement(
        conn, item["id"], user_id, "receipt", order["quantity"], request["base_unit"],
        note=note, trace=trace, reference_type="purchase_order", reference_id=po_id, occurred_at=received_at,
    )
    receipt_id = uuid7()
    conn.execute("""
        INSERT INTO goods_receipts (id, po_id, movement_id, received_by, quantity, note, trace_id, received_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """, (receipt_id, po_id, movement["id"], user_id, order["quantity"], note, trace, received_at))
    conn.execute("""
        UPDATE purchase_orders SET status = 'received', received_at = %s, updated_at = %s WHERE id = %s
    """, (received_at, received_at, po_id))
    _event(conn, "po.received", po_id, {"po_id": str(po_id), "receipt_id": str(receipt_id)}, trace, event_id=receipt_id)
    return {
        "id": receipt_id, "po_id": po_id, "movement_id": movement["id"], "quantity": order["quantity"],
        "note": note, "received_at": received_at,
    }


def record_receipt_metrics(conn: Connection, event_id: UUID, po_id: UUID, buyer_id: UUID) -> None:
    # Derive all metric inputs from the committed receipt linked to this event, never from the payload.
    conn.execute("""
        INSERT INTO supplier_metrics (supplier_tenant_id, terminal_outcomes, on_time_full_receipts,
                                      lead_time_sum_days, lead_time_count)
        SELECT p.supplier_tenant_id, 1, (r.received_at <= p.delivery_deadline)::int,
               round(greatest(0, extract(epoch FROM r.received_at - p.created_at)) / 86400, 3), 1
        FROM goods_receipts r JOIN purchase_orders p ON p.id = r.po_id
        WHERE r.id = %s AND p.id = %s AND p.buyer_tenant_id = %s AND p.status = 'received'
        ON CONFLICT (supplier_tenant_id) DO UPDATE SET
            terminal_outcomes = supplier_metrics.terminal_outcomes + excluded.terminal_outcomes,
            on_time_full_receipts = supplier_metrics.on_time_full_receipts + excluded.on_time_full_receipts,
            lead_time_sum_days = supplier_metrics.lead_time_sum_days + excluded.lead_time_sum_days,
            lead_time_count = supplier_metrics.lead_time_count + excluded.lead_time_count,
            updated_at = clock_timestamp()
    """, (event_id, po_id, buyer_id))


def cancel_order(
    conn: Connection, tenant_id: UUID, po_id: UUID, *, supply: bool, reason: str | None, trace: str | None,
) -> dict:
    order = _lock_party_order(
        conn, po_id, tenant_id, supply=supply, states=("created", "flagged") if supply else ("created",),
        invalid_state=PurchaseOrderNotCancellable,
    )
    cancelled_at = catalog.release_order_hold(conn, po_id, supply=supply)
    if cancelled_at is None:
        raise OrderHoldUnavailable

    status = "cancelled_supplier" if supply else "cancelled_buyer"
    event_id = uuid7()
    conn.execute("""
        UPDATE purchase_orders SET status = %s, cancelled_at = %s, cancel_reason = %s,
                                   cancellation_event_id = %s, updated_at = %s
        WHERE id = %s
    """, (status, cancelled_at, reason, event_id, cancelled_at, po_id))
    _event(conn, "po.cancelled", po_id, {"po_id": str(po_id), "status": status}, trace, event_id=event_id)
    return order | {"status": status, "cancelled_at": cancelled_at, "cancel_reason": reason}


def record_cancellation_metrics(conn: Connection, event_id: UUID, po_id: UUID, tenant_id: UUID) -> None:
    conn.execute("""
        INSERT INTO supplier_metrics (supplier_tenant_id, terminal_outcomes, supplier_cancels)
        SELECT supplier_tenant_id, 1, 1 FROM purchase_orders
        WHERE id = %s AND supplier_tenant_id = %s AND cancellation_event_id = %s AND status = 'cancelled_supplier'
        ON CONFLICT (supplier_tenant_id) DO UPDATE SET
            terminal_outcomes = supplier_metrics.terminal_outcomes + excluded.terminal_outcomes,
            supplier_cancels = supplier_metrics.supplier_cancels + excluded.supplier_cancels,
            updated_at = clock_timestamp()
    """, (po_id, tenant_id, event_id))


class PurchaseOrderNotFlaggable(Exception):
    """The order is ineligible for a new flag."""


class PurchaseOrderNotResolvable(Exception):
    """The order is no longer available for administrator resolution."""


def flag_order(conn: Connection, buyer_id: UUID, po_id: UUID, *, reason: str, trace: str | None) -> dict:
    _lock_party_order(
        conn, po_id, buyer_id, supply=False, states=("created",), invalid_state=PurchaseOrderNotFlaggable,
    )
    flagged = conn.execute("""
        UPDATE purchase_orders
        SET status = 'flagged', flagged_at = statement_timestamp(), flag_reason = %s,
            admin_sla_deadline = statement_timestamp() + interval '168 hours', updated_at = statement_timestamp()
        WHERE id = %s AND delivery_deadline + interval '168 hours' > statement_timestamp()
    """, (reason, po_id)).rowcount
    if not flagged:
        raise PurchaseOrderNotFlaggable
    _event(conn, "po.flagged", po_id, {"po_id": str(po_id)}, trace)
    return get_order(conn, po_id)


def list_flagged_orders(conn: Connection, *, limit: int, offset: int) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT * FROM purchase_orders WHERE status = 'flagged'
            ORDER BY admin_sla_deadline, id LIMIT %s OFFSET %s
        """, (limit, offset)).fetchall()


def _advance_order(
    conn: Connection, po_id: UUID, *, reason: str | None = None, trace: str | None = None,
) -> str | None:
    status, = conn.execute(
        "SELECT app_advance_po_lifecycle(%s, %s, %s, %s)", (po_id, uuid7(), reason, trace),
    ).fetchone()
    return status


def resolve_flagged_order(conn: Connection, po_id: UUID, *, reason: str, trace: str | None) -> dict:
    order = get_order(conn, po_id)
    if order["status"] != "flagged" or _advance_order(conn, po_id, reason=reason, trace=trace) is None:
        raise PurchaseOrderNotResolvable
    return get_order(conn, po_id)


def advance_due_orders(conn: Connection) -> None:
    due = conn.execute("""
        SELECT id FROM purchase_orders
        WHERE (status = 'created' AND (
            delivery_deadline <= statement_timestamp() - interval '168 hours'
            OR (reminder_sent_at IS NULL AND delivery_deadline <= statement_timestamp() - interval '120 hours')
        )) OR (status = 'flagged' AND admin_sla_deadline <= statement_timestamp())
        ORDER BY CASE WHEN status = 'flagged' THEN admin_sla_deadline ELSE delivery_deadline END, id
        LIMIT 100
    """).fetchall()
    # Under the worker's autocommit connection each transition commits separately.
    for po_id, in due:
        _advance_order(conn, po_id)


def record_non_delivery_metrics(conn: Connection, event_id: UUID, po_id: UUID, buyer_id: UUID) -> None:
    conn.execute("""
        INSERT INTO supplier_metrics (supplier_tenant_id, terminal_outcomes, non_delivery)
        SELECT supplier_tenant_id, 1, 1 FROM purchase_orders
        WHERE id = %s AND buyer_tenant_id = %s AND lifecycle_event_id = %s AND status = 'expired_non_delivery'
        ON CONFLICT (supplier_tenant_id) DO UPDATE SET
            terminal_outcomes = supplier_metrics.terminal_outcomes + excluded.terminal_outcomes,
            non_delivery = supplier_metrics.non_delivery + excluded.non_delivery,
            updated_at = clock_timestamp()
    """, (po_id, buyer_id, event_id))


class CounterRecommendationUnavailable(Exception):
    """There is no eligible, strictly lower price to recommend."""


class CounterRecommendationNotFound(Exception):
    """The recommendation is unavailable to the current buyer."""


class CounterRecommendationAlreadySent(Exception):
    """The buyer has already sent the recommendation."""


def _counter_quote(conn: Connection, buyer_id: UUID, rfq: dict, quote_id: UUID, now: datetime) -> dict:
    if rfq["status"] != "open" or rfq["response_deadline"] <= now:
        raise RfqClosed
    quote = _buyer_quote(conn, buyer_id, quote_id)
    if quote["rfq_id"] != rfq["id"]:
        raise QuoteNotFound
    if quote["status"] != "active":
        raise QuoteSuperseded
    if quote["valid_until"] <= now:
        raise QuoteExpired
    return quote


def create_counter_recommendation(
    conn: Connection, buyer_id: UUID, user_id: UUID, rfq_id: UUID, quote_id: UUID,
) -> dict:
    _lock_rfq(conn, rfq_id)
    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    now = _now(conn)
    quote = _counter_quote(conn, buyer_id, rfq, quote_id, now)
    quotes = _quotes(conn, [rfq_id])
    products = catalog.quote_product_facts(conn, [row["product_id"] for row in quotes])
    critical_keys = _critical_keys(conn, rfq["category_code"])
    if not scoring.counter_quote_eligible(rfq, quote, products.get(quote["product_id"]), critical_keys, now):
        raise CounterRecommendationUnavailable

    comparable_prices = [
        row["unit_price"] for row in quotes
        if row["supplier_tenant_id"] != quote["supplier_tenant_id"]
        and scoring.counter_quote_eligible(rfq, row, products.get(row["product_id"]), critical_keys, now)
    ]
    recommendation = scoring.recommend_counter_price(quote["unit_price"], rfq["budget_unit_price"], comparable_prices)
    if recommendation is None:
        raise CounterRecommendationUnavailable
    price, rationale = recommendation
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            INSERT INTO counter_recommendations
                (id, rfq_id, supplier_tenant_id, quote_id, recommended_unit_price, rationale, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING *
        """, (uuid7(), rfq_id, quote["supplier_tenant_id"], quote_id, price, Jsonb(rationale), user_id)).fetchone()


def _counter_recommendation(conn: Connection, buyer_id: UUID, recommendation_id: UUID) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        recommendation = cursor.execute("""
            SELECT c.* FROM counter_recommendations c JOIN rfqs r ON r.id = c.rfq_id
            WHERE c.id = %s AND r.tenant_id = %s
        """, (recommendation_id, buyer_id)).fetchone()
    if recommendation is None:
        raise CounterRecommendationNotFound
    return recommendation


def send_counter_recommendation(
    conn: Connection, buyer_id: UUID, user_id: UUID, recommendation_id: UUID, *, trace: str | None,
) -> dict:
    recommendation = _counter_recommendation(conn, buyer_id, recommendation_id)
    rfq_id = recommendation["rfq_id"]
    _lock_rfq(conn, rfq_id)
    recommendation = _counter_recommendation(conn, buyer_id, recommendation_id)
    if recommendation["sent_at"] is not None:
        raise CounterRecommendationAlreadySent

    rfq = _rfq(conn, rfq_id, buyer_id=buyer_id)
    now = _now(conn)
    quote = _counter_quote(conn, buyer_id, rfq, recommendation["quote_id"], now)
    product = catalog.quote_product_facts(conn, [quote["product_id"]]).get(quote["product_id"])
    if not scoring.counter_quote_eligible(rfq, quote, product, _critical_keys(conn, rfq["category_code"]), now):
        raise CounterRecommendationUnavailable

    with conn.cursor(row_factory=dict_row) as cursor:
        sent = cursor.execute("""
            UPDATE counter_recommendations c SET sent_at = statement_timestamp(), sent_by = %s
            WHERE c.id = %s AND EXISTS (
                SELECT 1 FROM rfqs r JOIN quotes q ON q.rfq_id = r.id
                WHERE r.id = c.rfq_id AND r.status = 'open' AND r.response_deadline > statement_timestamp()
                  AND q.id = c.quote_id AND q.status = 'active' AND q.valid_until > statement_timestamp()
            )
            RETURNING c.*
        """, (user_id, recommendation_id)).fetchone()
    if sent is None:
        _counter_quote(conn, buyer_id, rfq, quote["id"], _now(conn))
        raise CounterRecommendationUnavailable

    _event(conn, "counter_recommendation.sent", recommendation_id, {
        "rfq_id": str(rfq_id), "quote_id": str(quote["id"]), "supplier_tenant_id": str(quote["supplier_tenant_id"]),
        "recommended_unit_price": str(sent["recommended_unit_price"]),
    }, trace)
    return sent
