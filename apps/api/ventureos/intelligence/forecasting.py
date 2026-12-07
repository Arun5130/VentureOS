"""Weekly demand baselines and the forecast release gate."""
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from statistics import fmean


HORIZON = 4
AVERAGE_WINDOW = 4
MIN_HISTORY = 8
SEASON = 52
PRECISION = Decimal("0.001")


@dataclass(frozen=True)
class Week:
    start: date
    quantity: Decimal


@dataclass(frozen=True)
class Errors:
    wape: float | None
    mase: float | None


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def weekly_history(demand: dict[date, Decimal], cutoff: date, *, max_weeks: int = 104) -> list[Week]:
    """Fill missing completed weeks with zero, using only weeks before the supplied cutoff."""
    eligible = [day for day in demand if day < cutoff]
    if not eligible:
        return []
    start = max(min(eligible), cutoff - timedelta(weeks=max_weeks))
    days = (start + timedelta(weeks=index) for index in range((cutoff - start).days // 7))
    return [Week(day, demand.get(day, Decimal(0))) for day in days]


def moving_average(history: Sequence[Week]) -> list[Decimal]:
    recent = history[-AVERAGE_WINDOW:]
    average = sum((week.quantity for week in recent), Decimal(0)) / max(1, len(recent))
    return [average.quantize(PRECISION, rounding=ROUND_HALF_UP)] * HORIZON


def seasonal_naive(history: Sequence[Week]) -> list[Decimal]:
    if len(history) < SEASON:
        return [history[-1].quantity if history else Decimal(0)] * HORIZON
    return [week.quantity for week in history[-SEASON:-SEASON + HORIZON]]


def rolling_errors(
    series: Sequence[Week], predict: Callable[[Sequence[Week]], Sequence[Decimal]], *, first: int = SEASON,
) -> Errors:
    total_absolute = Decimal(0)
    demand = Decimal(0)
    scaled = []
    for origin in range(first, len(series) - HORIZON + 1, HORIZON):
        train = series[:origin]
        actual = [week.quantity for week in series[origin:origin + HORIZON]]
        predicted = predict(train)
        if len(predicted) != HORIZON:
            raise ValueError("Each forecast must emit four weeks")
        absolute = sum(abs(value - estimate) for value, estimate in zip(actual, predicted, strict=True))
        total_absolute += absolute
        demand += sum(actual)
        scale = sum(abs(right.quantity - left.quantity) for left, right in zip(train, train[1:])) / (len(train) - 1)
        if scale:
            scaled.append(float(absolute / (HORIZON * scale)))
    return Errors(float(total_absolute / demand) if demand else None, fmean(scaled) if scaled else None)


def wins(candidate: Errors, baselines: Sequence[Errors]) -> bool:
    return all(
        estimate is not None and baseline is not None and estimate < baseline
        for reference in baselines
        for estimate, baseline in ((candidate.wape, reference.wape), (candidate.mase, reference.mase))
    )
