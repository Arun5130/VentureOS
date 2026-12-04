"""Process liveness and dependency readiness."""
import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["operations"])


@router.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _postgres_ready(dsn: str, role: str) -> bool:
    try:
        with psycopg.connect(dsn, connect_timeout=2, autocommit=True) as conn:
            return conn.info.user == role and conn.execute("SELECT 1").fetchone() == (1,)
    except psycopg.Error:
        return False


@router.get("/readyz")
def readiness(request: Request) -> JSONResponse:
    settings = request.app.state.auth_settings
    connections = [(settings.auth_dsn, "app_auth"), (settings.tenant_dsn, "app_tenant")]
    if settings.admin_dsn is not None:
        connections.append((settings.admin_dsn, "app_admin"))
    postgres = all(_postgres_ready(dsn, role) for dsn, role in connections)
    redis = request.app.state.rate_limiter.ready()
    ready = postgres and redis
    return JSONResponse(
        {
            "status": "ready" if ready else "not_ready",
            "checks": {
                "postgres": "ready" if postgres else "unavailable",
                "redis": "ready" if redis else "unavailable",
            },
        },
        status_code=200 if ready else 503,
        headers={"Cache-Control": "no-store"},
    )
