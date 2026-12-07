"""Versioned decision from the reproducible synthetic release backtest."""

BACKTEST = {
    "evaluation": "demo-seed-42-v1",
    "items": 10,
    "folds_per_item": 6,
    "metrics": {
        "moving_average": {"wape": 0.0570056866, "mase": 0.7333864748},
        "seasonal_naive": {"wape": 0.0715401012, "mase": 0.9120826462},
        "xgboost": {"wape": 0.0560620948, "mase": 0.7262954007},
    },
    "selected": "xgboost",
}

XGBOOST_VERSION = "xgboost-3.4.1-weekly-v1"
MOVING_AVERAGE_VERSION = "moving-average-4-v1"
