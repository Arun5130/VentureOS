from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest

from conftest import set_context
from test_auth_http import auth_header, register
from test_inventory import category, key
from test_procurement import RFQS, SUPPLIER_RFQS, request_data
from test_supplier_catalog import create_product
from ventureos.procurement.scoring import recommend_counter_price


@pytest.fixture
def counter_request(browser, connect_as, request_data):
    buyer, supplier, _, route, invitation, terms = request_data
    db = connect_as()
    db.execute("UPDATE catalog_products SET on_hand = 20 WHERE id = %s", (terms["product_id"],))
    assert browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).status_code == 200
    quoted = browser.post(f"{route}/quotes", headers=key(supplier), json=terms)
    assert quoted.status_code == 201, quoted.text
    return buyer, supplier, route, quoted.json()


def _recommend(browser, buyer, route, quote_id, headers=None):
    return browser.post(
        f"{route}/counter-recommendations", headers=headers or key(buyer), json={"quote_id": quote_id},
    )


def test_counter_uses_comparable_quotes_and_stays_private_until_explicit_send(browser, connect_as, request_data, category):
    buyer, supplier, draft, _, _, terms = request_data
    _, comparable = register(browser)
    _, incompatible = register(browser)
    invitation = {"supplier_tenant_ids": [
        account.json()["tenant_id"] for account in (supplier, comparable, incompatible)
    ]}

    rfq = browser.post(RFQS, headers=key(buyer), json=draft | {"budget_unit_price": "3.10"}).json()
    route = f"{RFQS}/{rfq['id']}"
    assert browser.post(f"{route}/invitations", headers=key(buyer), json=invitation).status_code == 200
    db = connect_as()
    db.execute("UPDATE catalog_products SET on_hand = 20 WHERE id = %s", (terms["product_id"],))
    quotes = []
    for account, offer in (
        (supplier, terms),
        (comparable, terms | {
            "product_id": create_product(browser, comparable, category).json()["id"], "unit_price": "2.90",
        }),
        (incompatible, terms | {
            "product_id": create_product(browser, incompatible, category, specs={"grade": "Grade AB"}).json()["id"],
            "unit_price": "2.00",
        }),
    ):
        quoted = browser.post(f"{route}/quotes", headers=key(account), json=offer)
        assert quoted.status_code == 201, quoted.text
        quotes.append(quoted.json())

    assert _recommend(browser, supplier, route, quotes[0]["id"]).status_code == 404
    draft_key = key(buyer)
    response = _recommend(browser, buyer, route, quotes[0]["id"], headers=draft_key)
    assert response.status_code == 201, response.text
    recommended = response.json()
    assert recommended["recommended_unit_price"] == "2.9000"
    assert recommended["rationale"]["budget_unit_price"] == "3.1000"
    assert recommended["rationale"]["lowest_comparable_unit_price"] == "2.9000"
    assert recommended["sent_at"] is None
    assert _recommend(browser, buyer, route, quotes[0]["id"], headers=draft_key).json() == recommended
    draft_view, = browser.get(route, headers=auth_header(buyer)).json()["counter_recommendations"]
    assert draft_view == recommended
    assert browser.get(SUPPLIER_RFQS, headers=auth_header(supplier)).json()[0]["counter_offers"] == []
    assert db.execute("SELECT count(*) FROM outbox_events WHERE aggregate_id = %s", (recommended["id"],)).fetchone() == (0,)

    send_route = f"/api/counter-recommendations/{recommended['id']}/send"
    assert browser.post(send_route, headers=key(supplier)).status_code == 404
    send_key = key(buyer)
    sent_response = browser.post(send_route, headers=send_key)
    assert sent_response.status_code == 200, sent_response.text
    sent = sent_response.json()
    assert sent["sent_at"]
    assert sent["sent_by"] == buyer.json()["user_id"]
    assert browser.post(send_route, headers=send_key).json() == sent
    assert browser.post(send_route, headers=key(buyer)).json()["error"]["code"] == "COUNTER_RECOMMENDATION_ALREADY_SENT"
    counter, = browser.get(SUPPLIER_RFQS, headers=auth_header(supplier)).json()[0]["counter_offers"]
    assert counter == {
        "id": sent["id"], "rfq_id": rfq["id"], "quote_id": quotes[0]["id"],
        "recommended_unit_price": "2.9000", "sent_at": sent["sent_at"],
    }
    assert browser.get(SUPPLIER_RFQS, headers=auth_header(comparable)).json()[0]["counter_offers"] == []

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=supplier.json()["user_id"], tenant_id=supplier.json()["tenant_id"])
        assert tenant.execute("SELECT rationale FROM counter_recommendations WHERE id = %s", (sent["id"],)).fetchone() is None

    assert db.execute("SELECT status FROM rfqs WHERE id = %s", (rfq["id"],)).fetchone() == ("open",)
    assert db.execute("SELECT status FROM quotes WHERE id = %s", (quotes[0]["id"],)).fetchone() == ("active",)
    assert db.execute("SELECT count(*) FROM purchase_orders WHERE rfq_id = %s", (rfq["id"],)).fetchone() == (0,)
    assert db.execute("SELECT on_hand, reserved_qty FROM catalog_products WHERE id = %s",
                      (terms["product_id"],)).fetchone() == (20, 0)
    assert db.execute("SELECT count(*) FROM stock_holds WHERE product_id = %s", (terms["product_id"],)).fetchone() == (0,)
    revised = browser.patch(
        f"/api/quotes/{quotes[0]['id']}", headers=key(supplier), json={"unit_price": counter["recommended_unit_price"]},
    )
    assert revised.status_code == 200 and revised.json()["version"] == 2


@pytest.mark.parametrize(("change", "error"), [
    ("supersede", "QUOTE_SUPERSEDED"),
    ("expire", "QUOTE_EXPIRED"),
    ("close", "RFQ_CLOSED"),
])
def test_stale_counter_drafts_cannot_be_sent(browser, connect_as, counter_request, change, error):
    buyer, supplier, route, quote = counter_request
    response = _recommend(browser, buyer, route, quote["id"])
    assert response.status_code == 201, response.text
    counter = response.json()
    db = connect_as()
    if change == "supersede":
        assert browser.patch(
            f"/api/quotes/{quote['id']}", headers=key(supplier), json={"unit_price": "3.25"},
        ).status_code == 200
    elif change == "expire":
        db.execute("UPDATE quotes SET valid_until = clock_timestamp() WHERE id = %s", (quote["id"],))
    else:
        assert browser.post(f"{route}/cancel", headers=key(buyer)).status_code == 200
    denied = browser.post(f"/api/counter-recommendations/{counter['id']}/send", headers=key(buyer))
    assert denied.status_code == 409 and denied.json()["error"]["code"] == error
    assert db.execute("SELECT sent_at FROM counter_recommendations WHERE id = %s", (counter["id"],)).fetchone() == (None,)
    assert db.execute("SELECT count(*) FROM outbox_events WHERE aggregate_id = %s", (counter["id"],)).fetchone() == (0,)


def test_concurrent_sends_produce_one_event_and_one_audit(browser, browser_app, connect_as, counter_request):
    buyer, _, route, quote = counter_request
    response = _recommend(browser, buyer, route, quote["id"])
    assert response.status_code == 201, response.text
    recommendation_id = response.json()["id"]

    def send(_):
        with TestClient(browser_app, base_url="https://testserver") as client:
            return client.post(f"/api/counter-recommendations/{recommendation_id}/send", headers=key(buyer)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, range(2))) == [200, 409]

    db = connect_as()
    assert db.execute("""
        SELECT count(*) FROM outbox_events WHERE event_type = 'counter_recommendation.sent' AND aggregate_id = %s
    """, (recommendation_id,)).fetchone() == (1,)
    assert db.execute("""
        SELECT count(*) FROM audit_log WHERE action = 'counter_recommendation.sent' AND entity_id = %s
    """, (recommendation_id,)).fetchone() == (1,)


def test_counter_price_uses_decimal_rounding_and_minimum_price():
    priced = recommend_counter_price(Decimal("3.4999"), None, [Decimal("8.00")])
    assert priced[0] == Decimal("3.3249")
    assert priced == recommend_counter_price(Decimal("3.4999"), None, [Decimal("8.00")])
    assert recommend_counter_price(Decimal("4.00"), Decimal("3.00"), [Decimal("3.25")])[0] == Decimal("3.0000")
    assert recommend_counter_price(Decimal("0.0001"), None, []) is None
