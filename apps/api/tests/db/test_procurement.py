from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
import pytest
from psycopg import errors
from uuid6 import uuid7

from conftest import set_context
from test_auth_http import auth_header, register
from test_inventory import category, create_item, key
from test_supplier_catalog import create_product


RFQS = "/api/rfqs"
SUPPLIER_RFQS = "/api/supplier/rfqs"


def future(days):
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


@pytest.fixture
def request_data(browser, category):
    _, buyer = register(browser)
    _, supplier = register(browser)
    item = create_item(browser, buyer, category).json()
    product = create_product(browser, supplier, category, on_hand="0").json()
    draft_body = {"buyer_item_id": item["id"], "quantity": "10", "needed_by": future(10)}
    created = browser.post(RFQS, headers=key(buyer), json=draft_body)
    assert created.status_code == 201
    route = f"{RFQS}/{created.json()['id']}"
    invite_body = {"supplier_tenant_ids": [supplier.json()["tenant_id"]]}
    offer = {
        "product_id": product["id"], "quantity": "10", "unit_price": "3.50",
        "lead_time_days": 4, "delivery_by": future(4),
    }
    return buyer, supplier, draft_body, route, invite_body, offer


def test_manual_rfq_visibility_revisions_and_no_stock_hold(browser, connect_as, request_data):
    buyer, supplier, draft_body, route, invitation, offer = request_data
    _, other = register(browser)
    assert browser.get(route, headers=auth_header(buyer)).json()["status"] == "draft"
    assert browser.get(route, headers=auth_header(other)).status_code == 404
    assert browser.post(RFQS, headers=key(other), json=draft_body).status_code == 404
    assert browser.post(f"{route}/invitations", headers=key(other), json=invitation).status_code == 404
    invalid = {"supplier_tenant_ids": [supplier.json()["tenant_id"], str(uuid7())]}
    assert browser.post(f"{route}/invitations", headers=key(buyer), json=invalid).status_code == 422
    assert browser.get(SUPPLIER_RFQS, headers=auth_header(supplier)).json() == []

    invitation_key = key(buyer)
    opened = browser.post(f"{route}/invitations", headers=invitation_key, json=invitation)
    assert opened.status_code == 200
    assert opened.json()["status"] == "open"
    assert opened.json() == browser.post(f"{route}/invitations", headers=invitation_key, json=invitation).json()
    assert browser.get(SUPPLIER_RFQS, headers=auth_header(other)).json() == []
    assert browser.post(f"{route}/quotes", headers=key(other), json=offer).status_code == 404
    supplier_view, = browser.get(SUPPLIER_RFQS, headers=auth_header(supplier)).json()
    assert supplier_view["id"] == opened.json()["id"]
    assert "buyer_item_id" not in supplier_view

    quoted = browser.post(f"{route}/quotes", headers=key(supplier), json=offer)
    assert quoted.status_code == 201, quoted.text
    original = quoted.json()
    assert original["version"] == 1
    assert timedelta(days=6, hours=23) < (
        datetime.fromisoformat(original["valid_until"]) - datetime.fromisoformat(original["created_at"])
    ) <= timedelta(days=7)
    assert browser.post(f"{route}/quotes", headers=key(supplier), json=offer).status_code == 409
    quote_route = f"/api/quotes/{original['id']}"
    assert browser.patch(quote_route, headers=key(other), json={"unit_price": "3.25"}).status_code == 404
    revised = browser.patch(quote_route, headers=key(supplier), json={"unit_price": "3.25"})
    assert revised.status_code == 200, revised.text
    assert revised.json()["version"] == 2
    assert browser.patch(quote_route, headers=key(supplier), json={"unit_price": "3.20"}).status_code == 409
    detail = browser.get(route, headers=auth_header(buyer)).json()
    assert [quote["status"] for quote in detail["quotes"]] == ["active", "superseded"]

    db = connect_as()
    assert db.execute(
        "SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s", (offer["product_id"],),
    ).fetchone() == (0, 0)
    assert db.execute("SELECT count(*) FROM stock_holds WHERE product_id = %s", (offer["product_id"],)).fetchone() == (0,)
    assert db.execute("""
        SELECT event_type FROM outbox_events WHERE aggregate_id = ANY(%s::uuid[]) ORDER BY id
    """, ([opened.json()["id"], original["id"], revised.json()["id"]],)).fetchall() == [
        ("rfq.opened",), ("quote.submitted",), ("quote.superseded",), ("quote.submitted",),
    ]

    cancelled = browser.post(f"{route}/cancel", headers=key(buyer))
    assert cancelled.json()["status"] == "cancelled"
    assert browser.patch(
        f"/api/quotes/{revised.json()['id']}", headers=key(supplier), json={"unit_price": "3.15"},
    ).status_code == 409


def test_deadline_and_rls_block_uninvited_writes(browser, connect_as, request_data):
    buyer, supplier, _, route, invitation, offer = request_data
    _, outsider = register(browser)
    opened = browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).json()
    rfq_id = opened["id"]
    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=outsider.json()["user_id"], tenant_id=outsider.json()["tenant_id"])
        assert tenant.execute("SELECT id FROM rfqs WHERE id = %s", (rfq_id,)).fetchone() is None
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute("""
                INSERT INTO rfq_invitations (id, rfq_id, supplier_tenant_id) VALUES (%s, %s, %s)
            """, (uuid7(), rfq_id, outsider.json()["tenant_id"]))

    db = connect_as()
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (rfq_id,))
    assert browser.post(f"{route}/quotes", headers=key(supplier), json=offer).json()["error"]["code"] == "RFQ_CLOSED"


def test_concurrent_quote_revisions_keep_one_active(browser, browser_app, request_data):
    buyer, supplier, _, route, invitation, offer = request_data
    assert browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).status_code == 200
    original = browser.post(f"{route}/quotes", headers=key(supplier), json=offer)
    assert original.status_code == 201
    quote_route = f"/api/quotes/{original.json()['id']}"

    def revise(price):
        with TestClient(browser_app, base_url="https://testserver") as client:
            return client.patch(quote_route, headers=key(supplier), json={"unit_price": price}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(revise, ["3.15", "3.20"])) == [200, 409]
    quotes = browser.get(route, headers=auth_header(buyer)).json()["quotes"]
    assert [(row["version"], row["status"]) for row in quotes] == [(2, "active"), (1, "superseded")]


def test_persisted_expiry_from_worker_and_manual_close(browser, connect_as, request_data):
    from ventureos.procurement.service import expire_due_rfqs

    buyer, supplier, draft, route, invitation, offer = request_data
    opened = browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).json()
    manual = browser.post(RFQS, headers=key(buyer), json=draft).json()
    manual_route = f"{RFQS}/{manual['id']}"
    assert browser.post(f"{manual_route}/invitations", headers=key(buyer), json=invitation).status_code == 200

    db = connect_as()
    worker = connect_as("app_worker")
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (opened["id"],))
    expire_due_rfqs(worker)
    expire_due_rfqs(worker)
    assert browser.get(route, headers=auth_header(buyer)).json()["status"] == "closed_expired"
    assert browser.post(f"{route}/quotes", headers=key(supplier), json=offer).status_code == 409

    assert browser.post(f"{manual_route}/close", headers=key(buyer)).status_code == 409
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (manual["id"],))
    assert browser.post(f"{manual_route}/close", headers=key(buyer)).json()["status"] == "closed_expired"
    expire_due_rfqs(worker)
    assert db.execute("""
        SELECT count(*) FROM outbox_events
        WHERE aggregate_id = ANY(%s::uuid[]) AND event_type = 'rfq.closed' AND payload->>'status' = 'closed_expired'
    """, ([opened["id"], manual["id"]],)).fetchone() == (2,)


def test_compare_and_accept_quote(browser, connect_as, request_data, category):
    from decimal import Decimal

    buyer, supplier, _, route, invitation, offer = request_data
    _, alternative = register(browser)
    second_product = create_product(browser, alternative, category, gst_rate=0).json()
    db = connect_as()
    db.execute("UPDATE catalog_products SET on_hand = 10, gst_rate = 5 WHERE id = %s", (offer["product_id"],))
    invitation["supplier_tenant_ids"].append(alternative.json()["tenant_id"])
    opened = browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).json()
    assert opened["scoring_weights"] == {"price": "0.40", "lead_time": "0.25", "reliability": "0.20", "moq_fit": "0.15"}

    original = browser.post(f"{route}/quotes", headers=key(supplier), json=offer).json()
    revised_route = f"/api/quotes/{original['id']}"
    selected = browser.patch(revised_route, headers=key(supplier), json={"unit_price": "3.4995"}).json()
    other_offer = offer | {"product_id": second_product["id"], "unit_price": "3.5500"}
    runner_up = browser.post(f"{route}/quotes", headers=key(alternative), json=other_offer).json()
    assert browser.post(f"{revised_route}/accept", headers=key(buyer)).json()["error"]["code"] == "QUOTE_SUPERSEDED"
    db.execute("UPDATE quotes SET valid_until = clock_timestamp() WHERE id = %s", (runner_up["id"],))
    assert browser.post(
        f"/api/quotes/{runner_up['id']}/accept", headers=key(buyer),
    ).json()["error"]["code"] == "QUOTE_EXPIRED"
    db.execute("UPDATE quotes SET valid_until = clock_timestamp() + interval '1 day' WHERE id = %s", (runner_up["id"],))

    compare_route = f"{route}/quote-comparison"
    comparison = browser.get(compare_route, headers=auth_header(buyer)).json()
    assert [row["quote_id"] for row in comparison["ranked"]] == [selected["id"], runner_up["id"]]
    assert comparison["excluded"] == [{"quote_id": original["id"], "reasons": ["QUOTE_INACTIVE"]}]
    assert browser.get(compare_route, headers=auth_header(supplier)).status_code == 404
    for ranked in comparison["ranked"]:
        assert Decimal(ranked["score"]) == sum(Decimal(value) for value in ranked["contributions"].values())

    quote_route = f"/api/quotes/{selected['id']}/accept"
    assert browser.post(quote_route, headers=key(alternative)).status_code == 404
    accept_key = key(buyer)
    accepted = browser.post(quote_route, headers=accept_key)
    assert accepted.status_code == 201, accepted.text
    order = accepted.json()
    assert browser.post(quote_route, headers=accept_key).json() == order
    assert browser.post(quote_route, headers=key(buyer)).json()["error"]["code"] == "RFQ_CLOSED"
    assert (order["line_net"], order["line_tax"], order["line_total"], order["currency"]) == ("35.00", "1.75", "36.75", "INR")
    supplier_order = browser.get(f"/api/pos/{order['id']}", headers=auth_header(supplier)).json()
    assert supplier_order["buyer_item_id"] is None
    assert browser.get(f"/api/pos/{order['id']}", headers=auth_header(alternative)).status_code == 404
    closed = browser.get(route, headers=auth_header(buyer)).json()
    assert closed["accepted_quote_id"] == selected["id"]
    assert {row["id"]: row["status"] for row in closed["quotes"]}[runner_up["id"]] == "superseded"
    assert db.execute("""
        SELECT quantity, expires_at FROM stock_holds WHERE reference_id = %s AND status = 'active'
    """, (order["id"],)).fetchone() == (10, None)
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (offer["product_id"],)).fetchone() == (10,)
    assert db.execute("""
        SELECT count(*) FROM audit_log WHERE entity_id = %s AND action = 'po.created'
    """, (order["id"],)).fetchone() == (1,)


def test_reservation_without_order_rolls_back(browser, connect_as, request_data):
    buyer, supplier, _, route, invitation, offer = request_data
    db = connect_as()
    db.execute("UPDATE catalog_products SET on_hand = 10 WHERE id = %s", (offer["product_id"],))
    assert browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).status_code == 200
    quoted = browser.post(f"{route}/quotes", headers=key(supplier), json=offer).json()
    tenant = connect_as("app_tenant")
    with pytest.raises(errors.CheckViolation), tenant.transaction():
        set_context(tenant, user_id=buyer.json()["user_id"], tenant_id=buyer.json()["tenant_id"])
        assert tenant.execute("SELECT app_reserve_individual_quote(%s, %s)", (quoted["id"], uuid7())).fetchone() == ("reserved",)
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (offer["product_id"],)).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM stock_holds WHERE product_id = %s", (offer["product_id"],)).fetchone() == (0,)


def test_100_concurrent_last_stock_accepts_create_one_order(browser, browser_app, connect_as, request_data):
    import asyncio

    import httpx

    buyer, supplier, draft, route, invitation, offer = request_data
    db = connect_as()
    db.execute("UPDATE catalog_products SET on_hand = 10 WHERE id = %s", (offer["product_id"],))
    buyer_id, supplier_id = buyer.json()["tenant_id"], supplier.json()["tenant_id"]
    assert browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).status_code == 200
    submitted = browser.post(f"{route}/quotes", headers=key(supplier), json=offer)
    assert submitted.status_code == 201, submitted.text
    original = submitted.json()
    quote_ids = [original["id"]]
    # Separate requests and items exercise the shared catalog product lock.
    with db.transaction():
        for _ in range(99):
            item_id, rfq_id, quote_id = uuid7(), uuid7(), uuid7()
            db.execute("""
                INSERT INTO items (id, tenant_id, category_code, name, specs, base_unit, search_text)
                SELECT %s, tenant_id, category_code, name, specs, base_unit, search_text FROM items WHERE id = %s
            """, (item_id, draft["buyer_item_id"]))
            db.execute("INSERT INTO inventory_levels (item_id, tenant_id) VALUES (%s, %s)", (item_id, buyer_id))
            db.execute("""
                INSERT INTO rfqs (id, tenant_id, buyer_item_id, created_by, category_code, specs, base_unit,
                                  quantity, needed_by, response_deadline, status)
                SELECT %s, tenant_id, %s, created_by, category_code, specs, base_unit, quantity,
                       needed_by, response_deadline, status FROM rfqs WHERE id = %s
            """, (rfq_id, item_id, original["rfq_id"]))
            db.execute("""
                INSERT INTO rfq_invitations (id, rfq_id, supplier_tenant_id) VALUES (%s, %s, %s)
            """, (uuid7(), rfq_id, supplier_id))
            db.execute("""
                INSERT INTO quotes (id, rfq_id, supplier_tenant_id, product_id, version, unit_price,
                                    gst_rate, quantity, lead_time_days, delivery_by, valid_until, created_by)
                SELECT %s, %s, supplier_tenant_id, product_id, version, unit_price, gst_rate, quantity,
                       lead_time_days, delivery_by, valid_until, created_by FROM quotes WHERE id = %s
            """, (quote_id, rfq_id, original["id"]))
            quote_ids.append(quote_id)

    async def concurrent_accepts():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=browser_app), base_url="https://testserver",
        ) as client:
            return await asyncio.gather(*(
                client.post(f"/api/quotes/{quote_id}/accept", headers=key(buyer)) for quote_id in quote_ids
            ))

    responses = asyncio.run(concurrent_accepts())
    assert sum(response.status_code == 201 for response in responses) == 1
    rejected = [response for response in responses if response.status_code != 201]
    assert {(response.status_code, response.json()["error"]["code"]) for response in rejected} == {
        (409, "INSUFFICIENT_STOCK"),
    }
    assert db.execute("SELECT count(*) FROM purchase_orders WHERE product_id = %s", (offer["product_id"],)).fetchone() == (1,)
    assert db.execute("""
        SELECT count(*), sum(quantity) FROM stock_holds WHERE product_id = %s AND status = 'active'
    """, (offer["product_id"],)).fetchone() == (1, 10)
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s", (offer["product_id"],)).fetchone() == (10, 10)


def test_quote_scoring_pure_filters_and_tie_break():
    from decimal import Decimal
    from uuid import UUID

    from ventureos.procurement.scoring import DEFAULT_WEIGHTS, rank_quotes, validate_weights

    unit = Decimal(1)
    now = datetime.now(UTC)
    rfq = {
        "status": "open", "response_deadline": now + timedelta(days=1), "needed_by": now + timedelta(days=3),
        "scoring_weights": DEFAULT_WEIGHTS, "quantity": unit, "category_code": "coffee",
        "specs": {"grade": "aa"}, "base_unit": "kg", "budget_unit_price": None,
    }
    base_quote = {
        "status": "active", "valid_until": now + timedelta(days=1), "unit_price": unit,
        "quantity": unit, "lead_time_days": 1, "delivery_by": now + timedelta(days=1), "gst_rate": 0,
    }
    verified_product = {
        "category_code": "coffee", "specs": {"grade": "aa"}, "base_unit": "kg", "moq": unit,
        "available": unit, "verification_status": "verified",
    }
    products = {1: verified_product, 2: verified_product | {"verification_status": "unverified"},
                3: verified_product | {"specs": {"grade": "ab"}}}
    quotes = [
        base_quote | {"id": UUID(int=i), "product_id": product_id, "supplier_tenant_id": i, "gst_rate": gst}
        for i, product_id, gst in [(2, 1, 0), (1, 1, 28), (3, 2, 0), (4, 3, 0)]
    ]
    result = rank_quotes(rfq, quotes, products, {}, {"grade"}, now)
    assert [row["quote_id"].int for row in result["ranked"]] == [1, 2, 3]
    assert result["ranked"][0]["contributions"]["reliability"] == Decimal("0.14")
    assert result["ranked"][2]["contributions"]["reliability"] == Decimal("0.126")
    assert result["excluded"] == [{"quote_id": UUID(int=4), "reasons": ["PRODUCT_MISMATCH"]}]
    assert rank_quotes(rfq, list(reversed(quotes)), products, {}, {"grade"}, now) == result

    with pytest.raises(ValueError):
        validate_weights(DEFAULT_WEIGHTS | {"price": Decimal("0.50")})
    weights = {"price": unit, "lead_time": Decimal(0), "reliability": Decimal(0), "moq_fit": Decimal(0)}
    validate_weights(weights)
    assert rank_quotes(rfq | {"scoring_weights": weights}, quotes, products, {}, {"grade"}, now)["ranked"][0]["score"] == unit
