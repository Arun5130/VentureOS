"""Seed the documented 100-tenant load fixture in a new, disposable database."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from fastapi.testclient import TestClient
from psycopg import connect
from psycopg.types.json import Jsonb

from ventureos.identity.service import hash_password
from ventureos.main import create_app


BUYERS = 50
SUPPLIERS = 50
ITEMS_PER_BUYER = 5
PRODUCTS_PER_SUPPLIER = 100
MOVEMENTS_PER_ITEM = 800
PASSWORD = "ventureos-benchmark-fixture-only"


def fixture_id(kind: str, index: int):
    return uuid5(NAMESPACE_URL, f"ventureos-benchmark-v1/{kind}/{index}")


def seed() -> list[dict]:
    actors = []
    with connect(os.environ["VENTUREOS_BENCH_MIGRATOR_DSN"]) as db:
        if db.execute("SELECT EXISTS (SELECT 1 FROM tenants)").fetchone()[0]:
            raise RuntimeError("Use a fresh benchmark database")
        db.execute("INSERT INTO categories (code, name) VALUES ('bench-coffee','Benchmark coffee')")
        db.execute("""
            INSERT INTO category_spec_keys (category_code, key, critical, allowed_values)
            VALUES ('bench-coffee', 'grade', true, '["grade-aa"]')
        """)
        password = hash_password(PASSWORD)
        now = datetime.now(UTC)
        specs = Jsonb({"grade": "grade-aa"})

        with db.cursor() as cur:
            cur.executemany("""
                INSERT INTO tenants (id, name, can_buy, can_supply) VALUES (%s,%s,%s,%s)
            """, [(fixture_id("tenant", i), f"Benchmark tenant {i}", i < BUYERS, i >= BUYERS)
                  for i in range(BUYERS + SUPPLIERS)])
            cur.executemany("""
                INSERT INTO users (id, email, display_name, password_hash) VALUES (%s,%s,%s,%s)
            """, [(fixture_id("user", i), f"benchmark-{i}@example.com", f"Benchmark owner {i}", password)
                  for i in range(BUYERS + SUPPLIERS)])
            cur.executemany("""
                INSERT INTO memberships (id, tenant_id, user_id, role) VALUES (%s,%s,%s,'owner')
            """, [(fixture_id("membership", i), fixture_id("tenant", i), fixture_id("user", i))
                  for i in range(BUYERS + SUPPLIERS)])
            cur.executemany("""
                INSERT INTO supplier_profiles (tenant_id, display_name, address_text, latitude, longitude)
                VALUES (%s,%s,'Benchmark address',12.97,77.59)
            """, [(fixture_id("tenant", BUYERS + i), f"Benchmark supplier {i}") for i in range(SUPPLIERS)])
            catalog = [
                (fixture_id("product", i), fixture_id("tenant", BUYERS + i // PRODUCTS_PER_SUPPLIER),
                 f"{('Arabica' if i % 5 else 'Robusta')} coffee lot {i}") for i in range(SUPPLIERS * PRODUCTS_PER_SUPPLIER)
            ]
            cur.executemany("""
                INSERT INTO catalog_products (id, supplier_tenant_id, category_code, name, specs,
                    base_unit, moq, lead_time_days, on_hand, search_text)
                VALUES (%s, %s, 'bench-coffee', %s, %s, 'kg', 5, 2, 300, %s)
            """, [(product, supplier, name, specs, name) for product, supplier, name in catalog])
            cur.executemany("""
                INSERT INTO price_tiers (id, product_id, min_qty, unit_price) VALUES (%s, %s, 5, %s)
            """, [(fixture_id("tier", i), product, 500 + i % 60) for i, (product, _, _) in enumerate(catalog)])
            item_ids = [(fixture_id("item", i), fixture_id("tenant", i // ITEMS_PER_BUYER))
                        for i in range(BUYERS * ITEMS_PER_BUYER)]
            cur.executemany("""
                INSERT INTO items (id, tenant_id, category_code, name, specs, base_unit, search_text)
                VALUES (%s, %s, 'bench-coffee', 'Arabica coffee', %s, 'kg', 'Arabica coffee')
            """, [(item, tenant, specs) for item, tenant in item_ids])
            with cur.copy("""
                COPY stock_movements
                    (id, tenant_id, item_id, kind, quantity, created_by, occurred_at, created_at)
                FROM STDIN
            """) as copy:
                for index, (item, tenant) in enumerate(item_ids):
                    user = fixture_id("user", index // ITEMS_PER_BUYER)
                    for offset in range(MOVEMENTS_PER_ITEM):
                        timestamp = now - timedelta(hours=12 * (MOVEMENTS_PER_ITEM - offset))
                        if offset == 0:
                            quantity = Decimal(100 if index in (0, ITEMS_PER_BUYER) else 200)
                        else:
                            quantity = -Decimal(10 + (offset + index) % 7).scaleb(-2)
                        copy.write_row((fixture_id("movement", index * MOVEMENTS_PER_ITEM + offset), tenant, item,
                                        "receipt" if not offset else "consumption", quantity, user, timestamp, timestamp))
            cur.execute("""
                INSERT INTO inventory_levels (item_id, tenant_id, quantity)
                SELECT item_id, tenant_id, sum(quantity) FROM stock_movements GROUP BY item_id, tenant_id
            """)
    for index in range(BUYERS):
        actors.append({"email": f"benchmark-{index}@example.com", "item_id": str(fixture_id("item", index * ITEMS_PER_BUYER))})
    return actors


def main() -> None:
    actors = seed()
    app = create_app()
    for index, actor in enumerate(actors):
        # The fixture models distinct clients and keeps login setup outside the measured requests.
        with TestClient(app, client=(f"192.0.2.{index + 1}", 10000 + index)) as client:
            response = client.post("/auth/login", json={"email": actor["email"], "password": PASSWORD})
            response.raise_for_status()
            actor["access_token"] = response.json()["access_token"]
    output = Path(os.environ["VENTUREOS_BENCH_ACTORS"])
    with output.open("x", encoding="utf-8") as manifest:
        json.dump(actors, manifest)
    print("Seeded 100 tenants, 50 suppliers, 5,000 products, and 200,000 stock movements.")


if __name__ == "__main__":
    os.umask(0o077)
    main()
