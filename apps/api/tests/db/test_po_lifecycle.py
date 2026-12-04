from datetime import datetime, timedelta

import pytest
from psycopg import errors
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from test_auth_http import AUTH, PASSWORD, auth_header, register
from test_inventory import category, key
from test_procurement import request_data
from test_receipts import accepted_order
from ventureos.platform import outbox
from ventureos.worker import subscriptions_for
from ventureos.procurement.service import advance_due_orders


def _apply_expiry_metrics(worker):
    contract = ("po.expired", 1)
    subscriptions = {contract: subscriptions_for(None)[contract]}
    outbox.dispatch(worker, subscriptions)
    while outbox.run_one(worker, subscriptions, "expiry-test"):
        pass


def _set_delivery_age(db, po_id, hours):
    db.execute("""
        UPDATE purchase_orders SET delivery_deadline = clock_timestamp() - make_interval(hours => %s)
        WHERE id = %s
    """, (hours, po_id))


def _flag(browser, buyer, po_id):
    response = browser.post(
        f"/api/pos/{po_id}/flag", headers=key(buyer), json={"reason": "No delivery confirmation"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_delivery_reminder_and_non_delivery_expiry_are_processed_once(browser, connect_as, accepted_order):
    buyer, supplier, order = accepted_order
    buyer_id, supplier_id = buyer.json()["tenant_id"], supplier.json()["tenant_id"]
    po_id = order["id"]
    db = connect_as()
    worker = connect_as("app_worker")
    _set_delivery_age(db, po_id, 119)
    advance_due_orders(worker)
    assert browser.get("/api/notifications", headers=auth_header(buyer)).json() == []

    _set_delivery_age(db, po_id, 120)
    advance_due_orders(worker)
    advance_due_orders(worker)
    notice, = browser.get("/api/notifications", headers=auth_header(buyer)).json()
    assert notice["kind"] == "po.delivery_reminder"
    assert notice["payload"]["po_id"] == po_id
    assert notice["read_at"] is None
    assert browser.get("/api/notifications", headers=auth_header(supplier)).json() == []
    read_route = f"/api/notifications/{notice['id']}/read"
    assert browser.post(read_route, headers=key(supplier)).status_code == 404
    acknowledged = browser.post(read_route, headers=key(buyer)).json()
    assert acknowledged["read_at"]
    assert browser.post(read_route, headers=key(buyer)).json() == acknowledged
    assert db.execute("SELECT status, reminder_sent_at IS NOT NULL FROM purchase_orders WHERE id = %s",
                      (po_id,)).fetchone() == ("created", True)
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s",
                      (order["product_id"],)).fetchone() == (10,)

    _set_delivery_age(db, po_id, 168)
    expired_flag = browser.post(f"/api/pos/{po_id}/flag", headers=key(buyer), json={"reason": "Late flag"})
    assert expired_flag.json()["error"]["code"] == "PO_NOT_FLAGGABLE"
    advance_due_orders(worker)
    advance_due_orders(worker)
    assert db.execute("SELECT status, expired_at IS NOT NULL FROM purchase_orders WHERE id = %s",
                      (po_id,)).fetchone() == ("expired_non_delivery", True)
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s",
                      (order["product_id"],)).fetchone() == (25, 0)
    assert db.execute("SELECT status, release_reason FROM stock_holds WHERE reference_id = %s",
                      (po_id,)).fetchone() == ("released", "expired_non_delivery")
    assert browser.post(f"/api/pos/{po_id}/receive", headers=key(buyer)).status_code == 409

    event_id, = db.execute("SELECT lifecycle_event_id FROM purchase_orders WHERE id = %s", (po_id,)).fetchone()
    db.execute("""
        INSERT INTO outbox_events (id, event_type, aggregate_type, aggregate_id, tenant_id, payload)
        VALUES (%s, 'po.expired', 'po', %s, %s, %s)
    """, (uuid7(), po_id, buyer_id, Jsonb({"status": "expired_non_delivery"})))
    _apply_expiry_metrics(worker)
    db.execute("UPDATE outbox_jobs SET status = 'pending' WHERE event_id = %s", (event_id,))
    _apply_expiry_metrics(worker)
    assert db.execute("SELECT terminal_outcomes, non_delivery FROM supplier_metrics WHERE supplier_tenant_id = %s",
                      (supplier_id,)).fetchone() == (1, 1)


def test_flagged_orders_wait_for_sla_then_release_without_penalty(browser, connect_as, accepted_order):
    buyer, supplier, order = accepted_order
    po_id = order["id"]
    db = connect_as()
    worker = connect_as("app_worker")
    assert browser.post(f"/api/pos/{po_id}/flag", headers=key(supplier), json={"reason": "Not my order"}).status_code == 404
    flagged = _flag(browser, buyer, po_id)
    assert flagged["status"] == "flagged"
    assert datetime.fromisoformat(flagged["admin_sla_deadline"]) - datetime.fromisoformat(flagged["flagged_at"]) == timedelta(days=7)
    _set_delivery_age(db, po_id, 170)
    advance_due_orders(worker)
    assert db.execute("SELECT status FROM purchase_orders WHERE id = %s", (po_id,)).fetchone() == ("flagged",)
    assert db.execute("SELECT status FROM stock_holds WHERE reference_id = %s", (po_id,)).fetchone() == ("active",)
    assert browser.get("/api/notifications", headers=auth_header(buyer)).json() == []

    db.execute("""
        UPDATE purchase_orders SET flagged_at = statement_timestamp() - interval '168 hours',
                                   admin_sla_deadline = statement_timestamp() WHERE id = %s
    """, (po_id,))
    advance_due_orders(worker)
    advance_due_orders(worker)
    assert db.execute("""
        SELECT status, resolved_at IS NOT NULL, resolved_by FROM purchase_orders WHERE id = %s
    """, (po_id,)).fetchone() == ("closed_unresolved", True, None)
    assert db.execute("SELECT status, release_reason FROM stock_holds WHERE reference_id = %s",
                      (po_id,)).fetchone() == ("released", "closed_unresolved")
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s",
                      (order["product_id"],)).fetchone() == (25, 0)
    assert db.execute("""
        SELECT event_type FROM outbox_events WHERE aggregate_id = %s AND event_type IN ('po.expired','po.closed_unresolved')
    """, (po_id,)).fetchall() == [("po.closed_unresolved",)]
    _apply_expiry_metrics(worker)
    assert db.execute("SELECT terminal_outcomes FROM supplier_metrics WHERE supplier_tenant_id = %s",
                      (supplier.json()["tenant_id"],)).fetchone() is None


def test_admin_queue_and_resolution_are_audited_and_tenant_accounts_cannot_resolve(browser, connect_as, accepted_order):
    buyer, _, order = accepted_order
    po_id = order["id"]
    route = f"/api/admin/pos/{po_id}/resolve"
    reason = {"reason": "Unable to confirm delivery"}
    assert browser.get("/api/admin/flagged-pos", headers=auth_header(buyer)).status_code == 403
    assert browser.post(route, headers=key(buyer), json=reason).status_code == 403
    tenant = connect_as("app_tenant")
    with pytest.raises(errors.InsufficientPrivilege):
        tenant.execute("SELECT app_advance_po_lifecycle(%s, %s, %s, NULL)", (po_id, uuid7(), reason["reason"]))

    email, account = register(browser)
    admin_id = account.json()["user_id"]
    connect_as("app_auth").execute("UPDATE users SET is_platform_admin = true WHERE id = %s", (admin_id,))
    admin = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD, "platform_admin": True})
    assert admin.status_code == 200
    assert browser.post(route, headers=key(admin), json=reason).status_code == 409
    _flag(browser, buyer, po_id)
    assert po_id in {row["id"] for row in browser.get("/api/admin/flagged-pos", headers=auth_header(admin)).json()}
    headers = key(admin)
    response = browser.post(route, headers=headers, json=reason)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "closed_unresolved"
    assert result["resolution_reason"] == reason["reason"]
    assert result["resolved_by"] == admin_id
    assert browser.post(route, headers=headers, json=reason).json() == result
    assert po_id not in {row["id"] for row in browser.get("/api/admin/flagged-pos", headers=auth_header(admin)).json()}
    db = connect_as()
    assert db.execute("""
        SELECT actor_kind, actor_user_id::text, payload->>'reason'
        FROM audit_log WHERE action = 'po.resolved' AND entity_id = %s
    """, (po_id,)).fetchall() == [("platform_admin", admin_id, reason["reason"])]


def test_sweep_skips_a_locked_order_and_late_receipt_prevents_expiry(browser, connect_as, accepted_order):
    buyer, _, order = accepted_order
    po_id = order["id"]
    db = connect_as()
    worker = connect_as("app_worker")
    _set_delivery_age(db, po_id, 170)
    with db.transaction():
        db.execute("SELECT id FROM purchase_orders WHERE id = %s FOR UPDATE", (po_id,))
        worker.execute("SET statement_timeout = '2s'")
        advance_due_orders(worker)
        assert db.execute("SELECT status FROM purchase_orders WHERE id = %s", (po_id,)).fetchone() == ("created",)
    assert browser.post(f"/api/pos/{po_id}/receive", headers=key(buyer)).status_code == 201
    advance_due_orders(worker)
    assert db.execute("SELECT status FROM purchase_orders WHERE id = %s", (po_id,)).fetchone() == ("received",)
    assert db.execute("SELECT count(*) FROM outbox_events WHERE aggregate_id = %s AND event_type = 'po.expired'",
                      (po_id,)).fetchone() == (0,)
