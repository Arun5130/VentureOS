from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from time import monotonic, sleep
from uuid import UUID

from fastapi.testclient import TestClient
import pytest
from psycopg import errors
from uuid6 import uuid7

from conftest import set_context
from test_auth_http import AUTH, PASSWORD, auth_header, register
from test_inventory import category, key
from ventureos.suppliers.service import price_for_quantity

PROFILE = "/api/supplier/profile"
PRODUCTS = "/api/supplier/products"
SEARCH = "/api/suppliers/search"
PROFILE_BODY = {
    "display_name": "Wholesale coffee",
    "address_text": "Coffee district",
    "latitude": 12.97,
    "longitude": 77.59,
}


def create_product(browser, supplier, category, **changes):
    return browser.post(PRODUCTS, headers=key(supplier), json={
        "name": "Roasted arabica coffee", "category_code": category,
        "specs": {"grade": "Grade AA"}, "base_unit": "kg", "moq": "5", "on_hand": "25",
        "pack_size": "2.5", "lead_time_days": 2, "gst_rate": 5, **changes,
    })


def test_profile_catalog_permissions_and_keyword_search(browser, connect_as, category):
    _, supplier = register(browser)
    _, buyer = register(browser)
    assert browser.get(PROFILE, headers=auth_header(supplier)).status_code == 404
    assert browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY | {"latitude": 91}).status_code == 422
    assert browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY | {"verification_status": "verified"}).status_code == 422
    profile = browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY)
    assert profile.status_code == 200
    assert profile.json()["verification_status"] == "unverified"
    assert create_product(browser, supplier, category, pack_size="0").status_code == 422
    assert create_product(browser, supplier, category, on_hand="-1").status_code == 422

    created = create_product(browser, supplier, category)
    assert created.status_code == 201
    product = created.json()
    assert product["specs"] == {"grade": "grade-aa"}
    assert Decimal(product["available"]) == 25
    assert product["embedding_status"] == "pending"
    assert browser.get(PRODUCTS, headers=auth_header(buyer)).json() == []
    assert browser.patch(f"{PRODUCTS}/{product['id']}", headers=key(buyer), json={"name": "Other"}).status_code == 404

    found = browser.get(SEARCH, headers=auth_header(buyer), params={
        "q": "arabica", "category_code": category, "base_unit": "kg", "quantity": 10,
    }).json()
    assert found["mode"] == "trigram"
    assert found["products"][0]["supplier"]["display_name"] == PROFILE_BODY["display_name"]
    assert found["products"][0]["id"] == product["id"]
    assert browser.get(SEARCH, headers=auth_header(buyer), params={
        "q": "arabica", "category_code": category, "quantity": 26,
    }).json()["products"] == []

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=supplier.json()["user_id"], tenant_id=supplier.json()["tenant_id"])
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute("UPDATE supplier_profiles SET verification_status = 'verified' WHERE tenant_id = %s",
                           (supplier.json()["tenant_id"],))
        with pytest.raises(errors.CheckViolation), tenant.transaction():
            tenant.execute("UPDATE catalog_products SET pack_size = 'NaN' WHERE id = %s", (product["id"],))


def test_half_open_price_ranges_and_atomic_replacement(browser, connect_as, category):
    _, supplier = register(browser)
    product_id = create_product(browser, supplier, category).json()["id"]
    route = f"{PRODUCTS}/{product_id}/tiers"
    body = {"tiers": [
        {"min_qty": "10", "unit_price": "9.5000"},
        {"min_qty": "5", "max_qty": "10", "unit_price": "10.0000"},
    ]}
    headers = key(supplier)
    result = browser.put(route, headers=headers, json=body)
    assert result.status_code == 200
    assert browser.put(route, headers=headers, json=body).json() == result.json()
    rejected = browser.put(route, headers=key(supplier), json={"tiers": [
        {"min_qty": "5", "max_qty": "11", "unit_price": "10"},
        {"min_qty": "10", "unit_price": "9"},
    ]})
    assert rejected.status_code == 422
    assert len(browser.get(PRODUCTS, headers=auth_header(supplier)).json()[0]["tiers"]) == 2

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=supplier.json()["user_id"], tenant_id=supplier.json()["tenant_id"])
        assert price_for_quantity(tenant, UUID(product_id), Decimal("4.999")) is None
        assert price_for_quantity(tenant, UUID(product_id), Decimal("9.999")) == Decimal("10")
        assert price_for_quantity(tenant, UUID(product_id), Decimal("10")) == Decimal("9.5")
        with pytest.raises(errors.ExclusionViolation), tenant.transaction():
            tenant.execute("""
                INSERT INTO price_tiers (id, product_id, min_qty, max_qty, unit_price) VALUES (%s, %s, 9, 12, 1)
            """, (uuid7(), product_id))


def test_archiving_keeps_existing_holds_and_removes_marketplace_rows(browser, connect_as, category):
    _, supplier = register(browser)
    _, buyer = register(browser)
    product_id = create_product(browser, supplier, category).json()["id"]
    body = {"tiers": [{"min_qty": "5", "unit_price": "9.5000"}]}
    assert browser.put(f"{PRODUCTS}/{product_id}/tiers", headers=key(supplier), json=body).status_code == 200
    db = connect_as()
    db.execute("UPDATE catalog_products SET reserved_qty = 20 WHERE id = %s", (product_id,))
    db.execute("""
        INSERT INTO stock_holds (id, kind, supplier_tenant_id, product_id, reference_id, quantity, expires_at)
        VALUES (%s, 'pool_acceptance', %s, %s, %s, 20, clock_timestamp() + interval '1 day')
    """, (uuid7(), supplier.json()["tenant_id"], product_id, uuid7()))

    route = f"{PRODUCTS}/{product_id}"
    assert browser.patch(route, headers=key(supplier), json={"on_hand": "19"}).status_code == 409
    headers = key(supplier)
    archived = browser.delete(route, headers=headers)
    assert archived.status_code == 200 and archived.json()["archived_at"]
    assert browser.delete(route, headers=headers).json() == archived.json()
    assert browser.get(PRODUCTS, headers=auth_header(supplier)).json() == []
    assert browser.get(SEARCH, headers=auth_header(buyer), params={"category_code": category}).json()["products"] == []
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (product_id,)).fetchone() == (20,)
    assert db.execute("SELECT quantity FROM stock_holds WHERE product_id = %s", (product_id,)).fetchone() == (20,)

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=buyer.json()["user_id"], tenant_id=buyer.json()["tenant_id"])
        assert tenant.execute("SELECT 1 FROM price_tiers WHERE product_id = %s", (product_id,)).fetchone() is None


def test_badge_follows_verification_before_the_worker_runs(browser, connect_as):
    _, supplier = register(browser)
    billing = browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY)
    assert billing.status_code == 200
    pending = browser.post("/api/supplier/verification-request", headers=key(supplier))
    assert pending.status_code == 201
    assert browser.get(PROFILE, headers=auth_header(supplier)).json()["verification_status"] == "pending"

    email, reviewer = register(browser)
    auth = connect_as("app_auth")
    auth.execute("UPDATE users SET is_platform_admin = true WHERE id = %s", (reviewer.json()["user_id"],))
    admin = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD, "platform_admin": True})
    assert admin.status_code == 200
    decision = browser.post(f"/api/admin/verification-requests/{pending.json()['id']}/decide",
                            headers=key(admin), json={"status": "approved", "reason": "Records match"})
    assert decision.status_code == 200
    verified = browser.get(PROFILE, headers=auth_header(supplier)).json()
    assert verified["verification_status"] == "verified"
    assert verified["verified_at"] == decision.json()["reviewed_at"]

    _, existing = register(browser)
    request = browser.post("/api/supplier/verification-request", headers=key(existing))
    assert request.status_code == 201
    decision = browser.post(f"/api/admin/verification-requests/{request.json()['id']}/decide",
                            headers=key(admin), json={"status": "rejected", "reason": "Records incomplete"})
    assert decision.status_code == 200
    created_profile = browser.put(PROFILE, headers=key(existing), json=PROFILE_BODY)
    assert created_profile.status_code == 200
    assert created_profile.json()["verification_status"] == "rejected"
    assert created_profile.json()["verified_at"] is None


def test_search_text_change_requeues_embedding_without_hiding_catalog(browser, connect_as, category):
    _, supplier = register(browser)
    _, buyer = register(browser)
    product_id = create_product(browser, supplier, category).json()["id"]
    db = connect_as()
    vector = "[" + ",".join(["1"] + ["0"] * 1535) + "]"
    db.execute(
        "UPDATE catalog_products SET embedding_status = 'ready', embedding = %s::vector WHERE id = %s",
        (vector, product_id),
    )
    route = f"{PRODUCTS}/{product_id}"
    assert browser.patch(route, headers=key(supplier), json={"on_hand": "30"}).json()["embedding_status"] == "ready"
    assert browser.patch(route, headers=key(supplier), json={"name": "Roasted robusta"}).json()["embedding_status"] == "pending"
    assert db.execute("SELECT embedding IS NULL FROM catalog_products WHERE id = %s", (product_id,)).fetchone() == (True,)
    assert db.execute(
        "SELECT event_type FROM outbox_events WHERE aggregate_id = %s ORDER BY id", (product_id,)
    ).fetchall() == [("catalog.product_created",), ("catalog.product_updated",)]
    assert browser.get(SEARCH, headers=auth_header(buyer), params={
        "q": "robusta", "category_code": category,
    }).json()["products"][0]["id"] == product_id


def test_profile_created_during_review_inherits_the_committed_badge(browser, browser_app, connect_as):
    _, supplier = register(browser)
    _, reviewer = register(browser)
    pending = browser.post("/api/supplier/verification-request", headers=key(supplier))
    assert pending.status_code == 201
    admin = connect_as("app_admin")
    inspector = connect_as()

    def create_profile():
        with closing(TestClient(browser_app, base_url="https://testserver")) as client:
            return client.put(PROFILE, headers=key(supplier), json=PROFILE_BODY)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with admin.transaction():
            admin.execute(
                "UPDATE verification_requests SET status = 'approved', reviewed_by = %s, reviewed_at = now() WHERE id = %s",
                (reviewer.json()["user_id"], pending.json()["id"]),
            )
            creating = executor.submit(create_profile)
            deadline = monotonic() + 5
            while inspector.execute("""
                SELECT 1 FROM pg_stat_activity WHERE usename = 'app_tenant' AND wait_event = 'advisory'
            """).fetchone() is None:
                assert not creating.done() and monotonic() < deadline
                sleep(0.02)
        profile = creating.result(timeout=5)
    assert profile.status_code == 200
    assert profile.json()["verification_status"] == "verified"
