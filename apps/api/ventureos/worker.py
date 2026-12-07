"""Application wiring for notifications, catalog embeddings, and procurement."""
from functools import partial
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.business import service as inventory
from ventureos.embedding_provider import Embeddings, configured_embeddings
from ventureos.fairmatch import service as fairmatch
from ventureos.intelligence import service as intelligence
from ventureos.platform import outbox
from ventureos.platform.worker import SUBSCRIPTIONS, main as run_worker
from ventureos.procurement import service as procurement
from ventureos.suppliers import service


def _prepare_receipt_metrics(event: outbox.Event) -> outbox.Effect:
    buyer_id = event.tenant_id
    if buyer_id is None:
        raise ValueError("Missing receipt tenant")

    def save(conn: Connection) -> None:
        procurement.record_receipt_metrics(conn, event.id, event.aggregate_id, buyer_id)

    return save


def _prepare_cancellation_metrics(event: outbox.Event) -> outbox.Effect:
    tenant_id = event.tenant_id
    if tenant_id is None:
        raise ValueError("Missing cancellation tenant")

    def save(conn: Connection) -> None:
        procurement.record_cancellation_metrics(conn, event.id, event.aggregate_id, tenant_id)

    return save


def _prepare_non_delivery_metrics(event: outbox.Event) -> outbox.Effect:
    buyer_id = event.tenant_id
    if buyer_id is None:
        raise ValueError("Missing non-delivery tenant")

    def save(conn: Connection) -> None:
        procurement.record_non_delivery_metrics(conn, event.id, event.aggregate_id, buyer_id)

    return save


def _prepare_pool_notification(event: outbox.Event, *, kind: str) -> outbox.Effect:
    if event.tenant_id is None:
        raise ValueError("Missing pool buyer")

    def save(conn: Connection) -> None:
        buyers = conn.execute("""
            SELECT user_id FROM memberships WHERE tenant_id = %s AND role IN ('owner','buyer')
        """, (event.tenant_id,)).fetchall()
        with conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO notifications (id, tenant_id, user_id, kind, payload)
                VALUES (%s,%s,%s,%s,%s)
            """, [(uuid7(), event.tenant_id, user_id, kind, Jsonb(event.payload)) for user_id, in buyers])
    return save


def _prepare_flagged_notification(event: outbox.Event) -> outbox.Effect:
    def save(conn: Connection) -> None:
        if conn.execute("""
            SELECT 1 FROM purchase_orders WHERE id = %s AND buyer_tenant_id = %s AND status = 'flagged'
        """, (event.aggregate_id, event.tenant_id)).fetchone() is None:
            return
        admins = conn.execute("SELECT id FROM users WHERE is_platform_admin").fetchall()
        with conn.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO notifications (id, user_id, kind, payload)
                VALUES (%s,%s,'po.flagged',%s)
            """, [(uuid7(), user_id, Jsonb({"po_id": str(event.aggregate_id)})) for user_id, in admins])
    return save


def _prepare_forecast_invalidation(event: outbox.Event) -> outbox.Effect:
    tenant_id = event.tenant_id
    if tenant_id is None:
        raise ValueError("Missing movement tenant")
    movement_id = UUID(event.payload["movement_id"])

    def save(conn: Connection) -> None:
        recorded_at = inventory.planning_movement_recorded_at(conn, tenant_id, event.aggregate_id, movement_id)
        if recorded_at is not None:
            intelligence.invalidate(conn, tenant_id, event.aggregate_id, recorded_at)

    return save


def sweep_intelligence(conn: Connection) -> None:
    for tenant_id, item_id in intelligence.due_items(conn, inventory.planning_items(conn)):
        with conn.transaction():
            locked, = conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                                   (f"planning:{item_id}",)).fetchone()
            if not locked or not intelligence.due_items(conn, [(tenant_id, item_id)]):
                continue
            item = inventory.planning_item(conn, tenant_id, item_id)
            if item is None:
                continue
            known_at, = conn.execute("SELECT clock_timestamp()").fetchone()
            on_order, budget = procurement.reorder_context(conn, item)
            intelligence.refresh(conn, item, on_order=on_order, budget_unit_price=budget, known_at=known_at)


def sweep(conn: Connection) -> None:
    procurement.expire_due_rfqs(conn)
    procurement.advance_due_orders(conn)
    fairmatch.sweep(conn)
    sweep_intelligence(conn)


def subscriptions_for(embeddings: Embeddings | None) -> outbox.Subscriptions:
    subscriptions = {
        **SUBSCRIPTIONS,
        ("stock.movement_recorded", 1): {"forecast_invalidation": _prepare_forecast_invalidation},
        ("po.received", 1): {"receipt_metrics": _prepare_receipt_metrics},
        ("po.cancelled", 1): {"cancellation_metrics": _prepare_cancellation_metrics},
        ("po.expired", 1): {"non_delivery_metrics": _prepare_non_delivery_metrics},
        ("po.flagged", 1): {"admin_notification": _prepare_flagged_notification},
        **{
            (kind, 1): {"pool_buyer_notification": partial(_prepare_pool_notification, kind=kind)}
            for kind in ("pool.allocation_proposed", "pool.fallback", "pool.committed")
        },
    }
    if embeddings is None:
        return subscriptions

    def prepare(event: outbox.Event) -> outbox.Effect:
        text = event.payload.get("search_text")
        tenant_id = event.tenant_id
        if tenant_id is None or not isinstance(text, str) or not text.strip():
            raise ValueError("Invalid catalog embedding event")
        vector = embeddings.embed(text)

        def save(conn: Connection) -> None:
            service.store_embedding(
                conn, product_id=event.aggregate_id, tenant_id=tenant_id, revision=event.id,
                search_text=text, model=embeddings.model_key, vector=vector,
            )

        return save

    return {
        **subscriptions,
        ("catalog.product_created", 1): {"catalog_embedding": prepare},
        ("catalog.product_updated", 1): {"catalog_embedding": prepare},
    }


def main() -> None:
    embeddings = configured_embeddings(query=False)
    try:
        run_worker(subscriptions=subscriptions_for(embeddings), sweep=sweep)
    finally:
        if embeddings is not None:
            embeddings.close()


if __name__ == "__main__":
    main()
