"""Store dated forecasts and maintain the buyer's current advisory reorder recommendations."""
from datetime import datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import logging
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from uuid6 import uuid7

from ventureos.business import service as inventory
from ventureos.intelligence.forecasting import HORIZON, MIN_HISTORY, Week, moving_average, week_start, weekly_history
from ventureos.intelligence.model_gate import BACKTEST, MOVING_AVERAGE_VERSION, XGBOOST_VERSION
from ventureos.intelligence.reorder import Suggestion, recommend
from ventureos.suppliers import service as catalog


_REFRESH_INTERVAL = timedelta(minutes=10)
_HISTORY_WEEKS = 104
logger = logging.getLogger(__name__)


class ForecastNotFound(Exception):
    pass


class RecommendationNotFound(Exception):
    pass


class RecommendationClosed(Exception):
    pass


def due_items(conn: Connection, candidates: list[tuple[UUID, UUID]], *, limit: int = 25) -> list[tuple[UUID, UUID]]:
    if not candidates:
        return []
    ids = [item_id for _, item_id in candidates]
    return conn.execute("""
        SELECT candidates.tenant_id, candidates.item_id
        FROM unnest(%s::uuid[], %s::uuid[]) AS candidates(tenant_id, item_id)
        LEFT JOIN LATERAL (
            SELECT refreshed_at FROM forecasts
            WHERE tenant_id = candidates.tenant_id AND item_id = candidates.item_id
            ORDER BY data_cutoff DESC LIMIT 1
        ) latest ON true
        WHERE latest.refreshed_at IS NULL OR latest.refreshed_at <= statement_timestamp() - %s
        ORDER BY latest.refreshed_at NULLS FIRST, candidates.item_id LIMIT %s
    """, ([tenant_id for tenant_id, _ in candidates], ids, _REFRESH_INTERVAL, limit)).fetchall()


def invalidate(conn: Connection, tenant_id: UUID, item_id: UUID, recorded_at: datetime) -> None:
    conn.execute("""
        UPDATE forecasts SET refreshed_at = '1970-01-01'
        WHERE tenant_id = %s AND item_id = %s AND refreshed_at > '1970-01-01' AND refreshed_at < %s
          AND data_cutoff = (SELECT max(data_cutoff) FROM forecasts WHERE tenant_id = %s AND item_id = %s)
    """, (tenant_id, item_id, recorded_at, tenant_id, item_id))


def _forecast_source(history: list[Week], observed_weeks: int, cutoff: datetime) -> str:
    values = [(week.start.isoformat(), str(week.quantity)) for week in history]
    data = (values, observed_weeks, cutoff.isoformat(), XGBOOST_VERSION, MOVING_AVERAGE_VERSION)
    return sha256(json.dumps(data).encode()).hexdigest()


def refresh(
    conn: Connection, item: dict, *, on_order: Decimal, budget_unit_price: Decimal | None, known_at: datetime,
) -> None:
    tz = ZoneInfo(item["timezone"])
    local_day = known_at.astimezone(tz).date()
    first_week = week_start(local_day)
    cutoff = datetime.combine(first_week, time.min, tz)
    start = datetime.combine(first_week - timedelta(weeks=_HISTORY_WEEKS), time.min, tz)
    demand = inventory.weekly_consumption(
        conn, item["tenant_id"], item["id"], item["timezone"], start=start, cutoff=cutoff, known_at=known_at,
    )
    history = weekly_history(demand, first_week, max_weeks=_HISTORY_WEEKS)
    low_confidence = len(demand) < MIN_HISTORY or max(demand, default=start.date()) < first_week - timedelta(weeks=MIN_HISTORY)
    xgboost = None
    if not low_confidence and BACKTEST["selected"] == "xgboost":
        try:
            from ventureos.intelligence import xgboost_model
        except Exception:
            # Native library initialization also raises errors other than ImportError.
            low_confidence = True
        else:
            xgboost = xgboost_model
    model_kind, model_version = ("xgboost", XGBOOST_VERSION) if xgboost else ("moving_average", MOVING_AVERAGE_VERSION)

    input_hash = _forecast_source(history, len(demand), cutoff)
    with conn.cursor(row_factory=dict_row) as cursor:
        previous = cursor.execute("""
            SELECT id, predictions, low_confidence, model_version, baseline_metrics, input_hash
            FROM forecasts WHERE tenant_id = %s AND item_id = %s AND data_cutoff = %s
        """, (item["tenant_id"], item["id"], cutoff)).fetchone()

    changed = (previous is None or previous["input_hash"] != input_hash or previous["model_version"] != model_version
               or previous["low_confidence"] != low_confidence or previous["baseline_metrics"] != BACKTEST)
    if changed:
        forecast = None
        if xgboost is not None:
            try:
                forecast = xgboost.xgboost_forecast(history)
            except (xgboost.XGBoostError, OSError) as error:
                logger.warning("Forecast fell back to moving average after %s for item %s", type(error).__name__, item["id"])
                model_kind, model_version, low_confidence = "moving_average", MOVING_AVERAGE_VERSION, True
        if forecast is None:
            forecast = moving_average(history)
        predictions = [
            {"week_start": (first_week + timedelta(weeks=index)).isoformat(), "quantity": str(forecast[index])}
            for index in range(HORIZON)
        ]
        forecast_id, = conn.execute("""
            INSERT INTO forecasts (id, tenant_id, item_id, model_kind, model_version, low_confidence,
                history_weeks, predictions, baseline_metrics, data_cutoff, input_hash, refreshed_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (tenant_id, item_id, data_cutoff) DO UPDATE SET
                model_kind = excluded.model_kind, model_version = excluded.model_version,
                low_confidence = excluded.low_confidence, history_weeks = excluded.history_weeks,
                predictions = excluded.predictions, baseline_metrics = excluded.baseline_metrics,
                input_hash = excluded.input_hash, refreshed_at = excluded.refreshed_at
            RETURNING id
        """, (uuid7(), item["tenant_id"], item["id"], model_kind, model_version, low_confidence, len(history),
              Jsonb(predictions), Jsonb(BACKTEST), cutoff, input_hash, known_at)).fetchone()
    else:
        forecast_id = previous["id"]
        forecast = [Decimal(row["quantity"]) for row in previous["predictions"]]
        conn.execute("UPDATE forecasts SET refreshed_at = %s WHERE id = %s", (known_at, forecast_id))

    products = catalog.reorder_products(conn, item) if any(forecast) else []
    suggestion = recommend(history, forecast, on_hand=item["quantity"], on_order=on_order,
                           budget_unit_price=budget_unit_price, products=products, elapsed_days=(local_day - first_week).days)
    _save_recommendation(conn, item, forecast_id, suggestion)


def _buying_terms(recommendation: dict) -> tuple:
    evidence = recommendation["evidence"]
    return (
        recommendation["recommended_qty"], recommendation["lead_time_days"],
        evidence["supplier_tenant_id"], evidence["product_id"],
        Decimal(evidence["unit_price"]), Decimal(evidence["gst_rate"]),
    )


def _save_recommendation(conn: Connection, item: dict, forecast_id: UUID, suggestion: Suggestion | None) -> None:
    tenant_id, item_id = item["tenant_id"], item["id"]
    with conn.cursor(row_factory=dict_row) as cursor:
        last = cursor.execute("""
            SELECT status, fingerprint, recommended_qty, lead_time_days, evidence FROM reorder_recommendations
            WHERE tenant_id = %s AND item_id = %s
            ORDER BY (status = 'pending') DESC, created_at DESC, id DESC LIMIT 1
        """, (tenant_id, item_id)).fetchone()
    if suggestion:
        fingerprint = sha256(json.dumps(suggestion, default=str, sort_keys=True).encode()).hexdigest()
        if last:
            if last["status"] == "pending" and last["fingerprint"] == fingerprint:
                return
            if last["status"] == "dismissed" and _buying_terms(last) == _buying_terms(suggestion):
                return
    if last and last["status"] == "pending":
        conn.execute("""
            UPDATE reorder_recommendations SET status = 'superseded', decided_at = clock_timestamp()
            WHERE tenant_id = %s AND item_id = %s AND status = 'pending'
        """, (tenant_id, item_id))
    if suggestion:
        conn.execute("""
            INSERT INTO reorder_recommendations (id, tenant_id, item_id, forecast_id, recommended_qty,
                reorder_point, safety_stock, lead_time_days, moq, evidence, fingerprint)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (uuid7(), tenant_id, item_id, forecast_id, suggestion["recommended_qty"], suggestion["reorder_point"],
              suggestion["safety_stock"], suggestion["lead_time_days"], suggestion["moq"], Jsonb(suggestion["evidence"]),
              fingerprint))


def get_forecast(conn: Connection, tenant_id: UUID, item_id: UUID) -> dict:
    item = inventory.get_item(conn, item_id)
    if item["tenant_id"] != tenant_id:
        raise inventory.ItemNotFound
    with conn.cursor(row_factory=dict_row) as cursor:
        result = cursor.execute("""
            SELECT * FROM forecasts WHERE tenant_id = %s AND item_id = %s ORDER BY data_cutoff DESC LIMIT 1
        """, (tenant_id, item_id)).fetchone()
    if result is None:
        raise ForecastNotFound
    return result


def list_recommendations(conn: Connection, tenant_id: UUID, *, limit: int, offset: int) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("""
            SELECT r.*, i.name AS item_name, i.base_unit
            FROM reorder_recommendations r JOIN items i ON i.id = r.item_id AND i.tenant_id = r.tenant_id
            WHERE r.tenant_id = %s AND r.status = 'pending' AND i.archived_at IS NULL
            ORDER BY r.created_at DESC, r.id DESC LIMIT %s OFFSET %s
        """, (tenant_id, limit, offset)).fetchall()


def dismiss(conn: Connection, tenant_id: UUID, recommendation_id: UUID) -> dict:
    row = conn.execute("""
        SELECT r.item_id FROM reorder_recommendations r JOIN items i ON i.id = r.item_id AND i.tenant_id = r.tenant_id
        WHERE r.tenant_id = %s AND r.id = %s AND i.archived_at IS NULL
    """, (tenant_id, recommendation_id)).fetchone()
    if row is None:
        raise RecommendationNotFound
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"planning:{row[0]}",))
    result = conn.execute("""
        UPDATE reorder_recommendations SET status = 'dismissed', decided_at = statement_timestamp()
        WHERE tenant_id = %s AND id = %s AND status = 'pending' RETURNING id
    """, (tenant_id, recommendation_id)).fetchone()
    if result is None:
        raise RecommendationClosed
    return {"id": result[0], "status": "dismissed"}
