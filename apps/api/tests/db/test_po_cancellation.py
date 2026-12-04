from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from psycopg import errors
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from conftest import set_context
from test_auth_http import auth_header, register
from test_inventory import category, key
from test_procurement import request_data
from test_receipts import accepted_order
from test_supplier_catalog import PRODUCTS
from ventureos.platform import audit, outbox
from ventureos.worker import subscriptions_for


def _run_cancellation_jobs(worker):
    contract = ("po.cancelled", 1)
    subscriptions = {contract: subscriptions_for(None)[contract]}
    outbox.dispatch(worker, subscriptions)
    while outbox.run_one(worker, subscriptions, "cancel-test"):
        pass


def test_buyer_cancellation_releases_archived_stock_without_supplier_penalty(browser, connect_as, accepted_order):
    buyer, supplier, order = accepted_order
    _, outsider = register(browser)
    order_route = f"/api/pos/{order['id']}"
    route = f"{order_route}/cancel"
    assert browser.post(route, headers=key(supplier)).status_code == 404
    assert browser.post(route, headers=key(outsider)).status_code == 404
    assert browser.post(f"{order_route}/supplier-cancel", headers=key(buyer)).status_code == 404
    assert browser.delete(f"{PRODUCTS}/{order['product_id']}", headers=key(supplier)).status_code == 200

    headers = key(buyer)
    body = {"reason": "Order no longer needed"}
    response = browser.post(route, headers=headers, json=body)
    assert response.status_code == 200, response.text
    cancelled = response.json()
    assert cancelled["status"] == "cancelled_buyer"
    assert cancelled["cancel_reason"] == body["reason"]
    assert cancelled["cancelled_at"]
    assert browser.post(route, headers=headers, json=body).json() == cancelled
    assert browser.post(route, headers=headers, json={"reason": "Changed reason"}).status_code == 409
    assert browser.post(route, headers=key(buyer)).json()["error"]["code"] == "PO_NOT_CANCELLABLE"
    assert browser.post(f"{order_route}/receive", headers=key(buyer)).status_code == 409
    assert browser.get(order_route, headers=auth_header(supplier)).json()["buyer_item_id"] is None

    db = connect_as()
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s",
                      (order["product_id"],)).fetchone() == (25, 0)
    assert db.execute("""
        SELECT status, release_reason FROM stock_holds WHERE reference_id = %s
    """, (order["id"],)).fetchone() == ("released", "cancelled_buyer")
    assert db.execute("SELECT count(*) FROM stock_movements WHERE reference_id = %s", (order["id"],)).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM audit_log WHERE entity_id = %s AND action = 'po.cancelled'",
                      (order["id"],)).fetchone() == (1,)
    _run_cancellation_jobs(connect_as("app_worker"))
    assert db.execute("SELECT terminal_outcomes FROM supplier_metrics WHERE supplier_tenant_id = %s",
                      (supplier.json()["tenant_id"],)).fetchone() is None


def test_supplier_can_cancel_flagged_order_and_penalty_is_counted_once(browser, connect_as, accepted_order):
    buyer, supplier, order = accepted_order
    supplier_id = supplier.json()["tenant_id"]
    db = connect_as()
    assert browser.post(
        f"/api/pos/{order['id']}/flag", headers=key(buyer), json={"reason": "Delivery delayed"},
    ).status_code == 200
    db.execute("""
        INSERT INTO supplier_metrics (supplier_tenant_id, terminal_outcomes, on_time_full_receipts, lead_time_count)
        VALUES (%s, 1, 1, 1)
    """, (supplier_id,))
    order_route = f"/api/pos/{order['id']}"
    assert browser.post(f"{order_route}/cancel", headers=key(buyer)).status_code == 409
    response = browser.post(f"{order_route}/supplier-cancel", headers=key(supplier), json={"reason": "Unavailable"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled_supplier"
    assert response.json()["buyer_item_id"] is None

    event_id, = db.execute("SELECT cancellation_event_id FROM purchase_orders WHERE id = %s",
                           (order["id"],)).fetchone()
    db.execute("""
        INSERT INTO outbox_events (id, event_type, aggregate_type, aggregate_id, tenant_id, payload)
        VALUES (%s, 'po.cancelled', 'po', %s, %s, %s)
    """, (uuid7(), order["id"], supplier_id, Jsonb({"status": "cancelled_supplier"})))
    worker = connect_as("app_worker")
    _run_cancellation_jobs(worker)
    db.execute("UPDATE outbox_jobs SET status = 'pending' WHERE event_id = %s", (event_id,))
    _run_cancellation_jobs(worker)
    assert db.execute("""
        SELECT terminal_outcomes, supplier_cancels, on_time_full_receipts, lead_time_count
        FROM supplier_metrics WHERE supplier_tenant_id = %s
    """, (supplier_id,)).fetchone() == (2, 1, 1, 1)
    assert db.execute("""
        SELECT h.status, h.release_reason, h.released_at = p.cancelled_at
        FROM stock_holds h JOIN purchase_orders p ON p.id = h.reference_id WHERE p.id = %s
    """, (order["id"],)).fetchone() == ("released", "cancelled_supplier", True)


def test_cancellation_rolls_back_on_failure_and_rejects_standalone_release(browser, connect_as, accepted_order, monkeypatch):
    buyer, supplier, order = accepted_order
    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=buyer.json()["user_id"], tenant_id=buyer.json()["tenant_id"])
        assert tenant.execute("SELECT app_release_order_hold(%s, true)", (order["id"],)).fetchone() == (None,)
    with pytest.raises(errors.CheckViolation), tenant.transaction():
        set_context(tenant, user_id=supplier.json()["user_id"], tenant_id=supplier.json()["tenant_id"])
        assert tenant.execute("SELECT app_release_order_hold(%s, true)", (order["id"],)).fetchone()[0] is not None

    def fail(*args, **kwargs):
        raise RuntimeError("fixture audit failure")

    route = f"/api/pos/{order['id']}/supplier-cancel"
    headers = key(supplier)
    with monkeypatch.context() as patch:
        patch.setattr(audit, "record", fail)
        assert browser.post(route, headers=headers).status_code == 500

    db = connect_as()
    assert db.execute("SELECT status, cancelled_at FROM purchase_orders WHERE id = %s",
                      (order["id"],)).fetchone() == ("created", None)
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s",
                      (order["product_id"],)).fetchone() == (10,)
    assert db.execute("SELECT status FROM stock_holds WHERE reference_id = %s", (order["id"],)).fetchone() == ("active",)
    assert db.execute("SELECT count(*) FROM outbox_events WHERE aggregate_id = %s AND event_type = 'po.cancelled'",
                      (order["id"],)).fetchone() == (0,)
    assert browser.post(route, headers=headers).status_code == 200


def test_receipt_and_supplier_cancellation_cannot_both_commit(browser_app, connect_as, accepted_order):
    buyer, supplier, order = accepted_order

    def submit(action):
        suffix, actor = action
        with TestClient(browser_app, base_url="https://testserver") as client:
            return client.post(f"/api/pos/{order['id']}/{suffix}", headers=key(actor)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipt_status, cancel_status = pool.map(submit, [("receive", buyer), ("supplier-cancel", supplier)])
    assert (receipt_status, cancel_status) in {(201, 409), (409, 200)}
    db = connect_as()
    received = receipt_status == 201
    assert db.execute("SELECT status FROM purchase_orders WHERE id = %s", (order["id"],)).fetchone() == (
        "received" if received else "cancelled_supplier",
    )
    assert db.execute("SELECT status FROM stock_holds WHERE reference_id = %s", (order["id"],)).fetchone() == (
        "consumed" if received else "released",
    )
    assert db.execute("SELECT quantity FROM inventory_levels WHERE item_id = %s",
                      (order["buyer_item_id"],)).fetchone() == (10 if received else 0,)
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s",
                      (order["product_id"],)).fetchone() == (15 if received else 25, 0)
