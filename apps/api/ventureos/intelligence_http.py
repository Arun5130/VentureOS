"""Buyer endpoints for forecasts and advisory reorder recommendations."""
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, JsonValue

from ventureos.identity.http import ActivePrincipal, TenantDB
from ventureos.intelligence import service
from ventureos.procurement_http import IdempotencyKey, _mutate, _tenant


router = APIRouter(tags=["intelligence"])


class ForecastWeek(BaseModel):
    week_start: date
    quantity: Decimal


class DemandForecast(BaseModel):
    id: UUID
    item_id: UUID
    horizon_weeks: Literal[4]
    model_kind: Literal["xgboost", "moving_average", "seasonal_naive"]
    model_version: str
    low_confidence: bool
    history_weeks: int
    predictions: list[ForecastWeek]
    baseline_metrics: dict[str, JsonValue]
    data_cutoff: datetime


class ReorderRecommendation(BaseModel):
    id: UUID
    item_id: UUID
    item_name: str
    base_unit: Literal["kg", "L", "unit"]
    forecast_id: UUID
    recommended_qty: Decimal
    reorder_point: Decimal
    safety_stock: Decimal
    lead_time_days: int
    moq: Decimal
    evidence: dict[str, JsonValue]
    status: Literal["pending"]
    created_at: datetime


class ReorderDismissed(BaseModel):
    id: UUID
    status: Literal["dismissed"]


@router.get("/items/{item_id}/forecast", response_model=DemandForecast)
def get_forecast(item_id: UUID, actor: ActivePrincipal, conn: TenantDB):
    with _tenant(conn, actor, supply=False) as tenant:
        return service.get_forecast(conn, tenant, item_id)


@router.get("/reorder-recommendations", response_model=list[ReorderRecommendation])
def list_recommendations(
    actor: ActivePrincipal, conn: TenantDB, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    with _tenant(conn, actor, supply=False) as tenant:
        return service.list_recommendations(conn, tenant, limit=limit, offset=offset)


@router.post("/reorder-recommendations/{recommendation_id}/dismiss", response_model=ReorderDismissed)
def dismiss(recommendation_id: UUID, actor: ActivePrincipal, conn: TenantDB, key: IdempotencyKey):
    return _mutate(
        conn, actor, key, supply=False, endpoint=f"POST /reorder-recommendations/{recommendation_id}/dismiss",
        body={}, status=200, action="reorder.dismissed", entity="reorder_recommendation", response_model=ReorderDismissed,
        operation=lambda tenant: service.dismiss(conn, tenant, recommendation_id),
    )
