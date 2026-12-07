"""English RFQ request grammar for the provider-free intake stub."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, StringConstraints


class IntakeUnavailable(Exception):
    """The text intake backend is temporarily unavailable."""

    tokens_used = 0


class BuyerMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class Clarification(BaseModel):
    status: Literal["clarification_required"] = "clarification_required"
    question: str


_UNITS = {
    "kg": "kg", "kilogram": "kg", "kilograms": "kg", "g": "g", "gram": "g", "grams": "g",
    "l": "L", "liter": "L", "liters": "L", "litre": "L", "litres": "L",
    "ml": "ml", "milliliter": "ml", "milliliters": "ml", "millilitre": "ml", "millilitres": "ml",
    "unit": "unit", "units": "unit",
}
_NUMBER = r"[0-9]{1,15}(?:\.[0-9]{1,8})?"
_REQUEST = re.compile(
    r"(?:(?:please )?(?:(?:(?:i|we) )?(?:need|want)|order|request|source|buy|draft an? rfq for) )?"
    rf"(?P<quantity>{_NUMBER})\s*(?P<unit>[a-z]+) (?:of )?(?P<item>.+?) "
    r"(?:by|before the end of) (?P<deadline>tomorrow|today|\d{4}-\d{2}-\d{2}"
    r"(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2}))?)"
    rf"(?:,? (?:up to|at most|budget(?: of)?) (?:INR\s*|₹\s*)(?P<price>{_NUMBER})"
    r"(?:\s*/\s*| per )(?P<price_unit>[a-z]+))?[.!]?",
    re.IGNORECASE,
)
FORMAT_HELP = (
    "Please send the full request with a quantity, unit, inventory item name and deadline. "
    "For example, “I need 5 kg of House coffee by tomorrow, up to INR 400 per kg”."
)


@dataclass(frozen=True)
class ParsedRequest:
    item: str
    quantity: Decimal
    unit: str
    deadline: str
    price: Decimal | None
    price_unit: str | None


def parse(text: str) -> ParsedRequest | Clarification:
    match = _REQUEST.fullmatch(" ".join(text.split()))
    if match is None:
        return Clarification(question=FORMAT_HELP)
    unit = _UNITS.get(match["unit"].lower())
    price_unit = _UNITS.get((match["price_unit"] or "").lower())
    if unit is None or (match["price"] and price_unit is None):
        return Clarification(question="Please resend the request using kg, g, L, ml or units.")
    return ParsedRequest(match["item"], Decimal(match["quantity"]), unit, match["deadline"].lower(),
                         Decimal(match["price"]) if match["price"] else None, price_unit)


def needed_by(value: str, timezone: ZoneInfo, now: datetime) -> datetime:
    if value in ("today", "tomorrow"):
        day = now.astimezone(timezone).date() + timedelta(days=int(value == "tomorrow"))
    elif "t" in value.lower():
        return datetime.fromisoformat(value.upper())
    else:
        day = date.fromisoformat(value)
    return datetime.combine(day, time.max, timezone)
