import json
from decimal import Decimal
from uuid import UUID

import httpx

import pytest
from psycopg.pq import TransactionStatus
from conftest import set_context
from test_auth_http import auth_header, register
from test_inventory import category, key
from test_supplier_catalog import PRODUCTS, SEARCH, create_product

from ventureos import embedding_provider
from ventureos.embedding_provider import DIMENSIONS, CircuitEmbeddings, EmbeddingUnavailable, GeminiEmbeddings, encode_vector
from ventureos.platform import outbox
from ventureos.suppliers import service
from ventureos.worker import subscriptions_for


def fixture_vector(axis=0):
    values = [0] * DIMENSIONS
    values[axis] = 1
    return encode_vector(values)


class TestEmbedder:
    __test__ = False
    model_key = "fixture:catalog-v1"

    def __init__(self, *, conn=None, fail=False):
        self.conn = conn
        self.fail = fail

    def embed(self, text):
        if self.conn is not None:
            assert self.conn.info.transaction_status == TransactionStatus.IDLE
        if self.fail:
            raise EmbeddingUnavailable("fixture unavailable")
        return fixture_vector()

    def close(self):
        pass


def catalog_subscriptions(provider):
    return {contract: consumers for contract, consumers in subscriptions_for(provider).items()
            if contract[0].startswith("catalog.")}


def test_embedding_worker_persists_only_the_current_revision(browser, connect_as, category):
    _, supplier = register(browser)
    product = create_product(browser, supplier, category).json()
    route = f"{PRODUCTS}/{product['id']}"
    db = connect_as()
    worker = connect_as("app_worker")
    provider = TestEmbedder(conn=worker)
    subscriptions = catalog_subscriptions(provider)
    assert outbox.dispatch(worker, subscriptions) == 1
    old = outbox.claim(worker, subscriptions, "embedding-test")
    assert old is not None
    assert browser.patch(route, headers=key(supplier), json={"name": "Updated coffee"}).status_code == 200

    effect = subscriptions[old.contract][old.consumer](old.event)
    assert outbox.finalize(worker, old, effect)
    assert db.execute(
        "SELECT embedding_status, embedding IS NULL FROM catalog_products WHERE id = %s", (product["id"],)
    ).fetchone() == ("pending", True)

    assert outbox.dispatch(worker, subscriptions) == 1
    assert outbox.run_one(worker, subscriptions, "embedding-test")
    assert db.execute("""
        SELECT embedding_status, embedding_model, embedding IS NOT NULL
        FROM catalog_products WHERE id = %s
    """, (product["id"],)).fetchone() == ("ready", provider.model_key, True)


def test_embedding_failure_retries_then_marks_current_product_failed(browser, connect_as, category):
    _, supplier = register(browser)
    product = create_product(browser, supplier, category).json()
    reader, worker = connect_as("app_admin"), connect_as("app_worker")
    subscriptions = catalog_subscriptions(TestEmbedder(conn=worker, fail=True))

    outbox.dispatch(worker, subscriptions)
    job_id, = reader.execute("""
        SELECT j.id FROM outbox_jobs j JOIN outbox_events e ON e.id = j.event_id
        WHERE e.aggregate_id = %s AND j.consumer_name = 'catalog_embedding'
    """, (product["id"],)).fetchone()
    reader.execute("UPDATE outbox_jobs SET max_attempts = 2 WHERE id = %s", (job_id,))
    assert outbox.run_one(worker, subscriptions, "embedding-test")
    assert reader.execute(
        "SELECT status, available_at > now(), attempts FROM outbox_jobs WHERE id = %s", (job_id,)
    ).fetchone() == ("pending", True, 1)

    reader.execute("UPDATE outbox_jobs SET available_at = now() WHERE id = %s", (job_id,))
    assert outbox.run_one(worker, subscriptions, "embedding-test")
    assert reader.execute(
        "SELECT status, attempts FROM outbox_jobs WHERE id = %s", (job_id,)
    ).fetchone() == ("dead", 2)
    assert reader.execute(
        "SELECT embedding_status FROM catalog_products WHERE id = %s", (product["id"],)
    ).fetchone() == ("failed",)


def test_embedding_circuit_blocks_and_recovers(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(embedding_provider, "monotonic", lambda: now[0])
    provider = TestEmbedder(fail=True)
    circuit = CircuitEmbeddings(provider)
    for _ in range(3):
        with pytest.raises(EmbeddingUnavailable, match="fixture unavailable"):
            circuit.embed("beans")
    provider.fail = False
    with pytest.raises(EmbeddingUnavailable, match="circuit open"):
        circuit.embed("beans")
    now[0] = 31.0
    assert circuit.embed("beans") == fixture_vector()
    assert circuit.embed("beans") == fixture_vector()


@pytest.mark.parametrize("raw", [[0] * DIMENSIONS, [0] * (DIMENSIONS - 1), [float("inf")] * DIMENSIONS])
def test_invalid_embeddings_are_rejected(raw):
    with pytest.raises(EmbeddingUnavailable):
        encode_vector(raw)


def test_vector_candidates_use_exact_cosine_order_and_catalog_filters(browser, connect_as, category):
    _, supplier = register(browser)
    _, buyer = register(browser)
    db = connect_as()
    products = []
    for name, axis, model, quantity in (
        ("Nearest", 0, TestEmbedder.model_key, "20"),
        ("Next", 1, TestEmbedder.model_key, "20"),
        ("Wrong model", 0, "fixture:other", "20"),
        ("Too little stock", 0, TestEmbedder.model_key, "6"),
    ):
        item = create_product(browser, supplier, category, name=name, on_hand=quantity)
        assert item.status_code == 201
        product_id = item.json()["id"]
        products.append(UUID(product_id))
        db.execute("""
            UPDATE catalog_products SET embedding = %s::vector, embedding_model = %s, embedding_status = 'ready'
            WHERE id = %s
        """, (fixture_vector(axis), model, product_id))

    tenant = connect_as("app_tenant")
    with tenant.transaction():
        set_context(tenant, user_id=buyer.json()["user_id"], tenant_id=buyer.json()["tenant_id"])
        filters = dict(category_code=category, base_unit="kg", quantity=Decimal(10), model=TestEmbedder.model_key)
        assert service.has_ready_embeddings(tenant, **filters)
        assert not service.has_ready_embeddings(tenant, **(filters | {"model": "absent"}))
        result = service.nearest_products(tenant, embedding=fixture_vector(), limit=10, **filters)
    assert [row["id"] for row in result] == products[:2]


@pytest.mark.parametrize(("query", "prefix"), [(True, "task: search result | query: "), (False, "title: none | text: ")])
def test_gemini_request_with_stub(query, prefix):
    def respond(request):
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:embedContent"
        assert request.headers["x-goog-api-key"] == "fixture-key"
        assert json.loads(request.content) == {
            "model": "models/gemini-embedding-2", "content": {"parts": [{"text": prefix + "beans"}]},
            "outputDimensionality": 1536,
        }
        return httpx.Response(200, json={"embedding": {"values": [2] + [0] * 1535}})

    provider = GeminiEmbeddings("fixture-key", query=query, transport=httpx.MockTransport(respond))
    try:
        assert provider.embed("beans") == fixture_vector()
    finally:
        provider.close()


@pytest.fixture
def query_provider(monkeypatch):
    provider = TestEmbedder()
    monkeypatch.setattr("ventureos.main.configured_embeddings", lambda *, query: provider)
    return provider


def test_buyer_hybrid_and_fallback(query_provider, browser, connect_as, category):
    _, supplier = register(browser)
    _, buyer = register(browser)
    db = connect_as()
    provider = query_provider
    items = []
    for name, axis, stock in (
        ("Arabica beans", 1, 20), ("Arabica pending", None, 20), ("Espresso", 0, 20), ("Arabica low", 0, 6),
    ):
        response = create_product(browser, supplier, category, name=name, on_hand=str(stock))
        assert response.status_code == 201
        product_id = response.json()["id"]
        items.append(product_id)
        if axis is not None:
            db.execute("""
                UPDATE catalog_products SET embedding = %s::vector, embedding_model = %s, embedding_status = 'ready'
                WHERE id = %s
            """, (fixture_vector(axis), provider.model_key, product_id))

    def search(**params):
        return browser.get(SEARCH, headers=auth_header(buyer), params={
            "q": "arabica", "category_code": category, "quantity": 10, **params,
        }).json()

    result = search()
    assert result["mode"] == "hybrid"
    ids = [item["id"] for item in result["products"]]
    assert ids[0] == items[0]
    assert set(ids) == set(items[:3])
    assert search(limit=1)["products"] == result["products"][:1]
    assert search(q="  ")["mode"] == "trigram"
    provider.fail = True
    fallback = search()
    assert fallback["mode"] == "trigram"
    assert {item["id"] for item in fallback["products"]} == set(items[:2])


@pytest.mark.parametrize("response", [
    httpx.Response(503), httpx.Response(200, content=b"invalid"),
    httpx.Response(200, json={"embedding": {"values": [1]}}),
])
def test_gemini_failure_triggers_fallback_signal(response):
    transport = httpx.MockTransport(lambda request: response)
    provider = GeminiEmbeddings("fixture-key", query=True, transport=transport)
    try:
        with pytest.raises(EmbeddingUnavailable):
            provider.embed("beans")
    finally:
        provider.close()
