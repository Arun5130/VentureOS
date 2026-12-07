# P4 local benchmark

The NFR-01 fixture uses 100 tenants, including 50 suppliers, with 5,000 catalog products and 200,000 seeded stock movements. Each of the 50 virtual buyers uses its own authenticated tenant. Locust assigns relative weights of 4, 2, and 3 to inventory reads, ledger writes, and catalog searches. Each buyer pauses 0.5 to 1.5 seconds between requests. Login and fixture setup are outside the measured interval.

## Reproduce

1. Provision a fresh disposable PostgreSQL 17 database and Redis, load `apps/api/tests/db/roles.sql`, and migrate to the current head. Use the ordinary auth and tenant roles for the API and `app_worker` for the background worker. Pin the application, worker, database, and Redis to the same four CPU cores, with the load generator on separate cores.
2. Install `apps/api[benchmark,forecast]`. Configure the usual API environment with synthetic credentials, set `VENTUREOS_COPILOT_PROVIDER=stub`, and keep embedding credentials unset. Set `VENTUREOS_BENCH_MIGRATOR_DSN` to the disposable database and `VENTUREOS_BENCH_ACTORS` to a new path in a private scratch directory. Run `python ops/benchmark/seed.py`. The actor file holds short-lived access tokens for the fixture.
3. Start two Uvicorn workers on the loopback endpoint and run `python -m ventureos.worker` with `VENTUREOS_WORKER_DSN` pointing at the same database. Start Locust inside the ten-minute lifetime of the fixture tokens.
4. Run the workload and check its CSV.

```sh
locust -f ops/benchmark/locustfile.py --headless --host http://127.0.0.1:8114 \
  --users 50 --spawn-rate 10 --run-time 90s --only-summary --csv /tmp/ventureos-benchmark
python ops/benchmark/check.py /tmp/ventureos-benchmark_stats.csv
```

This measures API, PostgreSQL, and Redis behavior with trigram search and the synthetic workload while the background worker processes forecasts and outbox jobs. The workload runs over loopback with the stub provider.

## December 7, 2026 baseline without the background worker

The API, PostgreSQL, and Redis shared four pinned CPU cores on a host with about 7.6 GiB RAM. PostgreSQL was capped at 3 GiB, Redis at 256 MiB, and Locust ran on separate cores. The local workload completed 4,063 requests with zero failures.

| Route group | Requests | p95 | Target |
|---|---:|---:|---:|
| Inventory read | 1,858 | 140 ms | ≤300 ms |
| Ledger write | 884 | 190 ms | ≤600 ms |
| Catalog search | 1,321 | 200 ms | ≤500 ms |

The CSV threshold checker passed each group.

## December 7, 2026 run after the P4 review fixes

The API, forecasting worker, PostgreSQL, and Redis shared the same four cores. The worker stayed up throughout the load run and persisted 200 forecasts. Locust measured 3,971 requests with zero failures.

| Route group | Requests | p95 | Target |
|---|---:|---:|---:|
| Inventory read | 1,767 | 180 ms | ≤300 ms |
| Ledger write | 890 | 240 ms | ≤600 ms |
| Catalog search | 1,314 | 280 ms | ≤500 ms |

The CSV threshold checker passed all three route groups.
