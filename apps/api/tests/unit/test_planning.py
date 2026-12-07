from datetime import date, timedelta
from decimal import Decimal

from ventureos.intelligence.forecasting import Errors, Week, moving_average, seasonal_naive, weekly_history, wins
from ventureos.intelligence.reorder import recommend
from ventureos.procurement.service import pool_order_amounts_fit


def test_future_actuals_do_not_enter_forecast_and_missing_weeks_are_zero():
    monday = date(2026, 1, 5)
    cutoff = monday + timedelta(weeks=3)
    original = {monday: Decimal("8"), monday + timedelta(weeks=2): Decimal("4")}
    shuffled = original | {cutoff: Decimal("999"), cutoff + timedelta(weeks=3): Decimal("2000")}
    history = weekly_history(original, cutoff)
    assert weekly_history(shuffled, cutoff) == history
    assert moving_average(history) == [Decimal("4.000")] * 4
    assert seasonal_naive(history) == [Decimal("4")] * 4
    assert weekly_history(shuffled, monday) == []


def test_gate_requires_both_metrics_against_both_baselines():
    baselines = [Errors(.1, .8), Errors(.2, .5)]
    assert wins(Errors(.09, .4), baselines)
    assert not wins(Errors(.1, .4), baselines)
    assert not wins(Errors(.09, .6), baselines)
    assert not wins(Errors(None, .4), baselines)


def product(**changes):
    return {
        "id": 1, "supplier_tenant_id": 2, "name": "Coffee", "supplier_name": "Vendor",
        "moq": Decimal("5"), "allocation_step": Decimal("0.5"), "available": Decimal("100"),
        "gst_rate": Decimal("5"), "lead_time_days": 7, "receipt_count": 0, "lead_time_sum_days": None,
        "tiers": [
            {"min_qty": Decimal("5"), "max_qty": Decimal("10"), "unit_price": Decimal("12")},
            {"min_qty": Decimal("10"), "max_qty": None, "unit_price": Decimal("8")},
        ],
    } | changes


def test_recommendation_uses_lead_time_stock_moq_tier_steps_and_budget():
    forecast = [Decimal("7")] * 4
    history = [Week(date(2026, 1, 5) + timedelta(weeks=index), Decimal("7")) for index in range(4)]
    common = {"on_hand": Decimal(1), "on_order": Decimal(1), "budget_unit_price": Decimal(9)}
    quote = product(receipt_count=2, lead_time_sum_days=Decimal("5"))
    result = recommend(history, forecast, products=[quote], **common)
    assert result["lead_time_days"] == 3
    assert result["reorder_point"] == 3
    assert result["safety_stock"] == 0
    assert result["recommended_qty"] == 10
    assert result["evidence"]["estimated_total"] == "84.00"
    assert result["evidence"]["lead_time_source"] == "receipts"
    assert recommend(history, forecast, products=[quote], **(common | {"on_order": Decimal(2)})) is None
    assert recommend(history, forecast, products=[quote], **(common | {"budget_unit_price": Decimal(7)})) is None
    assert recommend(history, forecast, products=[quote | {"available": Decimal(9)}], **common) is None
    assert recommend(history, [Decimal(0)] * 4, products=[quote], **common) is None
    high_moq = product(moq=Decimal("13.1"))
    assert recommend(history, forecast, products=[high_moq], **common)["recommended_qty"] == Decimal("13.5")
    variable = history[:-1] + [Week(history[-1].start, Decimal(9))]
    assert recommend(variable, forecast, products=[quote], **common)["safety_stock"] > 0
    expired_tier = product(tiers=[{"min_qty": Decimal(5), "max_qty": Decimal(6), "unit_price": Decimal(8)}])
    assert recommend(history, forecast, products=[expired_tier], **common) is None


def test_week_boundary_and_long_lead_time():
    varying = [Decimal(7), Decimal(14), Decimal(21), Decimal(28)]
    short = product(lead_time_days=3)
    result = recommend([], varying, on_hand=Decimal(0), on_order=Decimal(0),
                       budget_unit_price=None, products=[short], elapsed_days=6)
    assert result["reorder_point"] == 5
    result = recommend([], varying, on_hand=Decimal(0), on_order=Decimal(0),
                       budget_unit_price=None, products=[product(lead_time_days=31, available=Decimal(200))])
    assert result["reorder_point"] == 82


def test_reorder_and_pool_amount_limit_uses_the_rounded_gst_inclusive_total():
    price = Decimal("9999999999.9999")
    tier = {"min_qty": Decimal(5), "max_qty": None, "unit_price": price}
    candidate = product(gst_rate=Decimal(0), tiers=[tier])
    demand = [Decimal(50)] * 4
    options = {"on_hand": Decimal(0), "on_order": Decimal(0), "budget_unit_price": None}

    result = recommend([], demand, products=[candidate], **options)
    assert result["recommended_qty"] == 100
    assert result["evidence"]["estimated_total"] == "999999999999.99"
    with_tax = candidate | {"gst_rate": Decimal(5)}
    assert recommend([], demand, products=[with_tax], **options) is None
    assert pool_order_amounts_fit({"unit_price": price, "gst_rate": Decimal(0)}, [Decimal(100)])
    assert not pool_order_amounts_fit({"unit_price": price, "gst_rate": Decimal(5)}, [Decimal(100)])
