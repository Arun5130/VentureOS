"""Scrubbed English examples for the deterministic intake grammar."""
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from ventureos.copilot import intake


@pytest.mark.parametrize("text,item,quantity,unit,date,price,price_unit", [
    ("I need 2 kg of Coffee by tomorrow", "Coffee", "2", "kg", "tomorrow", None, None),
    ("Need 750g coffee by today.", "coffee", "750", "g", "today", None, None),
    ("Please buy 1250 ml of Milk by 2030-02-28, at most INR 80/L",
     "Milk", "1250", "ml", "2030-02-28", "80", "L"),
    ("We want 12 units of Café cups by 2030-01-01!", "Café cups", "12", "unit", "2030-01-01", None, None),
    ("Draft an RFQ for 4.5 litres of Oil by 2030-01-02T13:25Z budget of ₹55 per litre",
     "Oil", "4.5", "L", "2030-01-02t13:25z", "55", "L"),
    ("SOURCE  1 kilogram\n of Blend 7 by 2030-12-25T10:30:00-08:00",
     "Blend 7", "1", "kg", "2030-12-25t10:30:00-08:00", None, None),
])
def test_extraction_examples(text, item, quantity, unit, date, price, price_unit):
    assert intake.parse(text) == intake.ParsedRequest(item, Decimal(quantity), unit, date,
                                                      Decimal(price) if price else None, price_unit)


def test_deadlines_use_the_tenant_calendar_and_preserve_explicit_offsets():
    zone = ZoneInfo("Asia/Kolkata")
    now = datetime(2030, 1, 1, 20, tzinfo=UTC)
    assert intake.needed_by("tomorrow", zone, now).isoformat() == "2030-01-03T23:59:59.999999+05:30"
    assert intake.needed_by("2030-01-02t16:30:00-08:00", zone, now) == datetime(2030, 1, 3, 0, 30, tzinfo=UTC)
