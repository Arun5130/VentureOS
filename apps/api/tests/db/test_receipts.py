from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from psycopg import errors
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from conftest import set_context
from test_auth_http import auth_header, register
from test_inventory import ITEMS, category, create_item, key
from test_procurement import request_data
from test_supplier_catalog import PRODUCTS
from ventureos.platform import outbox
from ventureos.worker import subscriptions_for


@pytest.fixture
def accepted_order(browser, connect_as, request_data):
    buyer, supplier, draft, route, invitation, offer = request_data
    db = connect_as()
    db.execute("UPDATE catalog_products SET on_hand = 25 WHERE id = %s", (offer["product_id"],))
    assert browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).status_code == 200
    quote = browser.post(f"{route}/quotes", headers=key(supplier), json=offer).json()
    accepted = browser.post(f"/api/quotes/{quote['id']}/accept", headers=key(buyer))
    assert accepted.status_code == 201, accepted.text
    order = accepted.json()
    assert order["buyer_item_id"] == draft["buyer_item_id"]
    return buyer, supplier, order


def test_receipt_credits_selected_item_and_counts_metrics_once(browser, connect_as, accepted_order, category):
    buyer, supplier, order = accepted_order
    _, outsider = register(browser)
    other = create_item(browser, buyer, category, name="Other item").json()
    order_route = f"/api/pos/{order['id']}"
    receive = f"{order_route}/receive"
    buyer_id = buyer.json()["tenant_id"]
    supplier_id = supplier.json()["tenant_id"]
    db = connect_as()

    assert browser.post(receive, headers=key(outsider)).status_code == 404
    assert browser.post(receive, headers=key(supplier)).status_code == 404
    assert browser.post(receive, headers=key(buyer), json={"quantity": "1"}).status_code == 422

    # An outstanding order still credits its assigned item if either catalog has since archived the entry.
    assert browser.post(f"{ITEMS}/{order['buyer_item_id']}/archive", headers=key(buyer)).status_code == 200
    assert browser.delete(f"{PRODUCTS}/{order['product_id']}", headers=key(supplier)).status_code == 200
    db.execute("UPDATE purchase_orders SET created_at = clock_timestamp() - interval '2 days' WHERE id = %s",
               (order["id"],))
    headers = key(buyer)
    response = browser.post(receive, headers=headers, json={"note": "Delivered"})
    assert response.status_code == 201, response.text
    receipt = response.json()
    assert receipt["quantity"] == "10.000"
    assert browser.post(receive, headers=headers, json={"note": "Delivered"}).json() == receipt
    assert browser.post(receive, headers=headers, json={"note": "Different"}).status_code == 409
    assert browser.post(receive, headers=key(buyer)).json()["error"]["code"] == "PO_NOT_RECEIVABLE"
    updated_order = browser.get(order_route, headers=auth_header(buyer)).json()
    assert updated_order["status"] == "received"
    assert updated_order["received_at"] == receipt["received_at"]

    assert db.execute("""
        SELECT kind, quantity, reference_type, reference_id::text, item_id::text
        FROM stock_movements WHERE id = %s
    """, (receipt["movement_id"],)).fetchone() == ("receipt", 10, "purchase_order", order["id"], order["buyer_item_id"])
    assert db.execute("SELECT quantity FROM inventory_levels WHERE item_id = %s", (order["buyer_item_id"],)).fetchone() == (10,)
    assert db.execute("SELECT quantity FROM inventory_levels WHERE item_id = %s", (other["id"],)).fetchone() == (0,)
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s", (order["product_id"],)).fetchone() == (15, 0)
    assert db.execute("SELECT status FROM stock_holds WHERE reference_id = %s", (order["id"],)).fetchone() == ("consumed",)
    with pytest.raises(errors.RaiseException, match="append-only"):
        db.execute("UPDATE goods_receipts SET note = 'altered' WHERE id = %s", (receipt["id"],))

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=supplier.json()["user_id"], tenant_id=supplier_id)
        assert tenant.execute("SELECT id FROM goods_receipts WHERE po_id = %s", (order["id"],)).fetchone() is None
    assert db.execute("SELECT count(*) FROM audit_log WHERE action = 'po.received' AND entity_id = %s",
                      (receipt["id"],)).fetchone() == (1,)

    # A different event ID cannot repeat the metric increment even if it references the same receipt in its payload.
    db.execute("""
        INSERT INTO outbox_events (id, event_type, aggregate_type, aggregate_id, tenant_id, payload)
        VALUES (%s, 'po.received', 'po', %s, %s, %s)
    """, (uuid7(), order["id"], buyer_id, Jsonb({"receipt_id": receipt["id"]})))
    subs = {("po.received", 1): subscriptions_for(None)["po.received", 1]}
    worker = connect_as("app_worker")
    outbox.dispatch(worker, subs)
    while outbox.run_one(worker, subs, "receipt-test"):
        pass
    assert db.execute("""
        SELECT terminal_outcomes, on_time_full_receipts, lead_time_sum_days, lead_time_count
        FROM supplier_metrics WHERE supplier_tenant_id = %s
    """, (supplier_id,)).fetchone() == (1, 1, Decimal("2.000"), 1)
    db.execute("UPDATE outbox_jobs SET status = 'pending' WHERE event_id = %s", (receipt["id"],))
    assert outbox.run_one(worker, subs, "receipt-replay")
    assert db.execute("SELECT terminal_outcomes FROM supplier_metrics WHERE supplier_tenant_id = %s",
                      (supplier_id,)).fetchone() == (1,)


def test_receipt_rolls_back_stock_and_ledger_on_audit_failure(browser, connect_as, accepted_order, monkeypatch):
    from ventureos.platform import audit

    buyer, _, order = accepted_order
    db = connect_as()
    headers = key(buyer)
    route = f"/api/pos/{order['id']}/receive"

    def fail(*args, **kwargs):
        raise RuntimeError("fixture audit failure")

    with monkeypatch.context() as patch:
        patch.setattr(audit, "record", fail)
        assert browser.post(route, headers=headers).status_code == 500
    assert db.execute("SELECT status, received_at FROM purchase_orders WHERE id = %s",
                      (order["id"],)).fetchone() == ("created", None)
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s",
                      (order["product_id"],)).fetchone() == (25, 10)
    assert db.execute("SELECT status FROM stock_holds WHERE reference_id = %s", (order["id"],)).fetchone() == ("active",)
    assert db.execute("SELECT quantity FROM inventory_levels WHERE item_id = %s",
                      (order["buyer_item_id"],)).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM goods_receipts WHERE po_id = %s", (order["id"],)).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM outbox_events WHERE aggregate_id = %s AND event_type = 'po.received'",
                      (order["id"],)).fetchone() == (0,)
    assert browser.post(route, headers=headers).status_code == 201


def test_only_one_concurrent_receipt_and_no_standalone_hold_consumption(browser_app, connect_as, accepted_order):
    buyer, supplier, order = accepted_order
    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=supplier.json()["user_id"], tenant_id=supplier.json()["tenant_id"])
        assert tenant.execute("SELECT app_consume_order_hold(%s)", (order["id"],)).fetchone() == (False,)
    with pytest.raises(errors.CheckViolation), tenant.transaction():
        set_context(tenant, user_id=buyer.json()["user_id"], tenant_id=buyer.json()["tenant_id"])
        assert tenant.execute("SELECT app_consume_order_hold(%s)", (order["id"],)).fetchone() == (True,)

    def receive(_):
        with TestClient(browser_app, base_url="https://testserver") as client:
            return client.post(f"/api/pos/{order['id']}/receive", headers=key(buyer)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(receive, range(2))) == [201, 409]
    db = connect_as()
    assert db.execute("SELECT count(*) FROM goods_receipts WHERE po_id = %s", (order["id"],)).fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM stock_movements WHERE reference_id = %s", (order["id"],)).fetchone() == (1,)


def test_receipt_rejects_changed_buyer_unit_and_can_receive_flagged_late_order(browser, connect_as, accepted_order):
    buyer, supplier, order = accepted_order
    db = connect_as()
    item_route = f"{ITEMS}/{order['buyer_item_id']}"
    receive_route = f"/api/pos/{order['id']}/receive"
    assert browser.patch(item_route, headers=key(buyer), json={"base_unit": "unit"}).status_code == 200
    assert browser.post(receive_route, headers=key(buyer)).json()["error"]["code"] == "RECEIPT_ITEM_MISMATCH"
    assert browser.patch(item_route, headers=key(buyer), json={"base_unit": "kg"}).status_code == 200
    db.execute("""
        UPDATE purchase_orders SET delivery_deadline = clock_timestamp() - interval '1 day' WHERE id = %s
    """, (order["id"],))
    assert browser.post(
        f"/api/pos/{order['id']}/flag", headers=key(buyer), json={"reason": "Delivery delayed"},
    ).status_code == 200
    assert browser.post(receive_route, headers=key(buyer)).status_code == 201
    worker = connect_as("app_worker")
    subs = {("po.received", 1): subscriptions_for(None)["po.received", 1]}
    outbox.dispatch(worker, subs)
    while outbox.run_one(worker, subs, "late-receipt"):
        pass
    assert db.execute("""
        SELECT terminal_outcomes, on_time_full_receipts, lead_time_count
        FROM supplier_metrics WHERE supplier_tenant_id = %s
    """, (supplier.json()["tenant_id"],)).fetchone() == (1, 0, 1)
