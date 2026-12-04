"""Application wiring for notifications, catalog embeddings, and procurement."""
from psycopg import Connection

from ventureos.embedding_provider import Embeddings, configured_embeddings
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


def _sweep_procurement(conn: Connection) -> None:
    procurement.expire_due_rfqs(conn)
    procurement.advance_due_orders(conn)


def subscriptions_for(embeddings: Embeddings | None) -> outbox.Subscriptions:
    subscriptions = {
        **SUBSCRIPTIONS,
        ("po.received", 1): {"receipt_metrics": _prepare_receipt_metrics},
        ("po.cancelled", 1): {"cancellation_metrics": _prepare_cancellation_metrics},
        ("po.expired", 1): {"non_delivery_metrics": _prepare_non_delivery_metrics},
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
        run_worker(subscriptions=subscriptions_for(embeddings), sweep=_sweep_procurement)
    finally:
        if embeddings is not None:
            embeddings.close()


if __name__ == "__main__":
    main()
