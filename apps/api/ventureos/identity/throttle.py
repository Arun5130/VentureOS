"""Abuse budgets for the identity endpoints."""
from fastapi import Request

from ventureos.platform.rate_limit import Bucket, Limit

AUTH_LIMITS = {
    "signup": Limit(10, 60),
    "login": Limit(40, 60),
    "login-account": Limit(10, 60),
    "refresh": Limit(120, 60),
    "session": Limit(60, 60),
    "password": Limit(10, 60),
    "recovery-issue": Limit(20, 60),
    "link-consume": Limit(30, 60),
    "invite": Limit(30, 60),
}


def check(request: Request, action: str, *, email: str | None = None) -> None:
    host = request.client.host if request.client is not None else "unknown"
    limits = request.app.state.auth_rate_limits
    buckets = [Bucket(action, host, limits[action])]
    if email is not None:
        buckets.append(Bucket("login-account", email.casefold(), limits["login-account"]))
    request.app.state.rate_limiter.consume(*buckets)


def client_limit(action: str):
    def dependency(request: Request) -> None:
        check(request, action)

    return dependency
