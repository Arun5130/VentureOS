from test_auth_http import auth_header, register
from test_inventory import category
from test_procurement import request_data
from test_receipts import accepted_order


def test_web_lists_scope_orders_and_requests_to_the_authenticated_tenant(browser, accepted_order):
    buyer, supplier, order = accepted_order
    _, outsider = register(browser)
    buyer_headers, supplier_headers = auth_header(buyer), auth_header(supplier)

    workspace = browser.get("/api/auth/workspace", headers=buyer_headers).json()
    assert workspace == {"name": "HTTP Cafe", "can_buy": True, "can_supply": True}
    catalog = browser.get("/api/categories", headers=buyer_headers).json()
    assert any(category["specs"] for category in catalog)
    assert [rfq["id"] for rfq in browser.get("/api/rfqs", headers=buyer_headers).json()] == [order["rfq_id"]]
    assert browser.get("/api/rfqs", headers=supplier_headers).json() == []

    buyer_order, = browser.get("/api/pos", headers=buyer_headers).json()
    supplier_order, = browser.get("/api/pos", headers=supplier_headers).json()
    assert buyer_order["id"] == supplier_order["id"] == order["id"]
    assert buyer_order["buyer_item_id"] == order["buyer_item_id"]
    assert supplier_order["buyer_item_id"] is None
    assert browser.get("/api/pos", headers=auth_header(outsider)).json() == []
    assert browser.get("/api/pos").status_code == 401
