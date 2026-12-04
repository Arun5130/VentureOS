"""Trace and measure complete ASGI HTTP requests."""
import logging
from time import perf_counter

from fastapi import APIRouter, Request
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from uuid6 import uuid7

from ventureos.platform.metrics import ApiMetrics
from ventureos.platform.observability import log_event, parse_trace_id, trace_id

logger = logging.getLogger(__name__)
router = APIRouter(tags=["operations"])
_HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}


@router.get("/metrics", include_in_schema=False)
def metrics(request: Request) -> Response:
    return Response(generate_latest(request.app.state.api_metrics.registry), media_type=CONTENT_TYPE_LATEST)


class ObserveHttp:
    def __init__(self, app: ASGIApp, metrics: ApiMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        current_trace = parse_trace_id(Headers(scope=scope).get("x-trace-id")) or str(uuid7())
        context = trace_id.set(current_trace)
        started_at = perf_counter()
        status = 500
        started = False
        failure = None

        async def send_traced(message: Message) -> None:
            nonlocal status, started
            if message["type"] == "http.response.start":
                started = True
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Trace-Id"] = current_trace
                root = scope.get("root_path", "")
                if scope["path"].startswith((f"{root}/auth/", f"{root}/admin/")):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_traced)
        except Exception as exc:
            failure = type(exc).__name__
            if started:
                raise RuntimeError("HTTP response interrupted") from None
            response = JSONResponse({
                "error": {
                    "code": "INTERNAL_ERROR", "message": "The request could not be completed.",
                    "details": {}, "trace_id": current_trace,
                }
            }, status_code=500)
            await response(scope, receive, send_traced)
        finally:
            trace_id.reset(context)
            route = getattr(scope.get("route"), "path", "<unmatched>")
            if route != "/metrics":
                elapsed = perf_counter() - started_at
                method = scope["method"] if scope["method"] in _HTTP_METHODS else "OTHER"
                self.metrics.observe(method, route, status, elapsed)
                log_event(
                    logger, "http.request", level=logging.ERROR if status >= 500 else logging.INFO,
                    trace_id=current_trace, method=method, route=route, status=status,
                    duration_ms=round(elapsed * 1000, 3), **({"exception_type": failure} if failure else {}),
                )
