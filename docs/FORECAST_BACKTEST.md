# P4 forecast backtest

The four-week XGBoost forecast passed the synthetic release gate. Its advantage over the moving-average baseline was small. These results describe the seeded café history.

| Model | WAPE | MASE |
|---|---:|---:|
| Four-week moving average | 5.7006% | 0.7334 |
| 52-week seasonal naive | 7.1540% | 0.9121 |
| XGBoost CPU 3.4.1 | 5.6062% | 0.7263 |

The evaluation used seed 42 and ten café items, covering completed weeks from January 1, 2024 through June 29, 2025. Each item had six rolling origins. The first training fold contained 52 weeks. Each forecast covered the following four weeks, and the origin advanced by four weeks. WAPE divides absolute forecast error by actual demand for each item, then averages across items so count units do not dominate kg or litres. MASE uses that fold's in-sample one-week naive error for scaling and excludes zero-denominator folds. The release gate requires both metrics to improve against both baselines.

The candidate uses past demand lags, rolling averages, and the forecast week's calendar position. It feeds its own estimates into later forecast steps. Future actuals never become forecast features. The worker also filters ledger records by the time they became available and excludes the tenant's current incomplete week. It uses a low-confidence moving average when fewer than eight complete weeks have recorded consumption, when no completed consumption week falls in the last eight weeks, or when the optional CPU runtime cannot load or fails during prediction. Synthetic validation does not establish the same accuracy for real buyer histories.

## Reproduce

```sh
python -m pip install -e 'apps/api[forecast]'
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python apps/api/scripts/backtest_forecasts.py --output /tmp/ventureos-forecast-backtest.json
```

The JSON includes per-item scores and the resulting release decision.
