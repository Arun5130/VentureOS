"""The CPU forecast candidate used by both the rolling-origin gate and the worker."""
from datetime import timedelta
from decimal import Decimal
from math import cos, pi, sin
from statistics import fmean

import numpy as np
from xgboost import DMatrix, train
from xgboost.core import XGBoostError as XGBoostError

from ventureos.intelligence.forecasting import HORIZON, PRECISION, Week


MIN_LAG = 8


def _features(day, values: list[float]) -> list[float]:
    phase = 2 * pi * (day.isocalendar().week - 1) / 52
    return [values[-1], values[-2], values[-4], values[-min(8, len(values))], fmean(values[-4:]), fmean(values[-8:]), sin(phase), cos(phase)]


def xgboost_forecast(history: list[Week]) -> list[Decimal]:
    dates = [week.start for week in history]
    values = [float(week.quantity) for week in history]
    warmup = min(MIN_LAG, len(values) // 2)
    training = np.array([_features(dates[i], values[:i]) for i in range(warmup, len(values))])
    model = train(
        {"objective": "reg:squarederror", "max_depth": 2, "eta": 0.05, "min_child_weight": 2,
         "seed": 42, "nthread": 1, "tree_method": "hist"},
        DMatrix(training, label=np.array(values[warmup:]), nthread=1), num_boost_round=100,
    )
    result = []
    for step in range(1, HORIZON + 1):
        day = dates[-1] + timedelta(weeks=step)
        estimate = max(0.0, float(model.inplace_predict(np.array([_features(day, values)]))[0]))
        result.append(Decimal(str(estimate)).quantize(PRECISION))
        values.append(estimate)
    return result
