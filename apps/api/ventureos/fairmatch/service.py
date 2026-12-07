"""Group buyer demand, propose a single held quote, and advance the pool lifecycle."""
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from math import sqrt
import re
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.platform import audit
from ventureos.procurement import service as procurement
from ventureos.suppliers import service as catalog
from ventureos.fairmatch.allocation import RULE_VERSION, allocate


_OPEN_WINDOW = timedelta(hours=72)
_APPROVAL_WINDOW = timedelta(hours=48)
_DEFAULT_RADIUS = Decimal("25")
_MIN_COSINE = 0.80
_BATCH = 100


class PoolNotFound(Exception):
    pass


class CommitmentNotFound(Exception):
    pass


class CommitmentLocked(Exception):
    pass


class InvalidCommitment(Exception):
    pass


class NoPoolProposal(Exception):
    pass


def _now(conn: Connection):
    return conn.execute("SELECT clock_timestamp()").fetchone()[0]


def _lock(conn: Connection, scope: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (scope,))


def create_commitment(conn: Connection, tenant_id: UUID, user_id: UUID, terms: dict) -> dict:
    item = procurement.pool_commitment_item(conn, tenant_id, terms["buyer_item_id"])
    minimum = terms["min_qty"] if terms["min_qty"] is not None else terms["desired_qty"]
    if minimum > terms["desired_qty"] or terms["needed_by"] <= _now(conn):
        raise InvalidCommitment
    commitment_id = uuid7()
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            INSERT INTO pool_commitments (id, buyer_tenant_id, buyer_item_id, item_name, category_code, specs,
                                          base_unit, desired_qty, min_qty, latitude, longitude, needed_by, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """, (commitment_id, tenant_id, item["id"], item["name"], item["category_code"], Jsonb(item["specs"]),
              item["base_unit"], terms["desired_qty"], minimum, terms["latitude"], terms["longitude"],
              terms["needed_by"], user_id)).fetchone()


def list_commitments(conn: Connection, tenant_id: UUID, *, limit: int, offset: int) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT * FROM pool_commitments WHERE buyer_tenant_id = %s
            ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
        """, (tenant_id, limit, offset)).fetchall()


def withdraw_commitment(conn: Connection, tenant_id: UUID, commitment_id: UUID) -> dict:
    outcome, = conn.execute("SELECT app_withdraw_pool_commitment(%s)", (commitment_id,)).fetchone()
    if outcome != "withdrawn":
        raise {"missing": CommitmentNotFound, "closed": CommitmentLocked}[outcome]
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("SELECT * FROM pool_commitments WHERE id = %s AND buyer_tenant_id = %s",
                              (commitment_id, tenant_id)).fetchone()


def get_pool(conn: Connection, tenant_id: UUID, pool_id: UUID) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        pool = cursor.execute("SELECT * FROM demand_pools WHERE id = %s", (pool_id,)).fetchone()
        if pool is None:
            raise PoolNotFound
        commitment = cursor.execute("""
            SELECT * FROM pool_commitments WHERE pool_id = %s AND buyer_tenant_id = %s AND status <> 'withdrawn'
        """, (pool_id, tenant_id)).fetchone()
        if commitment is None:
            raise PoolNotFound
        allocation = cursor.execute("""
            SELECT id, allocated_qty, allocation_step, unit_price, gst_rate, status, rule_version, review_payload
            FROM pool_allocations WHERE commitment_id = %s
        """, (commitment["id"],)).fetchone()
        return pool | {"commitment": commitment, "allocation": allocation}


def review_payload(conn: Connection, tenant_id: UUID, pool_id: UUID) -> dict:
    _lock(conn, f"pool:{pool_id}")
    pool = get_pool(conn, tenant_id, pool_id)
    share = pool["allocation"]
    if (pool["status"] != "allocated_pending" or pool["acceptance_deadline"] <= _now(conn)
            or share is None or share["status"] != "proposed"):
        raise NoPoolProposal
    return share["review_payload"]


def _tokens(row: dict) -> Counter:
    # Item names and declared descriptors contribute to the local cosine vector.
    text = " ".join([row["item_name"], *row["specs"].values()])
    return Counter(re.findall(r"[^\W_]+", text.casefold()))


def _similar(a: dict, b: dict) -> bool:
    left, right = _tokens(a), _tokens(b)
    if not left or not right:
        return False
    product = sum(count * right.get(token, 0) for token, count in left.items())
    return product >= _MIN_COSINE * sqrt(sum(n * n for n in left.values()) * sum(n * n for n in right.values()))


def _critical(conn: Connection, category: str, specs: dict) -> dict:
    return {key: specs.get(key) for key in procurement.critical_spec_keys(conn, category)}


def _members(cursor, pool_id: UUID) -> list[dict]:
    return cursor.execute("""
        SELECT * FROM pool_commitments WHERE pool_id = %s AND status <> 'withdrawn'
        ORDER BY created_at, id
    """, (pool_id,)).fetchall()


def _assign_pending(conn: Connection, cursor) -> None:
    pending = cursor.execute("""
        SELECT * FROM pool_commitments WHERE status = 'pending' ORDER BY created_at, id LIMIT %s
    """, (_BATCH,)).fetchall()
    for entry in pending:
        pools = cursor.execute("""
            SELECT * FROM demand_pools
            WHERE status = 'open' AND created_at > clock_timestamp() - interval '72 hours'
                AND category_code = %s AND base_unit = %s
                AND app_haversine_km(region_center_lat, region_center_lng, %s, %s) <= radius_km
            ORDER BY created_at, id
        """, (entry["category_code"], entry["base_unit"], entry["latitude"], entry["longitude"])).fetchall()
        critical = _critical(conn, entry["category_code"], entry["specs"])
        for pool in pools:
            if _critical(conn, entry["category_code"], pool["specs"]) != critical:
                continue
            peers = _members(cursor, pool["id"])
            if any(peer["buyer_tenant_id"] == entry["buyer_tenant_id"] or not _similar(peer, entry) for peer in peers):
                continue
            pooled_qty = entry["desired_qty"] + sum(peer["desired_qty"] for peer in peers)
            if pooled_qty < Decimal("100000000000"):
                break
        else:
            pool_id = uuid7()
            conn.execute("""
                INSERT INTO demand_pools (id, category_code, specs, base_unit, region_center_lat,
                    region_center_lng, radius_km, target_qty, needed_by, created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (pool_id, entry["category_code"], Jsonb(entry["specs"]), entry["base_unit"],
                  entry["latitude"], entry["longitude"], _DEFAULT_RADIUS, entry["desired_qty"],
                  entry["needed_by"], entry["created_at"]))
            pool = {"id": pool_id}
        conn.execute("""
            UPDATE pool_commitments SET pool_id = %s, status = 'assigned', assigned_at = clock_timestamp()
            WHERE id = %s
        """, (pool["id"], entry["id"]))


def _publish(conn: Connection, event: str, pool_id: UUID, *, tenant_id: UUID | None = None, **payload) -> None:
    conn.execute("""
        INSERT INTO outbox_events (id, aggregate_type, aggregate_id, event_type, tenant_id, payload)
        VALUES (%s, 'pool', %s, %s, %s, %s)
    """, (uuid7(), pool_id, f"pool.{event}", tenant_id, Jsonb({"pool_id": str(pool_id)} | payload)))


def _notify_buyers(conn: Connection, event: str, pool_id: UUID, members: list[dict], **payload) -> None:
    for member in members:
        _publish(conn, event, pool_id, tenant_id=member["buyer_tenant_id"], **payload)


def _expire(conn: Connection, pool: dict, members: list[dict], reason: str) -> None:
    if pool["pool_rfq_id"] is not None:
        procurement.close_pool_rfq(conn, pool["pool_rfq_id"], hold_id=pool["hold_id"], reason=reason)
    drafts = procurement.create_solo_rfqs_from_commitments(conn, members)
    for member in members:
        conn.execute("""
            UPDATE pool_commitments SET status = CASE WHEN status = 'declined' THEN status ELSE 'expired' END,
                fallback_rfq_id = %s WHERE id = %s
        """, (drafts[member["id"]], member["id"]))
        _publish(conn, "fallback", pool["id"], tenant_id=member["buyer_tenant_id"],
                 rfq_id=str(drafts[member["id"]]), reason=reason)
    conn.execute("""
        UPDATE pool_allocations SET status = 'expired' WHERE pool_id = %s AND status <> 'declined'
    """, (pool["id"],))
    conn.execute("""
        UPDATE demand_pools SET status = 'expired', expired_at = clock_timestamp(), expiry_reason = %s,
            updated_at = clock_timestamp() WHERE id = %s
    """, (reason, pool["id"]))
    _publish(conn, "expired", pool["id"], reason=reason)


def _advance_open(conn: Connection, pool: dict, members: list[dict]) -> None:
    if not members:
        _expire(conn, pool, members, "withdrawn")
        return
    now = _now(conn)
    total = sum(member["desired_qty"] for member in members)
    needed_by = min(member["needed_by"] for member in members)
    pool |= {"target_qty": total, "needed_by": needed_by}
    matching = catalog.pool_catalog(conn, pool, [member["buyer_tenant_id"] for member in members])
    critical = _critical(conn, pool["category_code"], pool["specs"])
    supplier_ids = sorted({
        row["supplier_tenant_id"] for row in matching if row["moq"] <= total
        and all(row["specs"].get(key) == value for key, value in critical.items())
    })
    if len(members) >= 2 and supplier_ids:
        if needed_by <= now + timedelta(hours=48):
            _expire(conn, pool, members, "delivery_deadline")
            return
        rfq_id = procurement.create_pool_rfq(
            conn, pool | {"specs": {key: value for key, value in critical.items() if value is not None}}, supplier_ids,
        )
        conn.execute("""
            UPDATE demand_pools SET status = 'locked', pool_rfq_id = %s, locked_at = clock_timestamp(),
                target_qty = %s, needed_by = %s, updated_at = clock_timestamp() WHERE id = %s
        """, (rfq_id, total, needed_by, pool["id"]))
        _publish(conn, "locked", pool["id"])
    elif pool["created_at"] + _OPEN_WINDOW <= now or needed_by <= now:
        _expire(conn, pool, members, "below_moq" if needed_by > now else "delivery_deadline")
    else:
        conn.execute("""
            UPDATE demand_pools SET target_qty = %s, needed_by = %s, updated_at = clock_timestamp() WHERE id = %s
        """, (total, needed_by, pool["id"]))


def _propose(conn: Connection, pool: dict, members: list[dict]) -> None:
    due, quoted = procurement.pool_rfq_progress(conn, pool["pool_rfq_id"])
    if quoted and pool["status"] == "locked":
        conn.execute("UPDATE demand_pools SET status = 'quoted' WHERE id = %s", (pool["id"],))
    if not due:
        return

    def eligible(quote, product):
        shares = allocate(members, quote["quantity"], product["allocation_step"])
        return shares is not None and procurement.pool_order_amounts_fit(quote, shares.values())

    ranked = procurement.ranked_pool_quotes(conn, pool["pool_rfq_id"], eligible=eligible)
    for quote, scoring in ranked:
        now = _now(conn)
        deadline = min(now + _APPROVAL_WINDOW, quote["valid_until"])
        hold_id = procurement.hold_pool_quote(conn, pool["id"], quote, deadline, eligible=eligible)
        if hold_id is None:
            continue
        step = procurement.pool_quote_step(conn, quote["product_id"])
        shares = allocate(members, quote["quantity"], step)
        audit.record(conn, None, None, "worker", "pool.allocation_proposed", "pool", pool["id"], payload={
            "rule_version": RULE_VERSION, "allocation_step": str(step), "quote_id": str(quote["id"]),
            "quantity": str(quote["quantity"]),
        })
        _publish(conn, "quote_selected", pool["id"])
        for member in members:
            allocation_id = uuid7()
            qty = shares[member["id"]]
            net, tax, total = procurement.pool_order_amounts(quote, qty)
            payload = {
                "pool_id": str(pool["id"]), "allocation_id": str(allocation_id), "quote_id": str(quote["id"]),
                "supplier_tenant_id": str(quote["supplier_tenant_id"]), "buyer_item_id": str(member["buyer_item_id"]),
                "item_name": member["item_name"], "base_unit": member["base_unit"], "quantity": str(qty),
                "category_code": member["category_code"], "specs": member["specs"],
                "unit_price": str(quote["unit_price"]), "gst_rate": str(quote["gst_rate"]),
                "line_net": str(net), "line_tax": str(tax), "line_total": str(total), "currency": "INR",
                "delivery_by": quote["delivery_by"].isoformat(), "acceptance_deadline": deadline.isoformat(),
            }
            conn.execute("""
                INSERT INTO pool_allocations (id, pool_id, commitment_id, buyer_tenant_id, allocated_qty,
                    allocation_step, unit_price, gst_rate, rule_version, rationale, review_payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (allocation_id, pool["id"], member["id"], member["buyer_tenant_id"], qty, step,
                  quote["unit_price"], quote["gst_rate"], RULE_VERSION,
                  Jsonb({"quoted_qty": str(quote["quantity"]), "score": str(scoring["score"])}), Jsonb(payload)))
        conn.execute("""
            UPDATE demand_pools SET status = 'allocated_pending', selected_quote_id = %s, hold_id = %s,
                acceptance_deadline = %s, updated_at = clock_timestamp() WHERE id = %s
        """, (quote["id"], hold_id, deadline, pool["id"]))
        _notify_buyers(conn, "allocation_proposed", pool["id"], members, acceptance_deadline=deadline.isoformat())
        return
    _expire(conn, pool, members, "stock_unavailable" if ranked else "no_eligible_quote")


def _resolve(conn: Connection, cursor, pool: dict, members: list[dict]) -> None:
    shares = cursor.execute("""
        SELECT a.*, c.buyer_item_id FROM pool_allocations a
        JOIN pool_commitments c ON c.id = a.commitment_id WHERE a.pool_id = %s ORDER BY a.id
    """, (pool["id"],)).fetchall()
    if any(share["status"] == "declined" for share in shares):
        conn.execute("""
            UPDATE pool_commitments SET status = 'declined' WHERE id IN
                (SELECT commitment_id FROM pool_allocations WHERE pool_id = %s AND status = 'declined')
        """, (pool["id"],))
        _expire(conn, pool, members, "declined")
    elif len(shares) >= 2 and len(shares) == len(members) and all(share["status"] == "approved" for share in shares):
        if not procurement.check_pool_order_items(conn, members):
            _expire(conn, pool, members, "item_changed")
            return
        quote_problem = procurement.pool_award_stale_reason(conn, pool)
        if quote_problem is not None:
            _expire(conn, pool, members, quote_problem)
            return
        orders = procurement.convert_pool_quote(conn, pool, shares)
        conn.execute("UPDATE pool_allocations SET status = 'converted' WHERE pool_id = %s", (pool["id"],))
        conn.execute("""
            UPDATE pool_commitments SET status = 'converted' WHERE pool_id = %s AND status <> 'withdrawn'
        """, (pool["id"],))
        conn.execute("""
            UPDATE demand_pools SET status = 'committed', updated_at = clock_timestamp() WHERE id = %s
        """, (pool["id"],))
        for member in members:
            _publish(conn, "committed", pool["id"], tenant_id=member["buyer_tenant_id"],
                     po_id=str(orders[member["id"]]))
    elif pool["acceptance_deadline"] <= _now(conn):
        _expire(conn, pool, members, "approval_timeout")
    else:
        conn.execute("UPDATE demand_pools SET updated_at = clock_timestamp() WHERE id = %s", (pool["id"],))


def sweep(conn: Connection) -> None:
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        _lock(conn, "fairmatch:grouping")
        _assign_pending(conn, cursor)
        pools = cursor.execute("""
            SELECT * FROM demand_pools WHERE status = 'open' ORDER BY updated_at, id LIMIT %s
        """, (_BATCH,)).fetchall()
        for pool in pools:
            _advance_open(conn, pool, _members(cursor, pool["id"]))

    due = conn.execute("""
        SELECT id FROM demand_pools WHERE status IN ('locked','quoted','allocated_pending','committed')
        ORDER BY updated_at, id LIMIT %s
    """, (_BATCH,)).fetchall()
    for pool_id, in due:
        with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
            _lock(conn, f"pool:{pool_id}")
            pool = cursor.execute("SELECT * FROM demand_pools WHERE id = %s", (pool_id,)).fetchone()
            if pool["status"] in ("locked", "quoted"):
                _propose(conn, pool, _members(cursor, pool_id))
            elif pool["status"] == "allocated_pending":
                _resolve(conn, cursor, pool, _members(cursor, pool_id))
            elif pool["status"] == "committed" and procurement.pool_orders_terminal(conn, pool_id):
                conn.execute("""
                    UPDATE demand_pools SET status = 'fulfilled', updated_at = clock_timestamp() WHERE id = %s
                """, (pool_id,))
                _publish(conn, "fulfilled", pool_id)
            if pool["status"] in ("locked", "quoted", "committed"):
                conn.execute("UPDATE demand_pools SET updated_at = clock_timestamp() WHERE id = %s", (pool_id,))


def decide_allocation(conn: Connection, approval_id: UUID, payload_hash: str, *, approve: bool, key: str) -> str:
    return conn.execute("SELECT app_decide_pool_allocation(%s,%s,%s,%s)",
                        (approval_id, payload_hash, approve, key)).fetchone()[0]
