from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest
from psycopg import errors

from conftest import set_context
from test_auth_http import auth_header, register
from test_inventory import category, create_item, key
from test_procurement import future
from test_supplier_catalog import PROFILE, PROFILE_BODY, PRODUCTS, create_product
from ventureos.copilot.workflow import digest
from ventureos.fairmatch.service import sweep
from ventureos.platform import outbox
from ventureos.worker import subscriptions_for


COMMITMENTS = "/api/pools/commitments"
INVITATIONS = "/api/supplier/pool-rfqs"


def expect(response, code):
    assert response.status_code == code, response.text
    return response.json()


def commit(browser, category, *, spec="Grade AA", name="House coffee", **terms):
    _, account = register(browser)
    item = expect(create_item(browser, account, category, name=name, specs={"grade": spec}), 201)
    row = expect(browser.post(COMMITMENTS, headers=key(account), json={
        "buyer_item_id": item["id"], "desired_qty": "3", "min_qty": "2", "needed_by": future(7),
        "latitude": 12.97, "longitude": 77.59, **terms,
    }), 201)
    return account, item, row


def supplier_for(browser, category, *, price, on_hand="25", step="0.001", **profile):
    _, supplier = register(browser)
    expect(browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY | profile), 200)
    product = expect(create_product(browser, supplier, category, on_hand=on_hand, allocation_step=step), 201)
    expect(browser.put(f"{PRODUCTS}/{product['id']}/tiers", headers=key(supplier), json={"tiers": [
        {"min_qty": "5", "max_qty": "8", "unit_price": price},
        {"min_qty": "8", "unit_price": "1.25"},
    ]}), 200)
    return supplier, product


def submit(browser, supplier, product, rfq, *, qty="7", price="3", code=201):
    return expect(browser.post(f"/api/pool-rfqs/{rfq}/quotes", headers=key(supplier), json={
        "product_id": product["id"], "quantity": qty, "unit_price": price,
        "lead_time_days": 4, "delivery_by": future(4), "valid_until": future(1),
    }), code)


def detail(browser, account, pool_id):
    return expect(browser.get(f"/api/pools/{pool_id}", headers=auth_header(account)), 200)


def review(browser, buyer, pool_id):
    result = expect(browser.post(f"/api/pools/{pool_id}/allocations/review", headers=key(buyer)), 201)
    assert digest(result["payload"]) == result["payload_hash"]
    return {name: result[name] for name in ("approval_id", "payload_hash")}


def decide(browser, buyer, pool_id, review, *, action="approve", headers=None, code=200):
    return expect(browser.post(f"/api/pools/{pool_id}/allocations/{action}", headers=headers or key(buyer), json=review), code)


def begin_pool(browser, connect_as, category, *, step="0.001", fallback=False):
    buyers = [commit(browser, category) for _ in range(3)]
    supplier, product = supplier_for(browser, category, price="4" if fallback else "3", step=step)
    alternatives = [supplier_for(browser, category, price="2.50", on_hand="0")] if fallback else []
    db = connect_as()
    db.execute("""
        UPDATE pool_commitments c SET created_at = statement_timestamp() + sort.position * interval '1 millisecond'
        FROM unnest(%s::uuid[]) WITH ORDINALITY AS sort(id, position) WHERE c.id = sort.id
    """, ([row["id"] for _, _, row in buyers],))
    worker = connect_as("app_worker")
    sweep(worker)
    first = expect(browser.get(COMMITMENTS, headers=auth_header(buyers[0][0])), 200)[0]
    pool_id = first["pool_id"]
    assert detail(browser, buyers[0][0], pool_id)["status"] == "locked"
    invite, = expect(browser.get(INVITATIONS, headers=auth_header(supplier)), 200)
    assert set(invite) == {"id", "category_code", "specs", "base_unit", "quantity", "needed_by", "response_deadline",
                           "status", "region_lat", "region_lng", "region_radius_km"}
    assert Decimal(invite["quantity"]) == 9
    assert (invite["region_lat"], invite["region_lng"]) == ("13.0", "77.6")
    rfq = invite["id"]
    assert expect(browser.get("/api/supplier/rfqs", headers=auth_header(supplier)), 200) == []
    assert db.execute("SELECT tenant_id FROM rfqs WHERE id = %s", (rfq,)).fetchone() == (None,)
    return buyers, supplier, product, alternatives, db, worker, pool_id, rfq


def test_partial_pool_hold_fail_next_best_and_private_receipts(browser, browser_app, connect_as, category):
    buyers, supplier, product, alternatives, db, worker, pool, rfq = begin_pool(
        browser, connect_as, category, fallback=True,
    )
    cheaper, drained = alternatives[0]
    cheap_quote = submit(browser, cheaper, drained, rfq, price="2.50")
    submit(browser, supplier, product, rfq, price="1.25", code=422)
    submit(browser, supplier, product, rfq, price="4", qty="10", code=422)
    chosen = submit(browser, supplier, product, rfq, price="4")
    sweep(worker)
    assert detail(browser, buyers[0][0], pool)["status"] == "quoted"
    _, outsider = register(browser)
    assert expect(browser.get(INVITATIONS, headers=auth_header(outsider)), 200) == []
    assert browser.get(f"/api/pools/{pool}", headers=auth_header(outsider)).status_code == 404
    assert browser.get(f"/api/pools/{pool}", headers=auth_header(supplier)).status_code == 404
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (rfq,))
    sweep(worker)
    assert db.execute("SELECT selected_quote_id::text FROM demand_pools WHERE id = %s", (pool,)).fetchone() == (chosen["id"],)
    allocations = [detail(browser, buyer, pool)["allocation"] for buyer, _, _ in buyers]
    assert [Decimal(row["allocated_qty"]) for row in allocations] == list(map(Decimal, ("2.334", "2.333", "2.333")))
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (product["id"],)).fetchone() == (7,)
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (drained["id"],)).fetchone() == (0,)

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=buyers[0][0].json()["user_id"], tenant_id=buyers[0][0].json()["tenant_id"])
        assert tenant.execute("SELECT count(*) FROM pool_allocations WHERE pool_id = %s", (pool,)).fetchone() == (1,)
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute("UPDATE pool_allocations SET status = 'approved' WHERE pool_id = %s", (pool,))
    with tenant.transaction():
        set_context(tenant, user_id=supplier.json()["user_id"], tenant_id=supplier.json()["tenant_id"])
        assert tenant.execute("SELECT app_is_pool_buyer(%s)", (pool,)).fetchone() == (False,)
        assert tenant.execute("SELECT count(*) FROM pool_commitments WHERE pool_id = %s", (pool,)).fetchone() == (0,)
    assert browser.post(f"/api/quotes/{chosen['id']}/accept", headers=key(buyers[0][0])).status_code == 404

    approvals = [review(browser, buyer, pool) for buyer, _, _ in buyers]
    assert decide(browser, buyers[1][0], pool, approvals[0], code=404)["error"]["code"] == "APPROVAL_UNAVAILABLE"
    assert decide(browser, buyers[0][0], pool, approvals[0] | {"payload_hash": "0" * 64},
                  code=409)["error"]["code"] == "APPROVAL_MISMATCH"
    first_key = key(buyers[0][0])
    first = decide(browser, buyers[0][0], pool, approvals[0], headers=first_key)
    assert first == decide(browser, buyers[0][0], pool, approvals[0], headers=first_key)
    assert decide(browser, buyers[0][0], pool, approvals[0], code=409)["error"]["code"] == "APPROVAL_USED"
    sweep(worker)
    assert db.execute("SELECT count(*) FROM purchase_orders WHERE pool_id = %s", (pool,)).fetchone() == (0,)

    def approve(index):
        with TestClient(browser_app, base_url="https://testserver") as client:
            return decide(client, buyers[index][0], pool, approvals[index])["status"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(approve, [1, 2])) == ["approved", "approved"]
    sweep(worker)
    sweep(worker)
    assert db.execute("SELECT count(*), sum(quantity) FROM purchase_orders WHERE pool_id = %s", (pool,)).fetchone() == (3, 7)
    assert db.execute("SELECT status FROM quotes WHERE id = %s", (cheap_quote["id"],)).fetchone() == ("superseded",)
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (product["id"],)).fetchone() == (7,)

    for index, (buyer, item, _) in enumerate(buyers):
        order, = expect(browser.get("/api/pos", headers=auth_header(buyer)), 200)
        assert order["buyer_item_id"] == item["id"]
        assert order["pool_id"] == pool
        assert browser.post(f"/api/pos/{order['id']}/cancel", headers=key(buyer)).status_code == 403
        expect(browser.post(f"/api/pos/{order['id']}/receive", headers=key(buyer)), 201)
        assert Decimal(expect(browser.get(f"/api/items/{item['id']}", headers=auth_header(buyer)), 200)["quantity"]) == Decimal(allocations[index]["allocated_qty"])
        sweep(worker)
        assert detail(browser, buyer, pool)["status"] == ("committed" if index < 2 else "fulfilled")
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s", (product["id"],)).fetchone() == (18, 0)


@pytest.mark.parametrize("outcome", ["declined", "approval_timeout", "stock_unavailable", "no_eligible_quote"])
def test_pool_fallback(browser, connect_as, category, outcome):
    buyers, supplier, product, _, db, worker, pool, rfq = begin_pool(browser, connect_as, category, step="0.500")
    if outcome != "no_eligible_quote":
        submit(browser, supplier, product, rfq)
    if outcome == "stock_unavailable":
        db.execute("UPDATE catalog_products SET on_hand = 0 WHERE id = %s", (product["id"],))
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (rfq,))
    sweep(worker)
    if outcome in ("declined", "approval_timeout"):
        assert [Decimal(detail(browser, buyer, pool)["allocation"]["allocated_qty"]) for buyer, _, _ in buyers] == [
            Decimal("2.5"), Decimal("2.5"), Decimal("2"),
        ]
        buyer = buyers[0][0]
        token = review(browser, buyer, pool)
        if outcome == "declined":
            second = buyers[1][0]
            second_review = review(browser, second, pool)
            decide(browser, buyer, pool, token, action="decline")
            assert decide(browser, second, pool, second_review, code=409)["error"]["code"] == "POOL_APPROVAL_STALE"
        else:
            db.execute("UPDATE demand_pools SET acceptance_deadline = clock_timestamp() WHERE id = %s", (pool,))
            assert decide(browser, buyer, pool, token, code=409)["error"]["code"] == "POOL_APPROVAL_STALE"
        sweep(worker)
    sweep(worker)
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (product["id"],)).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM purchase_orders WHERE pool_id = %s", (pool,)).fetchone() == (0,)
    for buyer, item, _ in buyers:
        result = detail(browser, buyer, pool)
        assert (result["status"], result["expiry_reason"]) == ("expired", outcome)
        draft, = expect(browser.get("/api/rfqs", headers=auth_header(buyer)), 200)
        assert draft["id"] == result["commitment"]["fallback_rfq_id"] and draft["buyer_item_id"] == item["id"]


def test_compatibility_withdrawal_and_below_moq_deadline(browser, connect_as, category):
    buyer, _, original = commit(browser, category, desired_qty="2")
    _, _, wrong_spec = commit(browser, category, spec="Grade AB")
    _, _, too_far = commit(browser, category, latitude=20)
    _, _, unrelated = commit(browser, category, name="Espresso machine")
    second, _, matching = commit(browser, category, desired_qty="2")
    supplier, _ = supplier_for(browser, category, price="3")
    db = connect_as()
    worker = connect_as("app_worker")
    sweep(worker)
    lookup = {str(row_id): str(pool_id) for row_id, pool_id in db.execute(
        "SELECT id, pool_id FROM pool_commitments WHERE category_code = %s", (category,),
    )}
    pool = lookup[original["id"]]
    assert lookup[matching["id"]] == pool
    assert len({pool, *(lookup[row["id"]] for row in [wrong_spec, too_far, unrelated])}) == 4
    assert browser.delete(f"{COMMITMENTS}/{matching['id']}", headers=key(buyer)).status_code == 404
    assert expect(browser.delete(f"{COMMITMENTS}/{matching['id']}", headers=key(second)), 200)["status"] == "withdrawn"
    assert browser.get(f"/api/pools/{pool}", headers=auth_header(second)).status_code == 404
    db.execute("UPDATE demand_pools SET created_at = clock_timestamp() - interval '73 hours' WHERE id = %s", (pool,))
    sweep(worker)
    assert detail(browser, buyer, pool)["expiry_reason"] == "below_moq"
    assert expect(browser.get(INVITATIONS, headers=auth_header(supplier)), 200) == []


def test_outbox_delivers_pool_prompt_and_fallback(browser, connect_as, category):
    buyers, supplier, product, _, db, worker, pool, rfq = begin_pool(browser, connect_as, category)
    submit(browser, supplier, product, rfq)
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (rfq,))
    sweep(worker)
    buyer = buyers[0][0]
    decide(browser, buyer, pool, review(browser, buyer, pool), action="decline")
    sweep(worker)
    subscriptions = subscriptions_for(None)
    while outbox.dispatch(worker, subscriptions):
        pass
    while outbox.run_one(worker, subscriptions, "fairmatch-test"):
        pass
    for buyer, _, _ in buyers:
        notifications = expect(browser.get("/api/notifications", headers=auth_header(buyer)), 200)
        assert {row["kind"] for row in notifications if row["payload"].get("pool_id") == pool} == {
            "pool.allocation_proposed", "pool.fallback",
        }


def test_pool_supplier_cancellation_and_flagged_sla(browser, connect_as, category):
    from test_auth_http import AUTH, PASSWORD

    buyers, supplier, product, _, db, worker, pool, rfq = begin_pool(browser, connect_as, category)
    submit(browser, supplier, product, rfq)
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (rfq,))
    sweep(worker)
    for buyer, _, _ in buyers:
        decide(browser, buyer, pool, review(browser, buyer, pool))
    sweep(worker)
    orders = [expect(browser.get("/api/pos", headers=auth_header(buyer)), 200)[0] for buyer, _, _ in buyers]
    expect(browser.post(f"/api/pos/{orders[0]['id']}/supplier-cancel", headers=key(supplier)), 200)
    flag_path = f"/api/pos/{orders[1]['id']}/flag"
    expect(browser.post(flag_path, headers=key(buyers[1][0]), json={"reason": "Delivery disputed"}), 200)
    email, admin = register(browser)
    connect_as("app_auth").execute("UPDATE users SET is_platform_admin = true WHERE id = %s", (admin.json()["user_id"],))
    admin = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD, "platform_admin": True})
    assert admin.status_code == 200
    subscriptions = subscriptions_for(None)
    while outbox.dispatch(worker, subscriptions):
        pass
    while outbox.run_one(worker, subscriptions, "fairmatch-test"):
        pass
    alert = expect(browser.get("/api/admin/notifications", headers=auth_header(admin)), 200)[0]
    assert alert["payload"] == {"po_id": orders[1]["id"]}
    assert browser.get("/api/admin/notifications", headers=auth_header(buyers[1][0])).status_code == 403
    assert expect(browser.post(f"/api/admin/notifications/{alert['id']}/read", headers=key(admin)), 200)["read_at"]
    db.execute("""
        UPDATE purchase_orders SET flagged_at = statement_timestamp() - interval '169 hours',
            admin_sla_deadline = statement_timestamp() - interval '1 hour' WHERE id = %s
    """, (orders[1]["id"],))
    from ventureos.worker import sweep as worker_sweep
    worker_sweep(worker)
    assert expect(browser.get(f"/api/pos/{orders[1]['id']}", headers=auth_header(buyers[1][0])), 200)["status"] == "closed_unresolved"
    assert detail(browser, buyers[1][0], pool)["status"] == "committed"
    expect(browser.post(f"/api/pos/{orders[2]['id']}/receive", headers=key(buyers[2][0])), 201)
    worker_sweep(worker)
    assert detail(browser, buyers[2][0], pool)["status"] == "fulfilled"
    assert db.execute("SELECT reserved_qty FROM catalog_products WHERE id = %s", (product["id"],)).fetchone() == (0,)
    assert db.execute("""
        SELECT supplier_cancels, non_delivery FROM supplier_metrics WHERE supplier_tenant_id = %s
    """, (supplier.json()["tenant_id"],)).fetchone() == (1, 0)


def test_pool_review_expiry_and_changed_inventory(browser, connect_as, category):
    buyers, supplier, product, _, db, worker, pool, rfq = begin_pool(browser, connect_as, category)
    submit(browser, supplier, product, rfq)
    db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (rfq,))
    sweep(worker)
    first, item, _ = buyers[0]
    old_review = review(browser, first, pool)
    db.execute("UPDATE action_approvals SET expires_at = clock_timestamp() WHERE id = %s", (old_review["approval_id"],))
    assert decide(browser, first, pool, old_review, code=410)["error"]["code"] == "APPROVAL_EXPIRED"
    for buyer, _, _ in buyers:
        decide(browser, buyer, pool, review(browser, buyer, pool))
    expect(browser.patch(f"/api/items/{item['id']}", headers=key(first), json={"specs": {"grade": "Grade AB"}}), 200)
    sweep(worker)
    assert detail(browser, first, pool)["expiry_reason"] == "item_changed"
    assert db.execute("SELECT count(*) FROM purchase_orders WHERE pool_id = %s", (pool,)).fetchone() == (0,)


def test_largest_remainder_rejects_caps_minimum_and_inexact_steps():
    from ventureos.fairmatch.allocation import allocate

    later = [{"id": 3, "created_at": 2, "desired_qty": Decimal("3"), "min_qty": Decimal("2")}]
    tied = later + [
        {"id": relative_id, "created_at": 1, "desired_qty": Decimal("3"), "min_qty": Decimal("2")}
        for relative_id in (2, 1)
    ]
    assert allocate(tied, Decimal("7"), Decimal("0.001")) == {
        1: Decimal("2.334"), 2: Decimal("2.333"), 3: Decimal("2.333"),
    }
    assert allocate(tied, Decimal("5.5"), Decimal("0.5")) is None
    assert allocate(tied, Decimal("7.1"), Decimal("0.5")) is None
    cap = [{"id": 1, "created_at": 1, "desired_qty": Decimal("2.3"), "min_qty": Decimal("1")}]
    assert allocate(cap, Decimal("2.5"), Decimal("0.5")) is None
    assert allocate(cap + later, Decimal("5"), Decimal("0.5")) == {1: Decimal("2"), 3: Decimal("3")}
