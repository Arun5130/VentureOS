"""Run the P4 release gate on the same synthetic history as make demo."""
from argparse import ArgumentParser
from collections import defaultdict
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
from random import Random
from statistics import fmean

from xgboost import __version__ as xgboost_version

from demo import CAFE_CATEGORIES, HISTORY_END, HISTORY_START, SEED, daily_consumption
from ventureos.intelligence.forecasting import (
    Errors, Week, moving_average, rolling_errors, seasonal_naive, week_start, wins,
)

from ventureos.intelligence.xgboost_model import xgboost_forecast


def macro_average(results: list[Errors]) -> Errors:
    wape = [result.wape for result in results if result.wape is not None]
    mase = [result.mase for result in results if result.mase is not None]
    return Errors(fmean(wape) if wape else None, fmean(mase) if mase else None)


def evaluate() -> dict:
    random = Random(SEED)
    first = week_start(HISTORY_START + timedelta(days=6))
    end = week_start(HISTORY_END)
    algorithms = {"moving_average": moving_average, "seasonal_naive": seasonal_naive, "xgboost": xgboost_forecast}
    metrics = {name: [] for name in algorithms}
    for category in CAFE_CATEGORIES:
        demand = defaultdict(Decimal)
        for day, amount in daily_consumption(category, random):
            start = week_start(day)
            if first <= start < end:
                demand[start] += amount
        history = [Week(day, quantity) for day, quantity in sorted(demand.items())]
        for name, forecast in algorithms.items():
            metrics[name].append(rolling_errors(history, forecast))
    means = {name: macro_average(scores) for name, scores in metrics.items()}
    xgboost_wins = wins(means["xgboost"], [means["moving_average"], means["seasonal_naive"]])
    fallback = "seasonal_naive" if wins(means["seasonal_naive"], [means["moving_average"]]) else "moving_average"
    return {
        "seed": SEED, "items": len(CAFE_CATEGORIES), "first_week": first.isoformat(),
        "cutoff_exclusive": end.isoformat(), "xgboost_version": xgboost_version,
        "deployed_model": "xgboost" if xgboost_wins else fallback,
        "metrics": {name: asdict(scores) for name, scores in means.items()},
        "by_item": {name: [asdict(score) for score in scores] for name, scores in metrics.items()},
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    serialized = json.dumps(evaluate(), indent=2) + "\n"
    if args.output:
        args.output.write_text(serialized, encoding="utf-8")
    else:
        print(serialized, end="")


if __name__ == "__main__":
    main()
