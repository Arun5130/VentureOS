PYTHON ?= python3
DEMO_COMPOSE = docker compose --env-file /dev/null -f ops/demo.compose.yml

.PHONY: demo demo-seed demo-serve demo-services

demo: demo-services
	$(PYTHON) apps/api/scripts/demo.py

demo-seed: demo-services
	$(PYTHON) apps/api/scripts/demo.py --seed-only

demo-serve: demo-services
	$(PYTHON) apps/api/scripts/demo.py --serve

demo-services:
	$(DEMO_COMPOSE) up -d --wait

.PHONY: web-client

web-client:
	$(PYTHON) apps/api/scripts/export_openapi.py > apps/web/.openapi.json
	npm --prefix apps/web run generate
