from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from psycopg import errors

from conftest import set_context
from test_auth_http import auth_header, register
from test_inventory import category, create_item, key, move
from test_procurement import future, request_data
from test_receipts import accepted_order
from test_supplier_catalog import PROFILE, PROFILE_BODY, PRODUCTS, create_product
from ventureos.business import service as inventory
from ventureos.intelligence.forecasting import week_start
from ventureos.intelligence import service as intelligence
from ventureos.platform import outbox
from ventureos.procurement import service as procurement
from ventureos.worker import subscriptions_for, sweep_intelligence


REORDERS = "/api/reorder-recommendations"


def expect(response, status):
    assert response.status_code == status, response.text
    return response.json()


def import_weeks(browser, buyer, item, amounts):
    local = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    monday = week_start(local)
    lines = ["item_id,occurred_at,quantity,unit"]
    for offset, amount in enumerate(amounts, start=1):
        lines.append(f"{item['id']},{monday - timedelta(weeks=offset)},{amount},kg")
    receipt = expect(browser.post("/api/items/import-csv", headers=key(buyer) | {"Content-Type": "text/csv"},
                                  content="\n".join(lines)), 200)
    assert receipt["imported"] == len(amounts)
    return monday


def invalidate(worker, *scopes):
    for tenant, item in scopes:
        intelligence.invalidate(worker, tenant, item, datetime.now(UTC) + timedelta(minutes=1))


def test_advisory_reorder_and_dismissal_isolation(browser, connect_as, category):
    _, buyer = register(browser)
    _, outsider = register(browser)
    _, supplier = register(browser)
    item = expect(create_item(browser, buyer, category), 201)
    path = f"/api/items/{item['id']}/forecast"
    assert expect(browser.get(path, headers=auth_header(buyer)), 404)["error"]["code"] == "FORECAST_NOT_FOUND"
    expect(move(browser, key(buyer), item["id"], "58"), 201)
    monday = import_weeks(browser, buyer, item, ["14"] * 4)

    product = expect(create_product(browser, supplier, category, allocation_step="0.500"), 201)
    expect(browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY), 200)
    expect(browser.put(f"{PRODUCTS}/{product['id']}/tiers", headers=key(supplier), json={"tiers": [
        {"min_qty": "5", "max_qty": "10", "unit_price": "12"},
        {"min_qty": "10", "unit_price": "8"},
    ]}), 200)
    rfq = {"buyer_item_id": item["id"], "quantity": "8", "needed_by": future(6), "budget_unit_price": "9"}
    expect(browser.post("/api/rfqs", headers=key(buyer), json=rfq), 201)

    worker = connect_as("app_worker")
    sweep_intelligence(worker)
    forecast = expect(browser.get(path, headers=auth_header(buyer)), 200)
    assert forecast["model_kind"] == "moving_average" and forecast["low_confidence"]
    assert forecast["history_weeks"] == 4
    assert forecast["predictions"][0] == {"week_start": monday.isoformat(), "quantity": "14.000"}
    assert len(forecast["predictions"]) == 4
    assert expect(browser.get(path, headers=auth_header(outsider)), 404)["error"]["code"] == "ITEM_NOT_FOUND"

    recommendation, = expect(browser.get(REORDERS, headers=auth_header(buyer)), 200)
    assert Decimal(recommendation["recommended_qty"]) == 16
    assert Decimal(recommendation["reorder_point"]) == 4
    assert Decimal(recommendation["safety_stock"]) == 0
    evidence = recommendation["evidence"]
    assert (evidence["on_hand"], evidence["on_order"], evidence["budget_unit_price"], evidence["estimated_total"]) == (
        "2.000", "0", "9.0000", "134.40",
    )
    dismiss = f"{REORDERS}/{recommendation['id']}/dismiss"
    assert browser.post(dismiss, headers=key(outsider)).status_code == 404
    assert expect(browser.get(REORDERS, headers=auth_header(outsider)), 200) == []
    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=outsider.json()["user_id"], tenant_id=outsider.json()["tenant_id"])
        assert tenant.execute("SELECT id FROM forecasts WHERE item_id = %s", (item["id"],)).fetchone() is None
        assert tenant.execute("SELECT id FROM reorder_recommendations WHERE item_id = %s", (item["id"],)).fetchone() is None
    with tenant.transaction():
        set_context(tenant, user_id=buyer.json()["user_id"], tenant_id=buyer.json()["tenant_id"])
        with pytest.raises(errors.InsufficientPrivilege), tenant.transaction():
            tenant.execute("UPDATE forecasts SET low_confidence = false WHERE item_id = %s", (item["id"],))
    headers = key(buyer)
    response = expect(browser.post(dismiss, headers=headers), 200)
    assert expect(browser.post(dismiss, headers=headers), 200) == response
    assert browser.post(dismiss, headers=key(buyer)).status_code == 409

    scope = buyer.json()["tenant_id"], item["id"]
    invalidate(worker, scope)
    sweep_intelligence(worker)
    assert expect(browser.get(REORDERS, headers=auth_header(buyer)), 200) == []
    expect(move(browser, key(buyer), item["id"], "1", kind="adjustment"), 201)
    subscriptions = {name: consumers for name, consumers in subscriptions_for(None).items() if name[0] == "stock.movement_recorded"}
    while outbox.dispatch(worker, subscriptions):
        pass
    while outbox.run_one(worker, subscriptions, "planning-test"):
        pass
    invalidate(worker, scope)
    sweep_intelligence(worker)
    changed, = expect(browser.get(REORDERS, headers=auth_header(buyer)), 200)
    assert changed["id"] != recommendation["id"] and Decimal(changed["recommended_qty"]) == 15
    expect(browser.post("/api/rfqs", headers=key(buyer), json=rfq | {"budget_unit_price": "7"}), 201)
    invalidate(worker, scope)
    sweep_intelligence(worker)
    assert expect(browser.get(REORDERS, headers=auth_header(buyer)), 200) == []


def test_xgboost_cutoff_excludes_current_week_and_late_ingestion(browser, connect_as, category):
    pytest.importorskip("xgboost")
    _, buyer = register(browser)
    item = expect(create_item(browser, buyer, category), 201)
    monday = import_weeks(browser, buyer, item, [str(12 + index % 3) for index in range(12)])
    worker = connect_as("app_worker")
    item_id, tenant_id = item["id"], buyer.json()["tenant_id"]
    sweep_intelligence(worker)
    path = f"/api/items/{item_id}/forecast"
    before = expect(browser.get(path, headers=auth_header(buyer)), 200)
    assert before["model_kind"] == "xgboost" and before["low_confidence"] is False
    assert before["baseline_metrics"]["selected"] == "xgboost"
    assert before["predictions"][0]["week_start"] == monday.isoformat()

    # Hold the historical observation timestamp fixed while adding later ledger data.
    known_at, = worker.execute("SELECT refreshed_at FROM forecasts WHERE id = %s", (before["id"],)).fetchone()
    expect(move(browser, key(buyer), item_id, "-400", kind="consumption"), 201)
    import_weeks(browser, buyer, item, ["500"])
    with worker.transaction():
        current = inventory.planning_item(worker, tenant_id, item_id)
        on_order, budget = procurement.reorder_context(worker, current)
        intelligence.refresh(worker, current, on_order=on_order, budget_unit_price=budget,
                             known_at=known_at)
    after = expect(browser.get(path, headers=auth_header(buyer)), 200)
    assert before["predictions"] == after["predictions"]
    invalidate(worker, (tenant_id, item_id))
    sweep_intelligence(worker)
    updated = expect(browser.get(path, headers=auth_header(buyer)), 200)
    assert updated["predictions"] != before["predictions"]


def test_on_order_and_observed_supplier_lead_time_change_reorder(browser, connect_as, category, accepted_order):
    buyer, supplier, order = accepted_order
    tenant_id, item_id = buyer.json()["tenant_id"], order["buyer_item_id"]
    expect(browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY), 200)
    expect(browser.put(f"{PRODUCTS}/{order['product_id']}/tiers", headers=key(supplier),
                       json={"tiers": [{"min_qty": "5", "unit_price": "8"}]}), 200)
    expect(browser.patch(f"{PRODUCTS}/{order['product_id']}", headers=key(supplier),
                         json={"on_hand": "100"}), 200)
    expect(move(browser, key(buyer), item_id, "42"), 201)
    import_weeks(browser, buyer, {"id": item_id}, ["14"] * 4)
    worker = connect_as("app_worker")
    sweep_intelligence(worker)
    first, = expect(browser.get(REORDERS, headers=auth_header(buyer)), 200)
    assert Decimal(first["evidence"]["on_order"]) == 10
    assert first["evidence"]["lead_time_source"] == "catalog"
    assert Decimal(first["recommended_qty"]) == 22

    db = connect_as()
    db.execute("UPDATE purchase_orders SET created_at = clock_timestamp() - interval '5 days' WHERE id = %s", (order["id"],))
    receipt = expect(browser.post(f"/api/pos/{order['id']}/receive", headers=key(buyer)), 201)
    receipt_contract = ("po.received", 1)
    subscriptions = {receipt_contract: subscriptions_for(None)[receipt_contract]}
    outbox.dispatch(worker, subscriptions)
    db.execute("UPDATE outbox_jobs SET available_at = '1970-01-01' WHERE event_id = %s", (receipt["id"],))
    while outbox.run_one(worker, subscriptions, "planning-receipt"):
        pass
    invalidate(worker, (tenant_id, item_id))
    sweep_intelligence(worker)
    updated, = expect(browser.get(REORDERS, headers=auth_header(buyer)), 200)
    assert Decimal(updated["evidence"]["on_order"]) == 0
    assert updated["lead_time_days"] == 5
    assert updated["evidence"]["lead_time_source"] == "receipts"
    assert updated["evidence"]["receipt_count"] == 1
    assert Decimal(updated["recommended_qty"]) == 28


def test_planning_skips_an_inventory_write_lock_and_retries(browser, connect_as, category):
    _, buyer = register(browser)
    locked = expect(create_item(browser, buyer, category, name="Locked"), 201)["id"]
    available = expect(create_item(browser, buyer, category, name="Available"), 201)["id"]
    tenant = connect_as("app_tenant")
    worker = connect_as("app_worker")
    tenant_id, user_id = buyer.json()["tenant_id"], buyer.json()["user_id"]

    with tenant.transaction():
        set_context(tenant, user_id=user_id, tenant_id=tenant_id)
        inventory.get_item(tenant, locked, lock=True)
        with worker.transaction():
            worker.execute("SET LOCAL lock_timeout = '500ms'")
            sweep_intelligence(worker)
        assert worker.execute("""
            SELECT item_id::text FROM forecasts WHERE tenant_id = %s
        """, (tenant_id,)).fetchall() == [(available,)]

    sweep_intelligence(worker)
    assert worker.execute("""
        SELECT count(*) FROM forecasts WHERE tenant_id = %s AND item_id = %s
    """, (tenant_id, locked)).fetchone() == (1,)


def test_native_forecast_failure_falls_back_and_allows_other_items_to_finish(browser, connect_as, category, monkeypatch):
    pytest.importorskip("xgboost")
    from ventureos.intelligence import xgboost_model

    _, buyer = register(browser)
    failing = expect(create_item(browser, buyer, category, name="Fails on prediction"), 201)
    healthy = expect(create_item(browser, buyer, category, name="Healthy history"), 201)
    import_weeks(browser, buyer, failing, ["141.25"] * 12)
    import_weeks(browser, buyer, healthy, ["6"] * 12)
    predict = xgboost_model.xgboost_forecast

    def fail_for_one_item(history):
        if history[-1].quantity == Decimal("141.25"):
            raise xgboost_model.XGBoostError("fixture native prediction failure")
        return predict(history)

    worker = connect_as("app_worker")
    failing_path = f"/api/items/{failing['id']}/forecast"
    with monkeypatch.context() as patch:
        patch.setattr(xgboost_model, "xgboost_forecast", fail_for_one_item)
        sweep_intelligence(worker)
    fallback = expect(browser.get(failing_path, headers=auth_header(buyer)), 200)
    assert fallback["model_kind"] == "moving_average" and fallback["low_confidence"]
    assert [week["quantity"] for week in fallback["predictions"]] == ["141.250"] * 4
    other = expect(browser.get(f"/api/items/{healthy['id']}/forecast", headers=auth_header(buyer)), 200)
    assert other["model_kind"] == "xgboost" and not other["low_confidence"]

    invalidate(worker, (buyer.json()["tenant_id"], failing["id"]))
    sweep_intelligence(worker)
    recovered = expect(browser.get(failing_path, headers=auth_header(buyer)), 200)
    assert recovered["id"] == fallback["id"]
    assert recovered["model_kind"] == "xgboost" and not recovered["low_confidence"]


def test_dismissed_reorder_stays_hidden_when_only_the_calendar_rolls(browser, connect_as, category):
    _, buyer = register(browser)
    _, supplier = register(browser)
    item = expect(create_item(browser, buyer, category), 201)
    monday = import_weeks(browser, buyer, item, ["14"] * 4)
    expect(browser.put(PROFILE, headers=key(supplier), json=PROFILE_BODY), 200)
    product = expect(create_product(browser, supplier, category, on_hand="100"), 201)
    tiers = f"{PRODUCTS}/{product['id']}/tiers"
    expect(browser.put(tiers, headers=key(supplier), json={"tiers": [{"min_qty": "5", "unit_price": "8"}]}), 200)
    worker = connect_as("app_worker")

    def refresh_on(day):
        # Both synthetic observation times fall in the same week, after the real imports.
        date = monday + timedelta(weeks=1, days=day)
        known_at = datetime.combine(date, time(12), ZoneInfo("Asia/Kolkata"))
        with worker.transaction():
            current = inventory.planning_item(worker, buyer.json()["tenant_id"], item["id"])
            intelligence.refresh(worker, current, on_order=Decimal(0), budget_unit_price=None, known_at=known_at)

    refresh_on(1)
    first, = expect(browser.get(REORDERS, headers=auth_header(buyer)), 200)
    assert first["evidence"]["elapsed_days_in_week"] == 1
    expect(browser.post(f"{REORDERS}/{first['id']}/dismiss", headers=key(buyer)), 200)
    refresh_on(2)
    assert expect(browser.get(REORDERS, headers=auth_header(buyer)), 200) == []

    expect(browser.put(tiers, headers=key(supplier), json={"tiers": [{"min_qty": "5", "unit_price": "9"}]}), 200)
    refresh_on(2)
    changed, = expect(browser.get(REORDERS, headers=auth_header(buyer)), 200)
    assert changed["id"] != first["id"]
    assert changed["recommended_qty"] == first["recommended_qty"]
    assert changed["evidence"]["unit_price"] == "9.0000"
