"""Exact conversion to the inventory ledger's canonical units."""
from decimal import Decimal, localcontext

QUANTITY_STEP = Decimal("0.001")
MAX_QUANTITY = Decimal("99999999999.999")


class InvalidQuantity(Exception):
    """A quantity or unit is invalid for this item."""


def ledger_quantity(value: Decimal) -> Decimal:
    if not value.is_finite() or abs(value) > MAX_QUANTITY:
        raise InvalidQuantity
    canonical = value.quantize(QUANTITY_STEP)
    if canonical != value:
        raise InvalidQuantity
    return canonical


def to_base_quantity(quantity: Decimal, unit: str, *, base_unit: str, pack_size: Decimal | None) -> Decimal:
    if not quantity.is_finite():
        raise InvalidQuantity
    with localcontext() as context:
        context.prec = max(28, len(quantity.as_tuple().digits) + 14)
        if unit == base_unit:
            base_quantity = quantity
        elif (unit, base_unit) in {("g", "kg"), ("ml", "L")}:
            base_quantity = quantity.scaleb(-3)
        elif unit == "bag" and pack_size is not None and pack_size > 0:
            base_quantity = quantity * pack_size
        else:
            raise InvalidQuantity
        return ledger_quantity(base_quantity)
