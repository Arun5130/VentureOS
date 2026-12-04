from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from time import sleep

from fastapi.testclient import TestClient
from redis import Redis
from uuid6 import uuid7

from conftest import mount_api
from test_auth_http import AUTH, PASSWORD, register, snapshot_cookies
from ventureos.identity.throttle import AUTH_LIMITS
from ventureos.main import create_app
from ventureos.platform.rate_limit import Bucket, Limit, RateLimited, RateLimiter


def test_login_budget_is_shared_and_case_insensitive(browser_settings):
    first_app = create_app(browser_settings)
    second_app = create_app(browser_settings)
    limits = {**AUTH_LIMITS, "login": Limit(4, 60), "login-account": Limit(2, 60)}
    first_app.state.auth_rate_limits = limits
    second_app.state.auth_rate_limits = limits

    def login(client, email, password, **headers):
        return client.post(f"{AUTH}/login", json={"email": email, "password": password}, headers=headers)

    with (
        TestClient(mount_api(first_app), base_url="https://testserver") as first,
        TestClient(mount_api(second_app), base_url="https://testserver") as second,
    ):
        email, _ = register(first)
        assert login(first, email, "wrong").status_code == 401
        assert login(second, email.upper(), "wrong", **{"X-Forwarded-For": "203.0.113.10"}).status_code == 401
        limited = login(first, email, PASSWORD)
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "RATE_LIMITED"
        assert limited.headers["cache-control"] == "no-store"
        assert 1 <= int(limited.headers["retry-after"]) <= 60
        assert login(second, f"{uuid7()}@example.com", PASSWORD).status_code == 401
        assert login(first, f"{uuid7()}@example.com", PASSWORD).status_code == 401
        spoofed = login(second, f"{uuid7()}@example.com", PASSWORD, **{"X-Forwarded-For": "203.0.113.11"})
        assert spoofed.status_code == 429

    with Redis.from_url(browser_settings.redis_url) as redis:
        keys = list(redis.scan_iter(f"{browser_settings.redis_namespace}:*"))
        assert keys
        assert all(email.encode() not in key for key in keys)


def test_redis_consumption_is_atomic_and_window_expires(browser_settings):
    limiter = RateLimiter(browser_settings.redis_url, browser_settings.jwt_secret, browser_settings.redis_namespace)
    bucket = Bucket("race", "test-account", Limit(3, 60))

    def consume(_):
        try:
            limiter.consume(bucket)
        except RateLimited:
            return False
        return True

    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            assert sum(executor.map(consume, range(24))) == 3

        short = Bucket("window", "test-account", Limit(1, 1))
        limiter.consume(short)
        try:
            limiter.consume(short)
        except RateLimited as error:
            assert error.retry_after == 1
        else:
            raise AssertionError("expected the window to be exhausted")
        sleep(1.05)
        limiter.consume(short)
    finally:
        limiter.close()


def test_readiness_and_redis_outage_leave_logout_available(browser, browser_settings, tmp_path, connect_as):
    ready = browser.get("/api/readyz")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "checks": {"postgres": "ready", "redis": "ready"}}
    _, signed_in = register(browser)
    assert signed_in.status_code == 201

    settings = replace(browser_settings, redis_url=f"unix://{tmp_path}/missing.sock")
    with TestClient(mount_api(create_app(settings)), base_url="https://testserver") as offline:
        assert offline.get("/api/healthz").status_code == 200
        unready = offline.get("/api/readyz")
        assert unready.status_code == 503
        assert unready.json()["checks"] == {"postgres": "ready", "redis": "unavailable"}

        email = f"{uuid7()}@example.com"
        signup = offline.post(f"{AUTH}/signup", json={"email": email, "password": PASSWORD, "display_name": "Cafe"})
        assert signup.status_code == 503
        assert signup.json()["error"]["code"] == "RATE_LIMIT_UNAVAILABLE"
        assert offline.post(f"{AUTH}/refresh", headers=snapshot_cookies(browser)).status_code == 503
        assert offline.post(f"{AUTH}/logout", headers=snapshot_cookies(browser)).status_code == 204

    auth = connect_as("app_auth")
    assert auth.execute("SELECT 1 FROM users WHERE email = %s", (email,)).fetchone() is None


def test_readiness_reports_postgres_outage(browser_settings, tmp_path):
    settings = replace(browser_settings, auth_dsn=f"host={tmp_path} dbname=ventureos_test user=app_auth")
    with TestClient(mount_api(create_app(settings)), base_url="https://testserver") as offline:
        assert offline.get("/api/healthz").status_code == 200
        unready = offline.get("/api/readyz")
        assert unready.status_code == 503
        assert unready.json()["checks"] == {"postgres": "unavailable", "redis": "ready"}
