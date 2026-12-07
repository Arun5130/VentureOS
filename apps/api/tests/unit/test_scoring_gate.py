from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ventureos.procurement.scoring import DEFAULT_WEIGHTS, rank_quotes, rejection_reasons


def test_ineligible_quote_reports_each_reason_and_stock_check_is_optional_for_pool_ranking():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    rfq = {
        "kind": "individual", "status": "cancelled", "response_deadline": now,
        "needed_by": now + timedelta(days=3), "quantity": Decimal(10), "budget_unit_price": Decimal(9),
        "category_code": "coffee", "base_unit": "kg", "specs": {"grade": "roasted"},
        "scoring_weights": DEFAULT_WEIGHTS,
    }
    quote = {
        "id": 1, "supplier_tenant_id": 2, "product_id": 3, "status": "superseded", "valid_until": now,
        "delivery_by": now, "quantity": Decimal(12), "unit_price": Decimal(10), "lead_time_days": 2,
    }
    assert rejection_reasons(rfq, quote, None, {"grade"}, now) == [
        "RFQ_CLOSED", "QUOTE_INACTIVE", "QUANTITY_MISMATCH", "DELIVERY_OUTSIDE_WINDOW", "OVER_BUDGET", "PRODUCT_UNAVAILABLE",
    ]

    active = quote | {"status": "active", "valid_until": now + timedelta(days=2),
                      "delivery_by": now + timedelta(days=1), "quantity": Decimal(8)}
    pool = rfq | {"kind": "pool", "status": "open", "budget_unit_price": None}
    product = {"category_code": "coffee", "base_unit": "kg", "specs": {"grade": "roasted"},
               "moq": Decimal(5), "available": Decimal(7), "verification_status": "verified"}
    excluded = rank_quotes(pool, [active], {3: product}, {}, {"grade"}, now)
    assert excluded == {"ranked": [], "excluded": [{"quote_id": 1, "reasons": ["INSUFFICIENT_STOCK"]}]}
    ranked = rank_quotes(pool, [active], {3: product}, {}, {"grade"}, now, check_stock=False)
    assert ranked["excluded"] == [] and len(ranked["ranked"]) == 1
    assert ranked["ranked"][0]["score"] == sum(ranked["ranked"][0]["contributions"].values())
