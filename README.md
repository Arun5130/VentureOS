# VentureOS

VentureOS is a multi-tenant procurement workspace for buyers and suppliers. Buyers track inventory, find suppliers, request and compare quotes, and receive purchase orders. Copilot turns a plain-English purchase request into an RFQ proposal for human review. FairMatch pools demand across buyers, and Planning uses recorded consumption to forecast demand and suggest reorders.

The web app uses Next.js and TypeScript. The FastAPI backend and Python worker use PostgreSQL with pgvector, and Redis supports authentication and rate limiting. PostgreSQL row-level security enforces tenant boundaries, and the worker processes durable jobs from the transactional outbox.

## Run the local demo

Install Python 3.12 or newer, Node.js 24, and Docker with Compose. Run these commands from the repository root.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e 'apps/api[dev,forecast]'
npm --prefix apps/web ci
make demo-serve PYTHON=.venv/bin/python
```

The demo seeds its local database and starts the API and worker. It uses the built-in Copilot stub and keyword search. In a second terminal, start the web app.

```sh
npm --prefix apps/web run dev -- --hostname 127.0.0.1
```

Open the workspace at `http://127.0.0.1:3000`. The web app proxies `/api` to port `8001`. Swagger is available at [local API docs](http://127.0.0.1:8001/docs).

| Workspace | Page | Demo email |
| --- | --- | --- |
| Buyer | `/` | `demo-cafe-01@example.com` |
| Supplier | `/` | `demo-supplier-01@example.com` |
| Platform admin | `/admin` | `demo-admin@example.com` |

All three accounts use `ventureos-local-demo-password` in the local demo. Use separate browser profiles to keep multiple sessions open.

### Try the workflows

- Sign in as Café 01 and open **Overview** for the inventory, pool, approval, and reorder snapshot.
- Open **Planning** to compare Roasted Arabica’s XGBoost forecast with the low-confidence moving average for Paper cups. Whole milk also has ten weeks of seeded demand. The worker generates forecasts and reorder recommendations after startup.
- In **Copilot**, try `Order 5 kg of Roasted Arabica by tomorrow, up to INR 650 per kg.` Review the hash and approve the proposed RFQ draft.
- Sign in as the platform admin at `/admin` to open the flagged-order queue and notifications.

`make demo-seed PYTHON=.venv/bin/python` loads the fixtures for a manual walkthrough. `make demo PYTHON=.venv/bin/python` runs a purchase and exercises the pooling scenarios. The following command stops the demo containers and retains their data.

```sh
docker compose --env-file /dev/null -f ops/demo.compose.yml stop
```

## Verify changes

Run these checks with the virtual environment active and web dependencies installed.

```sh
(cd apps/api && lint-imports)
pytest apps/api/tests/unit -q
node --test apps/web/tests/*.test.mjs
npm --prefix apps/web run typecheck
npm --prefix apps/web run build
```

The database test workflow initializes PostgreSQL and Redis, provisions the fixture roles, and runs the API suite. For the local integration-test setup, follow the [database workflow](.github/workflows/database.yml).

Run `make web-client PYTHON=.venv/bin/python` after changing an API contract to regenerate the frontend types. [Web workflow](.github/workflows/web.yml)

## Project documentation

- [Requirements and acceptance criteria](docs/REQUIREMENTS.md)
- [Architecture and procurement walkthrough](docs/ARCHITECTURE.md)
- [Forecast backtest](docs/FORECAST_BACKTEST.md)
- [Backup and restore](docs/BACKUP_RESTORE.md)
- [Administrator password recovery](docs/ADMIN_PASSWORD_RECOVERY.md)
