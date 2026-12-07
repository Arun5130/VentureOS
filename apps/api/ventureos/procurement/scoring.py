"""Deterministic quote eligibility and scoring."""
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP


DEFAULT_WEIGHTS = {
    "price": Decimal("0.40"),
    "lead_time": Decimal("0.25"),
    "reliability": Decimal("0.20"),
    "moq_fit": Decimal("0.15"),
}
_UNVERIFIED_RELIABILITY_FACTOR = Decimal("0.90")
_CONTRIBUTION_PRECISION = Decimal("0.000001")


def validate_weights(weights: dict[str, Decimal]) -> None:
    if (
        weights.keys() != DEFAULT_WEIGHTS.keys()
        or any(not weight.is_finite() or not 0 <= weight <= 1 for weight in weights.values())
        or sum(weights.values()) != 1
    ):
        raise ValueError("Use four non-negative scoring weights that sum to one")


def rejection_reasons(
    rfq: dict, quote: dict, product: dict | None, critical_keys: set[str], now: datetime,
) -> list[str]:
    reasons = []
    is_pool = rfq.get("kind") == "pool"
    if rfq["status"] != "open" or (not is_pool and rfq["response_deadline"] <= now):
        reasons.append("RFQ_CLOSED")
    if quote["status"] != "active" or quote["valid_until"] <= now:
        reasons.append("QUOTE_INACTIVE")
    if (is_pool and quote["quantity"] > rfq["quantity"]) or (not is_pool and quote["quantity"] != rfq["quantity"]):
        reasons.append("QUANTITY_MISMATCH")
    if not now < quote["delivery_by"] <= rfq["needed_by"]:
        reasons.append("DELIVERY_OUTSIDE_WINDOW")
    if rfq["budget_unit_price"] is not None and quote["unit_price"] > rfq["budget_unit_price"]:
        reasons.append("OVER_BUDGET")
    if product is None:
        reasons.append("PRODUCT_UNAVAILABLE")
    elif (
        product["category_code"] != rfq["category_code"] or product["base_unit"] != rfq["base_unit"]
        or any(product["specs"].get(key) != rfq["specs"].get(key) for key in critical_keys)
        or quote["quantity"] < product["moq"]
    ):
        reasons.append("PRODUCT_MISMATCH")
    return reasons


def rank_quotes(
    rfq: dict, quotes: list[dict], products: dict, metrics: dict, critical_keys: set[str], now: datetime, *,
    check_stock: bool = True,
) -> dict:
    eligible = []
    excluded = []
    for quote in quotes:
        product = products.get(quote["product_id"])
        reasons = rejection_reasons(rfq, quote, product, critical_keys, now)
        if check_stock and product is not None and product["available"] < quote["quantity"]:
            reasons.append("INSUFFICIENT_STOCK")
        if reasons:
            excluded.append({"quote_id": quote["id"], "reasons": reasons})
        else:
            eligible.append(quote)

    ranked = []
    if eligible:
        price_low = min(quote["unit_price"] for quote in eligible)
        price_high = max(quote["unit_price"] for quote in eligible)
        lead_low = min(quote["lead_time_days"] for quote in eligible)
        lead_high = max(quote["lead_time_days"] for quote in eligible)
        weights = {factor: Decimal(weight) for factor, weight in rfq["scoring_weights"].items()}
        for quote in eligible:
            product = products[quote["product_id"]]
            on_time, total = metrics.get(quote["supplier_tenant_id"], (0, 0))
            reliability = (Decimal(on_time) + Decimal("3.5")) / (total + 5)
            if product["verification_status"] != "verified":
                reliability *= _UNVERIFIED_RELIABILITY_FACTOR
            factors = {
                "price": Decimal(1) if price_high == price_low else
                         (price_high - quote["unit_price"]) / (price_high - price_low),
                "lead_time": Decimal(1) if lead_high == lead_low else
                             Decimal(lead_high - quote["lead_time_days"]) / (lead_high - lead_low),
                "reliability": reliability,
                "moq_fit": product["moq"] / quote["quantity"],
            }
            contributions = {
                factor: (value * weights[factor]).quantize(_CONTRIBUTION_PRECISION, rounding=ROUND_HALF_UP)
                for factor, value in factors.items()
            }
            ranked.append({"quote_id": quote["id"], "score": sum(contributions.values()), "contributions": contributions})

    ranked.sort(key=lambda result: (-result["score"], result["quote_id"]))
    excluded.sort(key=lambda result: result["quote_id"])
    return {"ranked": ranked, "excluded": excluded}


def counter_quote_eligible(rfq: dict, quote: dict, product: dict | None, critical_keys: set[str], now: datetime) -> bool:
    # A counter can bring an over-budget quote within budget.
    return (
        product is not None and product["available"] >= quote["quantity"]
        and not rejection_reasons(rfq | {"budget_unit_price": None}, quote, product, critical_keys, now)
    )


def recommend_counter_price(
    quoted_price: Decimal, budget: Decimal | None, comparable_prices: list[Decimal],
) -> tuple[Decimal, dict[str, str | None]] | None:
    discount_target = quoted_price * Decimal("0.95")
    lowest_comparable = min(comparable_prices, default=None)
    target = min(price for price in (discount_target, budget, lowest_comparable) if price is not None)
    price = target.quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    if price <= 0:
        return None
    rationale = {
        "quoted_unit_price": str(quoted_price),
        "five_percent_discount_target": str(discount_target),
        "budget_unit_price": str(budget) if budget is not None else None,
        "lowest_comparable_unit_price": str(lowest_comparable) if lowest_comparable is not None else None,
    }
    return price, rationale
