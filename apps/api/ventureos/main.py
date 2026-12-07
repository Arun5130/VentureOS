"""VentureOS API application factory."""
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from ventureos.business import consumption_csv
from ventureos.business import service as inventory_service
from ventureos.copilot.intake import IntakeUnavailable
from ventureos.copilot.provider import configured_intake
from ventureos.copilot.tools import Refusal
from ventureos.copilot_http import COPILOT_LIMITS, router as copilot_router
from ventureos.embedding_provider import configured_embeddings
from ventureos.fairmatch import service as fairmatch_service
from ventureos.fairmatch_http import router as fairmatch_router
from ventureos.identity import links, sessions, verification
from ventureos.identity.http import AdminConnectionUnavailable, AuthSettings, CsrfRejected, InvalidLoginScope, router
from ventureos.identity.link_http import InvalidRecipient, admin_router, router as link_router
from ventureos.identity.service import AlreadyMember, EmailAlreadyRegistered, InviteUnavailable
from ventureos.identity.throttle import AUTH_LIMITS
from ventureos.identity.verification_http import router as verification_router
from ventureos.intelligence import service as intelligence_service
from ventureos.intelligence_http import router as intelligence_router
from ventureos.inventory_http import CsvContentTypeRequired, router as inventory_router
from ventureos.notifications_http import NotificationNotFound, router as notifications_router
from ventureos.platform import idempotency
from ventureos.platform.health import router as health_router
from ventureos.platform.http_observability import ObserveHttp, router as metrics_router
from ventureos.platform.metrics import ApiMetrics
from ventureos.platform.observability import configure_logging, trace_id
from ventureos.platform.rate_limit import RateLimited, RateLimiter, RateLimitUnavailable
from ventureos.procurement import service as procurement_service
from ventureos.procurement_http import router as procurement_router
from ventureos.supplier_http import router as supplier_router
from ventureos.suppliers import service as supplier_service


def create_app(settings: AuthSettings | None = None) -> FastAPI:
    if settings is None:
        configure_logging()
    settings = settings or AuthSettings(
        auth_dsn=os.environ["VENTUREOS_AUTH_DSN"],
        tenant_dsn=os.environ["VENTUREOS_TENANT_DSN"],
        jwt_secret=os.environ["VENTUREOS_JWT_SECRET"],
        admin_dsn=os.environ.get("VENTUREOS_ADMIN_DSN"),
        redis_url=os.environ["VENTUREOS_REDIS_URL"],
        redis_namespace=os.environ.get("VENTUREOS_REDIS_NAMESPACE", "ventureos:auth"),
    )
    limiter = RateLimiter(settings.redis_url, settings.jwt_secret, settings.redis_namespace)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        embeddings = configured_embeddings(query=True)
        _app.state.embeddings = embeddings
        try:
            _app.state.copilot_intake = configured_intake()
            try:
                yield
            finally:
                if _app.state.copilot_intake is not None:
                    _app.state.copilot_intake.close()
        finally:
            if embeddings is not None:
                embeddings.close()
            limiter.close()

    app = FastAPI(title="VentureOS", lifespan=lifespan)
    app.state.auth_settings = settings
    app.state.rate_limiter = limiter
    app.state.auth_rate_limits = AUTH_LIMITS
    app.state.copilot_rate_limits = COPILOT_LIMITS
    app.state.api_metrics = ApiMetrics()
    app.add_middleware(ObserveHttp, metrics=app.state.api_metrics)
    app.include_router(router)
    app.include_router(link_router)
    app.include_router(admin_router)
    app.include_router(verification_router)
    app.include_router(inventory_router)
    app.include_router(supplier_router)
    app.include_router(procurement_router)
    app.include_router(copilot_router)
    app.include_router(fairmatch_router)
    app.include_router(intelligence_router)
    app.include_router(notifications_router)
    app.include_router(health_router)
    app.include_router(metrics_router)
    errors = {
        RequestValidationError: (422, "INVALID_REQUEST", "Check the request fields."),
        InvalidLoginScope: (422, "INVALID_REQUEST", "Choose one login scope."),
        EmailAlreadyRegistered: (409, "EMAIL_ALREADY_REGISTERED", "This email address is already registered."),
        sessions.InvalidCredentials: (401, "INVALID_CREDENTIALS", "The email address or password is incorrect."),
        sessions.InvalidSession: (401, "INVALID_SESSION", "Sign in again."),
        sessions.RefreshReuse: (401, "INVALID_SESSION", "Sign in again."),
        sessions.MembershipRequired: (403, "TENANT_FORBIDDEN", "Access to the selected scope is unavailable."),
        CsrfRejected: (403, "CSRF_REJECTED", "The CSRF token is missing or invalid."),
        InvalidRecipient: (422, "INVALID_REQUEST", "Choose registration or sign-in to accept the invite."),
        AlreadyMember: (409, "ALREADY_MEMBER", "This account already belongs to the tenant."),
        InviteUnavailable: (410, "LINK_UNAVAILABLE", "This link is unavailable."),
        links.LinkUnavailable: (410, "LINK_UNAVAILABLE", "This link is unavailable."),
        links.VerificationRequired: (422, "VERIFICATION_REQUIRED", "Confirm identity through two distinct channels."),
        AdminConnectionUnavailable: (503, "ADMIN_UNAVAILABLE", "Platform administration is unavailable."),
        verification.VerificationNotFound: (404, "VERIFICATION_NOT_FOUND", "The verification request was not found."),
        verification.VerificationConflict: (409, "VERIFICATION_CONFLICT", "The verification request conflicts with its current state."),
        idempotency.IdempotencyInFlight: (409, "IDEMPOTENCY_IN_FLIGHT", "A request with this key is still running."),
        idempotency.IdempotencyMismatch: (409, "IDEMPOTENCY_MISMATCH", "This key was used with a different request."),
        RateLimited: (429, "RATE_LIMITED", "Too many requests. Try again after the indicated delay."),
        RateLimitUnavailable: (503, "RATE_LIMIT_UNAVAILABLE", "This operation is temporarily unavailable."),
        IntakeUnavailable: (503, "COPILOT_INTAKE_UNAVAILABLE",
                            "Copilot could not process your request. Try again or open the manual RFQ form."),
        inventory_service.ItemNotFound: (404, "ITEM_NOT_FOUND", "The item was not found."),
        inventory_service.InvalidSpecs: (422, "INVALID_ITEM_SPECS", "Use a valid category and its declared specifications."),
        inventory_service.InvalidQuantity: (422, "INVALID_QUANTITY", "Check the quantity, sign, unit, and precision."),
        inventory_service.ItemUnitLocked: (409, "ITEM_UNIT_LOCKED", "The base unit cannot change after a stock movement."),
        consumption_csv.InvalidCsv: (422, "INVALID_CSV", "Use a UTF-8 CSV with item_id, occurred_at, quantity, and unit columns."),
        consumption_csv.CsvTooLarge: (413, "CSV_TOO_LARGE", "A CSV can contain up to 2 MiB and 10,000 data rows."),
        CsvContentTypeRequired: (415, "CSV_CONTENT_TYPE_REQUIRED", "Send the CSV as text/csv."),
        supplier_service.SupplierProfileNotFound: (404, "SUPPLIER_PROFILE_NOT_FOUND", "The supplier profile was not found."),
        supplier_service.ProductNotFound: (404, "PRODUCT_NOT_FOUND", "The catalog product was not found."),
        supplier_service.InvalidCatalogQuantity: (422, "INVALID_CATALOG_QUANTITY", "Check the catalog quantities."),
        supplier_service.StockBelowReservation: (409, "STOCK_RESERVED", "Stock and units must preserve active reservations."),
        supplier_service.InvalidPriceTiers: (422, "INVALID_PRICE_TIERS", "Use valid prices and non-overlapping quantity ranges."),
        procurement_service.RfqNotFound: (404, "RFQ_NOT_FOUND", "The request was not found."),
        procurement_service.RfqClosed: (409, "RFQ_CLOSED", "The request no longer accepts changes."),
        procurement_service.InvalidRequestTerms: (422, "INVALID_RFQ_TERMS", "Check the needed-by date and supplier invitations."),
        procurement_service.QuoteNotFound: (404, "QUOTE_NOT_FOUND", "The quote was not found."),
        procurement_service.QuoteExists: (409, "QUOTE_EXISTS", "Revise the current quote."),
        procurement_service.QuoteSuperseded: (409, "QUOTE_SUPERSEDED", "Revise the current quote."),
        procurement_service.InvalidQuoteTerms: (422, "INVALID_QUOTE_TERMS", "Check the product, quantity, and dates."),
        procurement_service.QuoteExpired: (409, "QUOTE_EXPIRED", "The quote has expired."),
        procurement_service.QuoteIneligible: (409, "QUOTE_INELIGIBLE", "The quote no longer meets the request terms."),
        procurement_service.InsufficientStock: (409, "INSUFFICIENT_STOCK", "The supplier has insufficient available stock."),
        procurement_service.PurchaseOrderNotFound: (404, "PO_NOT_FOUND", "The purchase order was not found."),
        procurement_service.PurchaseOrderNotReceivable: (409, "PO_NOT_RECEIVABLE", "The purchase order cannot be received in its current state."),
        procurement_service.ReceiptItemMismatch: (409, "RECEIPT_ITEM_MISMATCH", "The selected buyer item no longer matches the order."),
        procurement_service.OrderHoldUnavailable: (409, "ORDER_HOLD_UNAVAILABLE", "The stock reservation is unavailable."),
        procurement_service.PurchaseOrderNotCancellable: (409, "PO_NOT_CANCELLABLE", "The purchase order cannot be cancelled in its current state."),
        procurement_service.PoolOrderBuyerCancellationForbidden: (403, "POOL_ORDER_CANCELLATION_FORBIDDEN",
                                                                 "Buyers cannot cancel pooled orders."),
        fairmatch_service.PoolNotFound: (404, "POOL_NOT_FOUND", "The pool was not found."),
        fairmatch_service.CommitmentNotFound: (404, "COMMITMENT_NOT_FOUND", "The commitment was not found."),
        fairmatch_service.CommitmentLocked: (409, "COMMITMENT_LOCKED", "Only open commitments can be withdrawn."),
        fairmatch_service.InvalidCommitment: (422, "INVALID_COMMITMENT", "Check the minimum quantity and delivery date."),
        fairmatch_service.NoPoolProposal: (409, "POOL_PROPOSAL_UNAVAILABLE", "This allocation is no longer available to review."),
        intelligence_service.ForecastNotFound: (404, "FORECAST_NOT_FOUND", "This item has no forecast yet."),
        intelligence_service.RecommendationNotFound: (404, "REORDER_NOT_FOUND", "The recommendation was not found."),
        intelligence_service.RecommendationClosed: (409, "REORDER_CLOSED", "The recommendation has already changed."),
        NotificationNotFound: (404, "NOTIFICATION_NOT_FOUND", "The notification was not found."),
        procurement_service.PurchaseOrderNotFlaggable: (409, "PO_NOT_FLAGGABLE", "The purchase order cannot be flagged in its current state."),
        procurement_service.PurchaseOrderNotResolvable: (409, "PO_NOT_RESOLVABLE", "The purchase order is no longer available for resolution."),
        procurement_service.CounterRecommendationUnavailable: (409, "COUNTER_RECOMMENDATION_UNAVAILABLE", "No counter-offer can be recommended for the current quote."),
        procurement_service.CounterRecommendationNotFound: (404, "COUNTER_RECOMMENDATION_NOT_FOUND", "The counter-offer recommendation was not found."),
        procurement_service.CounterRecommendationAlreadySent: (409, "COUNTER_RECOMMENDATION_ALREADY_SENT", "The counter-offer recommendation has already been sent."),
    }

    copilot_errors = {
        "TENANT_FORBIDDEN": errors[sessions.MembershipRequired],
        "ITEM_NOT_FOUND": errors[inventory_service.ItemNotFound],
        "INVALID_RFQ_TERMS": errors[procurement_service.InvalidRequestTerms],
        "APPROVAL_UNAVAILABLE": (404, "APPROVAL_UNAVAILABLE", "The approval was not found."),
        "MESSAGE_CURSOR_UNAVAILABLE": (404, "MESSAGE_CURSOR_UNAVAILABLE", "The message cursor is unavailable."),
        "SESSION_UNAVAILABLE": (404, "SESSION_UNAVAILABLE", "The session is unavailable."),
        "APPROVAL_USED": (409, "APPROVAL_USED", "The buyer has already decided this proposal."),
        "APPROVAL_EXPIRED": (410, "APPROVAL_EXPIRED", "The approval has expired."),
        "APPROVAL_MISMATCH": (409, "APPROVAL_MISMATCH", "Review the exact proposal before deciding."),
        "APPROVAL_STALE": (409, "APPROVAL_STALE", "The RFQ inputs changed. Request a new proposal."),
        "POOL_APPROVAL_STALE": (409, "POOL_APPROVAL_STALE", "The pool or selected item changed. Refresh the pool."),
        "APPROVAL_REQUIRED": (403, "APPROVAL_REQUIRED", "Buyer approval is required."),
        "COPILOT_TURN_IN_FLIGHT": (409, "COPILOT_TURN_IN_FLIGHT", "A Copilot turn is already in progress. Try again."),
        "COPILOT_BUDGET_EXHAUSTED": (409, "COPILOT_BUDGET_EXHAUSTED",
                                     "This Copilot session has reached its budget."),
        "TOOL_LIMIT": (409, "TOOL_LIMIT", "The turn reached its tool call limit."),
        "UNKNOWN_TOOL": (422, "UNKNOWN_TOOL", "This tool is unavailable."),
    }

    async def error_response(_request: Request, exc: Exception) -> JSONResponse:
        status_code, code, message = copilot_errors[exc.code] if isinstance(exc, Refusal) else errors[type(exc)]
        headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else {}
        details = {}
        if isinstance(exc, RateLimited):
            headers["Retry-After"] = str(exc.retry_after)
            details["retry_after"] = exc.retry_after
        return JSONResponse(
            {"error": {"code": code, "message": message, "details": details, "trace_id": trace_id.get()}},
            status_code=status_code,
            headers=headers,
        )

    app.add_exception_handler(Refusal, error_response)
    for error_class in errors:
        app.add_exception_handler(error_class, error_response)

    return app
