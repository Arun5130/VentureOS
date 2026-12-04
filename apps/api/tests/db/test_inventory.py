from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest
from psycopg import errors
from uuid6 import uuid7

from conftest import set_context
from test_auth_http import auth_header, register
from ventureos import inventory_http

ITEMS = "/api/items"
CSV_HEADER = "item_id,occurred_at,quantity,unit\n"


@pytest.fixture
def category(connect_as):
    db = connect_as()
    code = f"coffee-{uuid7()}"
    db.execute("INSERT INTO categories (code, name) VALUES (%s, 'Coffee')", (code,))
    db.execute(
        """
        INSERT INTO category_spec_keys (category_code, key, critical, allowed_values)
        VALUES (%s, 'grade', true, '["grade-aa", "grade-ab"]'), (%s, 'origin', false, NULL)
        """,
        (code, code),
    )
    return code


def key(account):
    return {**auth_header(account), "Idempotency-Key": str(uuid7())}


def create_item(browser, account, category, **fields):
    return browser.post(ITEMS, headers=key(account), json={
        "name": "House coffee", "category_code": category, "base_unit": "kg", "specs": {"grade": "Grade AA"},
        **fields,
    })


def move(browser, headers, item_id, quantity, unit="kg", kind="receipt"):
    return browser.post(
        f"{ITEMS}/{item_id}/movements", headers=headers, json={"kind": kind, "quantity": quantity, "unit": unit},
    )


def test_specs_and_archive_keep_the_ledger(browser, connect_as, category):
    _, account = register(browser)
    assert create_item(browser, account, category, specs={}).status_code == 422
    assert create_item(browser, account, category, specs={"grade": "AAA"}).status_code == 422
    assert create_item(browser, account, category, specs={"grade": "Grade AA", "extra": "text"}).status_code == 422
    assert create_item(browser, account, category, pack_size="0").status_code == 422

    created = create_item(browser, account, category, specs={"grade": "Grade AA", "origin": "  Mysore  "})
    assert created.status_code == 201
    item = created.json()
    assert item["specs"] == {"grade": "grade-aa", "origin": "Mysore"}
    assert Decimal(item["quantity"]) == 0
    item_id = item["id"]
    detail = f"{ITEMS}/{item_id}"
    edited = browser.patch(detail, headers=key(account), json={"specs": {"grade": "grade-aa"}, "name": "Roast"})
    assert edited.status_code == 200
    assert edited.json()["specs"] == {"grade": "grade-aa"}
    assert move(browser, key(account), item_id, "1").status_code == 201
    assert browser.patch(detail, headers=key(account), json={"base_unit": "L"}).status_code == 409
    archive_key = key(account)
    archive = browser.post(detail + "/archive", headers=archive_key)
    assert archive.status_code == 200 and archive.json()["archived_at"]
    assert browser.post(detail + "/archive", headers=archive_key).json() == archive.json()
    assert browser.get(detail, headers=auth_header(account)).status_code == 404
    assert browser.get(ITEMS, headers=auth_header(account)).json() == []
    assert move(browser, key(account), item_id, "1").status_code == 404
    assert connect_as("app_admin").execute(
        "SELECT quantity FROM stock_movements WHERE item_id = %s", (item_id,)
    ).fetchall() == [(Decimal("1.000"),)]


def test_conversion_idempotency_low_stock_and_tenant_isolation(browser, connect_as, category):
    _, account = register(browser)
    _, other = register(browser)
    item_id = create_item(browser, account, category, pack_size="2.500", reorder_threshold="1").json()["id"]
    post = key(account)
    trace = str(uuid7())
    post["X-Trace-Id"] = trace
    receipt = move(browser, post, item_id, "1", "bag")
    assert receipt.status_code == 201 and Decimal(receipt.json()["balance"]) == Decimal("2.5")
    assert move(browser, post, item_id, "1", "bag").json() == receipt.json()
    assert move(browser, post, item_id, "2", "bag").status_code == 409

    unsupported = [("1", "ml", "receipt"), ("0.1", "g", "receipt"), ("1", "kg", "consumption"),
                   ("0", "kg", "adjustment"), ("-1", "kg", "receipt")]
    for amount, unit, kind in unsupported:
        assert move(browser, key(account), item_id, amount, unit, kind).status_code == 422

    sold = move(browser, key(account), item_id, "-1500", "g", "consumption")
    assert sold.status_code == 201 and Decimal(sold.json()["balance"]) == 1
    assert browser.get("/api/inventory/low-stock", headers=auth_header(account)).json()[0]["id"] == item_id
    negative = move(browser, key(account), item_id, "-1.5", "kg", "adjustment")
    assert negative.status_code == 201 and negative.json()["negative_stock"]
    assert Decimal(negative.json()["balance"]) == Decimal("-0.500")

    assert browser.get(f"{ITEMS}/{item_id}", headers=auth_header(other)).status_code == 404
    assert move(browser, key(other), item_id, "1").status_code == 404
    admin = connect_as("app_admin")
    assert admin.execute(
        "SELECT count(*), sum(quantity) FROM stock_movements WHERE item_id = %s", (item_id,)
    ).fetchone() == (3, Decimal("-0.500"))
    assert admin.execute(
        """
        SELECT count(*) FROM outbox_events WHERE aggregate_id = %s AND event_type = 'stock.movement_recorded'
          AND headers ->> 'trace_id' = %s
        """,
        (item_id, trace),
    ).fetchone() == (1,)
    assert admin.execute(
        "SELECT trace_id FROM audit_log WHERE entity_id = %s", (receipt.json()["id"],)
    ).fetchone() == (trace,)

    liquid = create_item(browser, account, category, base_unit="L").json()["id"]
    assert move(browser, key(account), liquid, "1", "bag").status_code == 422
    milliliters = move(browser, key(account), liquid, "750", "ml")
    assert milliliters.status_code == 201 and Decimal(milliliters.json()["balance"]) == Decimal("0.750")


def test_concurrent_receipts_and_adjustments_match_ledger(browser, browser_app, connect_as, category):
    _, account = register(browser)
    item_id = create_item(browser, account, category).json()["id"]

    def record(amount):
        with closing(TestClient(browser_app, base_url="https://testserver")) as client:
            return move(client, key(account), item_id, amount, "kg", "adjustment")

    amounts = ["1.125", "-0.250"] * 6
    with ThreadPoolExecutor(max_workers=6) as executor:
        responses = list(executor.map(record, amounts))
    assert [response.status_code for response in responses] == [201] * len(amounts)
    db = connect_as("app_admin")
    quantity, total = db.execute(
        """
        SELECT l.quantity, sum(m.quantity) FROM inventory_levels l
        JOIN stock_movements m ON m.item_id = l.item_id WHERE l.item_id = %s GROUP BY l.quantity
        """,
        (item_id,),
    ).fetchone()
    assert quantity == total == sum(map(Decimal, amounts))


def test_ledger_event_balance_and_idempotency_rollback_together(browser, connect_as, category, monkeypatch):
    _, account = register(browser)
    item_id = create_item(browser, account, category).json()["id"]
    headers = key(account)

    def fail_audit(*args, **kwargs):
        raise RuntimeError("audit failure fixture")

    with monkeypatch.context() as patch:
        patch.setattr(inventory_http.audit, "record", fail_audit)
        assert move(browser, headers, item_id, "1").status_code == 500
    admin = connect_as("app_admin")
    assert admin.execute("SELECT quantity FROM inventory_levels WHERE item_id = %s", (item_id,)).fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM stock_movements WHERE item_id = %s", (item_id,)).fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM outbox_events WHERE aggregate_id = %s", (item_id,)).fetchone() == (0,)
    assert move(browser, headers, item_id, "1").status_code == 201


def test_ledger_rls_and_schema_constraints(browser, connect_as, category):
    _, account = register(browser)
    _, other = register(browser)
    tracked = create_item(browser, account, category).json()["id"]
    empty = create_item(browser, account, category).json()["id"]
    assert move(browser, key(account), tracked, "1").status_code == 201
    migrator = connect_as()
    migrator.execute("DELETE FROM items WHERE id = %s", (empty,))
    assert migrator.execute("SELECT 1 FROM inventory_levels WHERE item_id = %s", (empty,)).fetchone() is None
    with pytest.raises(errors.ForeignKeyViolation):
        migrator.execute("DELETE FROM items WHERE id = %s", (tracked,))
    with pytest.raises(errors.RaiseException, match="append-only"):
        migrator.execute("UPDATE stock_movements SET quantity = 2 WHERE item_id = %s", (tracked,))
    with pytest.raises(errors.CheckViolation):
        migrator.execute("UPDATE items SET pack_size = -1 WHERE id = %s", (tracked,))

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=other.json()["user_id"], tenant_id=other.json()["tenant_id"])
        assert tenant.execute("SELECT 1 FROM stock_movements WHERE item_id = %s", (tracked,)).fetchone() is None
        with pytest.raises(errors.ForeignKeyViolation), tenant.transaction():
            tenant.execute(
                """
                INSERT INTO stock_movements (id, tenant_id, item_id, kind, quantity, created_by)
                VALUES (%s, %s, %s, 'receipt', 1, %s)
                """,
                (uuid7(), other.json()["tenant_id"], tracked, other.json()["user_id"]),
            )

    with tenant.transaction():
        set_context(tenant, user_id=account.json()["user_id"], tenant_id=account.json()["tenant_id"])
        with pytest.raises(errors.CheckViolation), tenant.transaction():
            tenant.execute(
                """
                INSERT INTO stock_movements (id, tenant_id, item_id, kind, quantity, created_by)
                VALUES (%s, %s, %s, 'consumption', 1, %s)
                """,
                (uuid7(), account.json()["tenant_id"], tracked, account.json()["user_id"]),
            )


def import_csv(browser, headers, content):
    return browser.post(f"{ITEMS}/import-csv", headers={**headers, "Content-Type": "text/csv"}, content=content)


def test_csv_reports_rejections_and_replays_only_accepted_movements(browser, connect_as, category):
    _, account = register(browser)
    _, other = register(browser)
    item_id = create_item(browser, account, category, pack_size="2").json()["id"]
    cross_tenant = create_item(browser, other, category).json()["id"]
    headers = {**key(account), "X-Trace-Id": str(uuid7())}
    content = CSV_HEADER + "\n".join([
        f"{item_id},2025-01-02,500,g",
        "broken,2025-01-02,1,kg",
        f"{cross_tenant},2025-01-02,1,kg",
        f"{item_id},2025-01-02,0.1,g",
        f"{item_id},2025-01-02T03:04:05Z,1,bag",
        f"{item_id},2025-01-02T03:04:05,1,kg",
        f"{item_id},2025-01-02,1",
    ])
    result = import_csv(browser, headers, content)
    assert result.status_code == 200
    report = result.json()
    assert (report["imported"], report["rejected"]) == (2, 5)
    assert [(row["line"], row["error_code"]) for row in report["rows"]] == [
        (2, None), (3, "INVALID_ITEM_ID"), (4, "ITEM_NOT_FOUND"), (5, "INVALID_QUANTITY"),
        (6, None), (7, "INVALID_OCCURRENCE_DATE"), (8, "INVALID_COLUMN_COUNT"),
    ]
    assert import_csv(browser, headers, content).json() == report
    assert import_csv(browser, headers, content + "\n").status_code == 409

    admin = connect_as("app_admin")
    stored = admin.execute(
        "SELECT quantity, occurred_at, created_at FROM stock_movements WHERE item_id = %s ORDER BY occurred_at",
        (item_id,),
    ).fetchall()
    assert [(quantity, when.astimezone(UTC)) for quantity, when, _ in stored] == [
        (Decimal("-0.500"), datetime(2025, 1, 1, 18, 30, tzinfo=UTC)),
        (Decimal("-2.000"), datetime(2025, 1, 2, 3, 4, 5, tzinfo=UTC)),
    ]
    assert all(when < recorded for _, when, recorded in stored)
    assert admin.execute("SELECT quantity FROM inventory_levels WHERE item_id = %s", (item_id,)).fetchone() == (
        Decimal("-2.500"),
    )
    assert admin.execute(
        "SELECT count(*) FROM outbox_events WHERE aggregate_id = %s AND payload ? 'occurred_at'",
        (item_id,),
    ).fetchone() == (2,)


def test_csv_malformed_and_oversized_files_do_not_write(browser, connect_as, category):
    _, account = register(browser)
    item_id = create_item(browser, account, category).json()["id"]
    good = f"{item_id},2025-01-02,1,kg\n"
    assert import_csv(browser, key(account), CSV_HEADER + good + '"unterminated').status_code == 422
    assert import_csv(browser, key(account), "item_id,quantity,quantity,unit\n" + good).status_code == 422
    assert import_csv(browser, key(account), b"\xff").status_code == 422
    assert import_csv(browser, key(account), b"A" * (2 * 1024 * 1024 + 1)).status_code == 413
    assert import_csv(browser, key(account), CSV_HEADER + good * 10001).status_code == 413
    assert browser.post(f"{ITEMS}/import-csv", headers=key(account), json={"csv": good}).status_code == 415
    assert connect_as("app_admin").execute(
        "SELECT count(*) FROM stock_movements WHERE item_id = %s", (item_id,)
    ).fetchone() == (0,)


def test_csv_imports_eighteen_months_of_daily_consumption(browser, connect_as, category):
    _, account = register(browser)
    item_id = create_item(browser, account, category).json()["id"]
    start, end = date(2024, 1, 1), date(2025, 7, 1)
    days = (end - start).days + 1
    content = CSV_HEADER + "".join(
        f"{item_id},{start + timedelta(days=offset)},1,g\n" for offset in range(days)
    )
    result = import_csv(browser, key(account), content)
    assert result.status_code == 200
    assert (result.json()["imported"], result.json()["rejected"]) == (days, 0)
    admin = connect_as("app_admin")
    count, quantity, first, last, balance = admin.execute(
        """
        SELECT count(*), sum(m.quantity), min(m.occurred_at), max(m.occurred_at), l.quantity
        FROM stock_movements m JOIN inventory_levels l ON l.item_id = m.item_id
        WHERE m.item_id = %s GROUP BY l.quantity
        """,
        (item_id,),
    ).fetchone()
    assert count == days
    assert quantity == balance == Decimal("-0.001") * days
    assert (last - first).days == days - 1


def test_csv_rolls_back_all_rows_when_a_later_audit_write_fails(browser, connect_as, category, monkeypatch):
    _, account = register(browser)
    item_id = create_item(browser, account, category).json()["id"]
    headers = {**key(account), "X-Trace-Id": str(uuid7())}
    content = CSV_HEADER + f"{item_id},2025-01-02,1,kg\n{item_id},2025-01-03,1,kg\n"
    original_audit = inventory_http.audit.record
    calls = 0

    def fail_second_audit(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("audit failure fixture")
        return original_audit(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(inventory_http.audit, "record", fail_second_audit)
        assert import_csv(browser, headers, content).status_code == 500
    admin = connect_as("app_admin")
    assert admin.execute("SELECT quantity FROM inventory_levels WHERE item_id = %s", (item_id,)).fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM stock_movements WHERE item_id = %s", (item_id,)).fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM outbox_events WHERE aggregate_id = %s", (item_id,)).fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM audit_log WHERE trace_id = %s", (headers["X-Trace-Id"],)).fetchone() == (0,)
    assert import_csv(browser, headers, content).json()["imported"] == 2
