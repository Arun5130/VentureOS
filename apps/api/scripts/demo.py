"""Load the local demo fixtures and exercise the café purchase through the API."""
from argparse import ArgumentParser
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import os
from pathlib import Path
from random import Random
from secrets import token_hex
from threading import Event, Thread
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import Connection, connect
import uvicorn
from uuid6 import uuid7

from ventureos.fairmatch import service as fairmatch
from ventureos.identity.http import AuthSettings
from ventureos.identity.service import Registration, hash_password, signup
from ventureos.intelligence.forecasting import week_start
from ventureos.main import create_app
from ventureos.platform.worker import run
from ventureos.worker import subscriptions_for, sweep

DEMO_PASSWORD = "ventureos-local-demo-password"
DEMO_ADMIN_EMAIL = "demo-admin@example.com"
DEMO_DB = "127.0.0.1:55436/ventureos_demo"
MIGRATOR_DSN = f"postgresql://postgres:ventureos-demo-db@{DEMO_DB}"
WORKER_DSN = f"postgresql://app_worker:ventureos-test@{DEMO_DB}"
HISTORY_START = date(2024, 1, 1)
HISTORY_END = date(2025, 7, 1)
HISTORY_DAYS = (HISTORY_END - HISTORY_START).days
SEED = 42


@dataclass(frozen=True)
class Category:
    code: str
    name: str
    product_name: str
    unit: str
    spec_key: str
    specs: tuple[str, str]
    price: int
    gst_rate: int


COFFEE = Category("demo-coffee", "Coffee beans", "Roasted Arabica", "kg", "grade", ("grade-aa", "grade-ab"), 620, 5)
MILK = Category("demo-milk", "Milk", "Whole milk", "L", "fat", ("whole", "low-fat"), 72, 5)
CUPS = Category("demo-cups", "Cups", "Paper cups", "unit", "size", ("8-oz", "12-oz"), 4, 18)
CATEGORIES = (COFFEE, MILK, CUPS)
CAFE_CATEGORIES = (COFFEE,) * 6 + (MILK,) * 2 + (CUPS,) * 2
SUPPLIER_CATEGORIES = (COFFEE,) * 7 + (MILK,) * 4 + (CUPS,) * 4


def settings() -> AuthSettings:
    return AuthSettings(
        auth_dsn=f"postgresql://app_auth:ventureos-test@{DEMO_DB}",
        tenant_dsn=f"postgresql://app_tenant:ventureos-test@{DEMO_DB}",
        admin_dsn=f"postgresql://app_admin:ventureos-test@{DEMO_DB}",
        jwt_secret=token_hex(32),
        redis_url="redis://127.0.0.1:56381/0",
        redis_namespace="ventureos:demo",
    )


def seed_categories(db: Connection) -> None:
    with db.transaction():
        for category in CATEGORIES:
            db.execute("INSERT INTO categories (code, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                       (category.code, category.name))
            db.execute("""
                INSERT INTO category_spec_keys (category_code, key, critical, allowed_values)
                VALUES (%s, %s, true, to_jsonb(%s::text[])) ON CONFLICT DO NOTHING
            """, (category.code, category.spec_key, list(category.specs)))


def ensure_account(db: Connection, auth: Connection, index: int, *, supply: bool) -> str:
    label = f"Supplier {index:02d}" if supply else f"Café {index:02d}"
    email = f"demo-{'supplier' if supply else 'cafe'}-{index:02d}@example.com"
    rows = db.execute("""
        SELECT t.name, t.can_buy, t.can_supply, m.role, u.is_platform_admin
        FROM users u LEFT JOIN memberships m ON m.user_id = u.id LEFT JOIN tenants t ON t.id = m.tenant_id
        WHERE u.email = %s
    """, (email,)).fetchall()
    if not rows:
        signup(auth, Registration(email, DEMO_PASSWORD, label), can_buy=not supply, can_supply=supply)
    elif rows != [(label, not supply, supply, "owner", False)]:
        raise RuntimeError(f"Demo account {email} has unexpected tenancy")
    return email


def ensure_platform_admin(db: Connection) -> None:
    with db.transaction():
        db.execute("""
            INSERT INTO users (id, email, password_hash, display_name, is_platform_admin)
            VALUES (%s, %s, %s, %s, true) ON CONFLICT (email) DO NOTHING
        """, (uuid7(), DEMO_ADMIN_EMAIL, hash_password(DEMO_PASSWORD), "Demo Platform Administrator"))
        account = db.execute("""
            SELECT u.is_platform_admin, EXISTS (SELECT 1 FROM memberships m WHERE m.user_id = u.id)
            FROM users u WHERE u.email = %s
        """, (DEMO_ADMIN_EMAIL,)).fetchone()
        if account != (True, False):
            raise RuntimeError(f"Demo account {DEMO_ADMIN_EMAIL} must be a tenantless platform administrator")


def request(
    client: TestClient, method: str, path: str, status: int, *,
    actor: dict | None = None, fixture: str | None = None, **kwargs,
):
    headers = kwargs.pop("headers", {})
    if actor is not None:
        headers["Authorization"] = f"Bearer {actor['access_token']}"
        if method != "GET":
            headers["Idempotency-Key"] = str(uuid5(NAMESPACE_URL, f"ventureos-demo-42/{fixture}") if fixture else uuid4())
    response = client.request(method, path, headers=headers, **kwargs)
    if response.status_code != status:
        raise RuntimeError(f"{method} {path} returned {response.status_code}. Trace {response.headers.get('X-Trace-Id')}")
    return response.json()


def login(client: TestClient, email: str) -> dict:
    return request(client, "POST", "/auth/login", 200, json={"email": email, "password": DEMO_PASSWORD})


def daily_consumption(category: Category, random: Random):
    for offset in range(HISTORY_DAYS):
        day = HISTORY_START + timedelta(days=offset)
        weekend = day.weekday() >= 5
        if category.unit == "unit":
            amount = Decimal(random.randint(14, 29) + (6 if weekend else 0))
        else:
            amount = Decimal(random.randint(450, 850) + (150 if weekend else 0)).scaleb(-3)
        yield day, amount


def seed_item(client: TestClient, actor: dict, category: Category, fixture: str) -> dict:
    return request(
        client, "POST", "/items", 201, actor=actor, fixture=fixture,
        json={
            "name": category.product_name, "category_code": category.code, "base_unit": category.unit,
            "specs": {category.spec_key: category.specs[0]}, "reorder_threshold": "8",
        },
    )


def seed_cafe(client: TestClient, actor: dict, index: int, category: Category, random: Random) -> dict:
    item = seed_item(client, actor, category, f"cafe/{index}/item")
    history = list(daily_consumption(category, random))
    # Keep the legacy random sequence for Cafés 02–10. Café 01 now gets rolling weekly demand.
    if index == 1:
        return item
    lines = ["item_id,occurred_at,quantity,unit"]
    total = Decimal(0)
    for day, amount in history:
        total += amount
        lines.append(f"{item['id']},{day.isoformat()},{amount},{category.unit}")

    request(
        client, "POST", f"/items/{item['id']}/movements", 201, actor=actor, fixture=f"cafe/{index}/opening",
        json={"kind": "receipt", "unit": category.unit, "quantity": str(total + 3), "note": "Demo opening position"},
    )
    imported = request(
        client, "POST", "/items/import-csv", 200, actor=actor, fixture=f"cafe/{index}/history",
        headers={"Content-Type": "text/csv"}, content=("\n".join(lines) + "\n").encode(),
    )
    if (imported["imported"], imported["rejected"]) != (HISTORY_DAYS, 0):
        raise RuntimeError(f"Café {index:02d} did not import its complete consumption history")
    return item


def seed_planning_week(client: TestClient, actor: dict, item: dict, week: date, quantity: Decimal) -> None:
    fixture = f"cafe/1/planning/{item['id']}/{week.isoformat()}"
    unit = item["base_unit"]
    path = f"/items/{item['id']}/movements"
    # Offset the backfill without resetting receipts or consumption entered by a demo user.
    request(client, "POST", path, 201, actor=actor, fixture=f"{fixture}/receipt", json={
        "kind": "receipt", "unit": unit, "quantity": str(quantity), "note": "Demo weekly replenishment",
    })
    sunday = week + timedelta(days=6)
    content = f"item_id,occurred_at,quantity,unit\n{item['id']},{sunday.isoformat()},{quantity},{unit}\n"
    result = request(client, "POST", "/items/import-csv", 200, actor=actor, fixture=f"{fixture}/consumption",
                     headers={"Content-Type": "text/csv"}, content=content.encode())
    if (result["imported"], result["rejected"]) != (1, 0):
        raise RuntimeError(f"Could not seed {item['name']} consumption for {week}")


def seed_planning_history(db: Connection, client: TestClient, actor: dict, coffee: dict) -> None:
    timezone, = db.execute("SELECT timezone FROM tenants WHERE id = %s", (actor["tenant_id"],)).fetchone()
    tz = ZoneInfo(timezone)
    cutoff = week_start(datetime.now(tz).date())
    milk = seed_item(client, actor, MILK, "cafe/1/planning/milk")
    cups = seed_item(client, actor, CUPS, "cafe/1/planning/cups")
    for item, reserve in ((milk, "4"), (cups, "90")):
        request(client, "POST", f"/items/{item['id']}/movements", 201, actor=actor,
                fixture=f"cafe/1/planning/{item['id']}/opening", json={
                    "kind": "receipt", "unit": item["base_unit"], "quantity": reserve, "note": "Demo opening position",
                })

    # Use a calendar-anchored pattern so overlapping weeks replay the same payload on later runs.
    demand_factors = (96, 99, 103, 108, 105, 100, 95, 93, 98, 102)
    for offset in range(10, 0, -1):
        week = cutoff - timedelta(weeks=offset)
        factor = demand_factors[(week.toordinal() // 7) % len(demand_factors)]
        for item, weekly_demand in ((coffee, 24), (milk, 45)):
            seed_planning_week(client, actor, item, week, Decimal(weekly_demand * factor).scaleb(-2))

    # Anchor the sparse example to item creation so it stays at two observed weeks on reruns.
    cups_start = week_start(datetime.fromisoformat(cups["created_at"]).astimezone(tz).date())
    seed_planning_week(client, actor, cups, cups_start - timedelta(weeks=2), Decimal(82))
    seed_planning_week(client, actor, cups, cups_start - timedelta(weeks=1), Decimal(94))


def seed_supplier(client: TestClient, actor: dict, index: int, category: Category) -> dict:
    request(
        client, "PUT", "/supplier/profile", 200, actor=actor, fixture=f"supplier/{index}/profile",
        json={"display_name": f"Demo Supplier {index:02d}", "address_text": f"{index} Sample Road, Bengaluru",
              "latitude": 12.97, "longitude": 77.59},
    )
    product = request(
        client, "POST", "/supplier/products", 201, actor=actor, fixture=f"supplier/{index}/product",
        json={
            "name": f"{category.product_name} · Supplier {index:02d}", "category_code": category.code,
            "specs": {category.spec_key: category.specs[0]}, "base_unit": category.unit, "moq": "5",
            "on_hand": "300", "lead_time_days": 2 + (index - 1) % 3, "gst_rate": category.gst_rate,
        },
    )
    price = category.price + 10 * (index - 1)
    return request(
        client, "PUT", f"/supplier/products/{product['id']}/tiers", 200, actor=actor,
        fixture=f"supplier/{index}/tiers", json={"tiers": [
            {"min_qty": "5", "max_qty": "10", "unit_price": str(price + 5)},
            {"min_qty": "10", "unit_price": str(price)},
        ]},
    )


def seed(db: Connection, auth: Connection, client: TestClient) -> tuple[list, list]:
    random = Random(SEED)
    ensure_platform_admin(db)
    seed_categories(db)
    cafes = []
    for index, category in enumerate(CAFE_CATEGORIES, start=1):
        buyer = login(client, ensure_account(db, auth, index, supply=False))
        cafes.append((buyer, seed_cafe(client, buyer, index, category, random)))
    seed_planning_history(db, client, *cafes[0])
    suppliers = []
    for index, category in enumerate(SUPPLIER_CATEGORIES, start=1):
        supplier = login(client, ensure_account(db, auth, index, supply=True))
        suppliers.append((supplier, seed_supplier(client, supplier, index, category)))
    print(f"Seed {SEED} ready. {len(cafes)} cafés, {len(suppliers)} suppliers, {HISTORY_DAYS} daily entries each"
          " for Cafés 02–10, plus Café 01 planning history.", flush=True)
    return cafes, suppliers


def cafe_story(client: TestClient, buyer: dict, item: dict, suppliers: list) -> None:
    quantity = Decimal(10)
    item_path = f"/items/{item['id']}"
    stock_before = Decimal(request(client, "GET", item_path, 200, actor=buyer)["quantity"])
    matches = request(client, "GET", "/suppliers/search", 200, actor=buyer, params={
        "q": "arabica", "category_code": COFFEE.code, "base_unit": "kg", "quantity": str(quantity),
    })
    products = {product["id"]: product for product in matches["products"]}
    if any(product["id"] not in products for _, product in suppliers):
        raise RuntimeError("The first two demo suppliers must have 10 kg available")

    now = datetime.now(UTC)
    draft = request(client, "POST", "/rfqs", 201, actor=buyer, json={
        "buyer_item_id": item["id"], "quantity": str(quantity), "budget_unit_price": "650",
        "needed_by": (now + timedelta(days=6)).isoformat(),
    })
    rfq_path = f"/rfqs/{draft['id']}"
    request(client, "POST", f"{rfq_path}/invitations", 200, actor=buyer, json={
        "supplier_tenant_ids": [supplier["tenant_id"] for supplier, _ in suppliers],
    })
    quotes = []
    for supplier, product in suppliers:
        quotes.append(request(client, "POST", f"{rfq_path}/quotes", 201, actor=supplier, json={
            "product_id": product["id"], "quantity": str(quantity), "unit_price": product["tiers"][-1]["unit_price"],
            "lead_time_days": product["lead_time_days"],
            "delivery_by": (now + timedelta(days=product["lead_time_days"])).isoformat(),
        }))

    supplier, product = suppliers[0]
    recommendation = request(client, "POST", f"{rfq_path}/counter-recommendations", 201,
                             actor=buyer, json={"quote_id": quotes[0]["id"]})
    request(client, "POST", f"/counter-recommendations/{recommendation['id']}/send", 200, actor=buyer)
    supplier_rfqs = request(client, "GET", "/supplier/rfqs", 200, actor=supplier)
    supplier_rfq = next(row for row in supplier_rfqs if row["id"] == draft["id"])
    if not any(offer["id"] == recommendation["id"] for offer in supplier_rfq["counter_offers"]):
        raise RuntimeError("The supplier could not see the sent counter-offer")
    revised = request(client, "PATCH", f"/quotes/{quotes[0]['id']}", 200, actor=supplier,
                      json={"unit_price": recommendation["recommended_unit_price"]})
    comparison = request(client, "GET", f"{rfq_path}/quote-comparison", 200, actor=buyer)
    if not comparison["ranked"] or comparison["ranked"][0]["quote_id"] != revised["id"]:
        raise RuntimeError("The revised demo quote should rank first")

    order = request(client, "POST", f"/quotes/{revised['id']}/accept", 201, actor=buyer)
    po_path = f"/pos/{order['id']}"
    starting_product = products[product["id"]]
    supplier_catalog = request(client, "GET", "/supplier/products", 200, actor=supplier)
    held_product = next(row for row in supplier_catalog if row["id"] == product["id"])
    if (
        Decimal(held_product["on_hand"]) != Decimal(starting_product["on_hand"])
        or Decimal(held_product["reserved_qty"]) != Decimal(starting_product["reserved_qty"]) + quantity
    ):
        raise RuntimeError("The accepted quote did not reserve the ordered quantity")
    received = request(client, "POST", f"{po_path}/receive", 201, actor=buyer)
    final_order = request(client, "GET", po_path, 200, actor=buyer)
    new_stock = Decimal(request(client, "GET", item_path, 200, actor=buyer)["quantity"])
    supplier_catalog = request(client, "GET", "/supplier/products", 200, actor=supplier)
    final_product = next(row for row in supplier_catalog if row["id"] == product["id"])
    if (
        final_order["status"] != "received" or Decimal(received["quantity"]) != quantity
        or new_stock != stock_before + quantity
        or Decimal(final_product["on_hand"]) != Decimal(starting_product["on_hand"]) - quantity
        or Decimal(final_product["reserved_qty"]) != Decimal(starting_product["reserved_qty"])
    ):
        raise RuntimeError("The received order did not reconcile with buyer and supplier stock")
    print(f"Café 01 bought {quantity} kg of Arabica. PO {order['id']} received for INR {order['line_total']}.")
    print(f"Buyer stock {stock_before} → {new_stock} kg. Supplier on hand {starting_product['on_hand']} → {final_product['on_hand']} kg.")


def pool_story(client: TestClient, db: Connection, worker: Connection, cafes: list, suppliers: list) -> None:
    buyers = cafes[:3]
    drained, runner_up = suppliers[:2]
    now = datetime.now(UTC)

    def pool_with_quotes(quoting: list[tuple[dict, dict]]) -> tuple[str, list[str]]:
        commitments = [
            request(client, "POST", "/pools/commitments", 201, actor=buyer, json={
                "buyer_item_id": item["id"], "desired_qty": "3", "min_qty": "2",
                "needed_by": (now + timedelta(days=7)).isoformat(), "latitude": 12.97, "longitude": 77.59,
            })
            for buyer, item in buyers
        ]
        fairmatch.sweep(worker)
        buyer = buyers[0][0]
        active = request(client, "GET", "/pools/commitments", 200, actor=buyer)
        pool_id = next(row["pool_id"] for row in active if row["id"] == commitments[0]["id"])
        rfq_id, = db.execute("SELECT pool_rfq_id FROM demand_pools WHERE id = %s", (pool_id,)).fetchone()
        quotes = [
            request(client, "POST", f"/pool-rfqs/{rfq_id}/quotes", 201, actor=supplier, json={
                "product_id": product["id"], "quantity": "7", "unit_price": product["tiers"][0]["unit_price"],
                "lead_time_days": product["lead_time_days"],
                "delivery_by": (now + timedelta(days=max(3, product["lead_time_days"]))).isoformat(),
            })["id"]
            for supplier, product in quoting
        ]
        # Advance the clock boundary for this newly created demo RFQ only.
        db.execute("UPDATE rfqs SET response_deadline = clock_timestamp() WHERE id = %s", (rfq_id,))
        fairmatch.sweep(worker)
        return pool_id, quotes

    def decide(pool_id, actor, decision):
        path = f"/pools/{pool_id}/allocations"
        review = request(client, "POST", f"{path}/review", 201, actor=actor)
        request(client, "POST", f"{path}/{decision}", 200, actor=actor, json={
            "approval_id": review["approval_id"], "payload_hash": review["payload_hash"],
        })

    def shares(pool_id):
        quantities = {}
        for buyer, _ in buyers:
            detail = request(client, "GET", f"/pools/{pool_id}", 200, actor=buyer)
            quantities[detail["commitment"]["id"]] = detail["allocation"]["allocated_qty"]
        return [quantities[str(commitment_id)] for commitment_id, in db.execute("""
            SELECT id FROM pool_commitments WHERE pool_id = %s ORDER BY created_at, id
        """, (pool_id,))]


    drained_actor, drained_product = drained
    drained_path = f"/supplier/products/{drained_product['id']}"
    runner_actor, runner_product = runner_up
    runner_path = f"/supplier/products/{runner_product['id']}"
    catalog = request(client, "GET", "/supplier/products", 200, actor=drained_actor)
    original_stock = next(row["on_hand"] for row in catalog if row["id"] == drained_product["id"])
    request(client, "PATCH", drained_path, 200, actor=drained_actor, json={"on_hand": "0"})
    try:
        pool_id, quotes = pool_with_quotes([drained, runner_up])
        selected, = db.execute("SELECT selected_quote_id::text FROM demand_pools WHERE id = %s", (pool_id,)).fetchone()
        fine_shares = shares(pool_id)
        if selected != quotes[1] or fine_shares != ["2.334", "2.333", "2.333"]:
            raise RuntimeError("The runner-up should supply the partial pool in 0.001 kg steps")
        for buyer, _ in buyers:
            decide(pool_id, buyer, "approve")
        fairmatch.sweep(worker)
        for buyer, item in buyers:
            orders = request(client, "GET", "/pos", 200, actor=buyer)
            order = next(row for row in orders if row["pool_id"] == pool_id and row["buyer_item_id"] == item["id"])
            request(client, "POST", f"/pos/{order['id']}/receive", 201, actor=buyer)
        fairmatch.sweep(worker)
        if request(client, "GET", f"/pools/{pool_id}", 200, actor=buyers[0][0])["status"] != "fulfilled":
            raise RuntimeError("The partial pool should be fulfilled after all three receipts")
        print(f"Partial pool: drained top-ranked supplier skipped. Received {' / '.join(fine_shares)} kg.")

        pool_id, _ = pool_with_quotes([drained])
        for buyer, item in buyers:
            detail = request(client, "GET", f"/pools/{pool_id}", 200, actor=buyer)
            draft_id = detail["commitment"]["fallback_rfq_id"]
            if detail["expiry_reason"] != "stock_unavailable" or not draft_id:
                raise RuntimeError("A pool without holdable stock should produce solo drafts")
            draft = request(client, "GET", f"/rfqs/{draft_id}", 200, actor=buyer)
            if draft["buyer_item_id"] != item["id"] or draft["status"] != "draft":
                raise RuntimeError("The solo draft should preserve the buyer's selected item")
        print("Hold-fail fallback: three private solo drafts created.")

        request(client, "PATCH", runner_path, 200, actor=runner_actor, json={"allocation_step": "0.500"})
        try:
            pool_id, _ = pool_with_quotes([runner_up])
            half_shares = shares(pool_id)
            if half_shares != ["2.500", "2.500", "2.000"]:
                raise RuntimeError("The allocation must use the catalog's 0.5 kg step")
            decide(pool_id, buyers[0][0], "decline")
            fairmatch.sweep(worker)
            print(f"Half-kilo steps: {' / '.join(half_shares)} kg. Decline released the pool hold.")
        finally:
            request(client, "PATCH", runner_path, 200, actor=runner_actor,
                    json={"allocation_step": runner_product["allocation_step"]})
    finally:
        request(client, "PATCH", drained_path, 200, actor=drained_actor, json={"on_hand": original_stock})


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--seed-only", action="store_true")
    modes.add_argument("--serve", action="store_true")
    args = parser.parse_args()
    os.environ["DATABASE_URL"] = MIGRATOR_DSN.replace("postgresql://", "postgresql+psycopg://", 1)
    os.environ.pop("GEMINI_API_KEY", None)
    os.environ["VENTUREOS_COPILOT_PROVIDER"] = "stub"

    config = settings()
    with connect(MIGRATOR_DSN, autocommit=True) as db:
        db.execute("SELECT pg_advisory_lock(hashtextextended('ventureos-local-demo', 0))")
        command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), "head")
        with connect(config.auth_dsn, autocommit=True) as auth, TestClient(
            create_app(config), base_url="https://demo.example.com",
        ) as client:
            cafes, suppliers = seed(db, auth, client)
            if not args.seed_only and not args.serve:
                cafe_story(client, *cafes[0], suppliers=suppliers[:2])
                with connect(WORKER_DSN, autocommit=True) as worker:
                    pool_story(client, db, worker, cafes, suppliers)
    if args.serve:
        print("Demo API docs at http://127.0.0.1:8001/docs")
        stop = Event()
        worker = Thread(target=run, args=(WORKER_DSN, stop),
                        kwargs={"subscriptions": subscriptions_for(None), "sweep": sweep})
        worker.start()
        try:
            uvicorn.run(create_app(config), host="127.0.0.1", port=8001)
        finally:
            stop.set()
            worker.join()


if __name__ == "__main__":
    main()
