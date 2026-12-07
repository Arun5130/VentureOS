"""Turn demand and stock position into a reproducible, non-binding reorder suggestion."""
from decimal import Decimal, ROUND_CEILING
from statistics import stdev
from typing import TypedDict

from ventureos.business.service import MAX_ORDER_TOTAL, order_amounts
from ventureos.intelligence.forecasting import MIN_HISTORY, PRECISION, Week


_MAX_QUANTITY = Decimal("99999999999.999")
_SERVICE_FACTOR = Decimal("1.65")
_REVIEW_DAYS = 7


class Suggestion(TypedDict):
    recommended_qty: Decimal
    reorder_point: Decimal
    safety_stock: Decimal
    lead_time_days: int
    moq: Decimal
    evidence: dict


def _demand_through(forecast: list[Decimal], day: int) -> Decimal:
    covered = sum(
        (demand * min(7, max(0, day - 7 * index)) / 7 for index, demand in enumerate(forecast)),
        Decimal(0),
    )
    return covered + forecast[-1] * max(0, day - 7 * len(forecast)) / 7


def _ceil_step(quantity: Decimal, step: Decimal) -> Decimal:
    return (quantity / step).to_integral_value(rounding=ROUND_CEILING) * step


def recommend(
    history: list[Week], forecast: list[Decimal], *, on_hand: Decimal, on_order: Decimal,
    budget_unit_price: Decimal | None, products: list[dict], elapsed_days: int = 0,
) -> Suggestion | None:
    if not any(forecast):
        return None
    recent = [week.quantity for week in history[-MIN_HISTORY:]]
    variability = stdev(recent) if len(recent) > 1 else Decimal(0)
    position = on_hand + on_order
    elapsed_demand = _demand_through(forecast, elapsed_days)
    candidates = []
    for product in products:
        count = product["receipt_count"]
        estimated = product["lead_time_sum_days"] / count if count else product["lead_time_days"]
        lead = max(1, int(Decimal(estimated).to_integral_value(rounding=ROUND_CEILING)))
        demand = _demand_through(forecast, elapsed_days + lead) - elapsed_demand
        safety = (_SERVICE_FACTOR * variability * (Decimal(lead) / 7).sqrt()).quantize(PRECISION, rounding=ROUND_CEILING)
        point = (demand + safety).quantize(PRECISION, rounding=ROUND_CEILING)
        if position >= point or point > _MAX_QUANTITY:
            continue
        target = _demand_through(forecast, elapsed_days + lead + _REVIEW_DAYS) - elapsed_demand + safety
        required = max(product["moq"], target - position)
        for tier in product["tiers"]:
            price = tier["unit_price"]
            quantity = _ceil_step(max(required, tier["min_qty"]), product["allocation_step"])
            if (budget_unit_price is not None and price > budget_unit_price
                    or tier["max_qty"] is not None and quantity >= tier["max_qty"]
                    or quantity > min(product["available"], _MAX_QUANTITY)):
                continue
            net, tax, total = order_amounts(quantity, price, product["gst_rate"])
            if total > MAX_ORDER_TOTAL:
                continue
            evidence = {
                "formula_version": "periodic-review-v1",
                "on_hand": str(on_hand), "on_order": str(on_order), "inventory_position": str(position),
                "forecast_quantities": [str(value) for value in forecast], "weekly_variability": str(variability),
                "lead_time_demand": str(demand), "service_factor": str(_SERVICE_FACTOR),
                "review_period_days": _REVIEW_DAYS, "elapsed_days_in_week": elapsed_days, "target_stock": str(target),
                "unrounded_order_quantity": str(target - position),
                "supplier_tenant_id": str(product["supplier_tenant_id"]), "supplier_name": product["supplier_name"],
                "product_id": str(product["id"]), "product_name": product["name"],
                "allocation_step": str(product["allocation_step"]), "lead_time_source": "receipts" if count else "catalog",
                "receipt_count": count, "observed_lead_time_days": str(estimated) if count else None,
                "budget_unit_price": str(budget_unit_price) if budget_unit_price is not None else None,
                "unit_price": str(price), "tier_min_qty": str(tier["min_qty"]),
                "tier_max_qty": str(tier["max_qty"]) if tier["max_qty"] is not None else None,
                "gst_rate": str(product["gst_rate"]), "estimated_net": str(net), "estimated_gst": str(tax),
                "estimated_total": str(total), "currency": "INR",
            }
            candidates.append((total, lead, product["id"], quantity, Suggestion(
                recommended_qty=quantity, reorder_point=point, safety_stock=safety,
                lead_time_days=lead, moq=product["moq"], evidence=evidence,
            )))
    return min(candidates, key=lambda candidate: candidate[:4])[4] if candidates else None
