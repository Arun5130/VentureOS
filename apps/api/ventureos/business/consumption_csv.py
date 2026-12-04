"""Parse consumption CSVs into validated, numbered rows."""
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from io import StringIO
import re
from uuid import UUID
from zoneinfo import ZoneInfo

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 10_000
_COLUMNS = {"item_id", "occurred_at", "quantity", "unit"}
_NUMBER = re.compile(r"(?:[0-9]{1,14}(?:\.[0-9]{1,6})?|\.[0-9]{1,6})")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_UNITS = {"kg", "L", "unit", "g", "ml", "bag"}


class InvalidCsv(Exception):
    """The file is not a structurally valid consumption CSV."""


class CsvTooLarge(Exception):
    """The CSV exceeds the import limit."""


@dataclass(frozen=True)
class ConsumptionRow:
    line: int
    item_id: UUID
    occurred_at: datetime
    quantity: Decimal
    unit: str


@dataclass(frozen=True)
class RejectedRow:
    line: int
    error: str


def _row(line: int, values: dict[str, str], timezone: ZoneInfo, now: datetime) -> ConsumptionRow | RejectedRow:
    try:
        item_id = UUID(values["item_id"])
    except ValueError:
        return RejectedRow(line, "INVALID_ITEM_ID")

    raw_date = values["occurred_at"]
    try:
        if _DATE.fullmatch(raw_date):
            consumed = datetime.combine(date.fromisoformat(raw_date), time.min, timezone)
        else:
            consumed = datetime.fromisoformat(raw_date)
        if consumed.utcoffset() is None or consumed > now:
            return RejectedRow(line, "INVALID_OCCURRENCE_DATE")
        occurred_at = consumed.astimezone(UTC)
    except (ValueError, OverflowError):
        return RejectedRow(line, "INVALID_OCCURRENCE_DATE")

    raw_quantity = values["quantity"]
    if not _NUMBER.fullmatch(raw_quantity) or (quantity := Decimal(raw_quantity)) <= 0:
        return RejectedRow(line, "INVALID_QUANTITY")
    unit = values["unit"]
    if unit not in _UNITS:
        return RejectedRow(line, "INVALID_QUANTITY")
    return ConsumptionRow(line, item_id, occurred_at, quantity, unit)


def parse(raw: bytes, timezone: ZoneInfo, now: datetime) -> list[ConsumptionRow | RejectedRow]:
    if len(raw) > MAX_BYTES:
        raise CsvTooLarge
    try:
        reader = csv.reader(StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        headers = [value.strip() for value in next(reader, [])]
        if len(headers) != len(_COLUMNS) or set(headers) != _COLUMNS:
            raise InvalidCsv

        rows = []
        while True:
            line = reader.line_num + 1
            fields = next(reader, None)
            if fields is None:
                break
            if not fields or (len(fields) == 1 and not fields[0].strip()):
                continue
            if len(rows) == MAX_ROWS:
                raise CsvTooLarge
            if len(fields) != len(headers):
                rows.append(RejectedRow(line, "INVALID_COLUMN_COUNT"))
                continue
            values = {name: value.strip() for name, value in zip(headers, fields, strict=True)}
            rows.append(_row(line, values, timezone, now))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise InvalidCsv from exc
    if not rows:
        raise InvalidCsv
    return rows
