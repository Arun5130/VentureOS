import os
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import make_url
from uuid6 import uuid7

from ventureos.identity.http import AuthSettings
from ventureos.main import create_app


@pytest.fixture
def connect_as() -> Callable:
    url = make_url(os.environ["DATABASE_URL"])
    with ExitStack() as stack:
        def connect(role: str | None = None):
            kwargs = url.translate_connect_args(username="user", database="dbname")
            kwargs.update(url.query)
            if role is not None:
                kwargs.update(user=role, password=os.environ["TEST_ROLE_PASSWORD"])
            return stack.enter_context(psycopg.connect(**kwargs, autocommit=True))

        yield connect


def set_context(conn, *, user_id, tenant_id=None):
    conn.execute(
        "SELECT set_config('app.user_id', %s, true), set_config('app.tenant_id', %s, true)",
        (str(user_id), str(tenant_id) if tenant_id else ""),
    )


@pytest.fixture
def role_dsn(connect_as):
    def role_dsn(role):
        return make_conninfo(connect_as(role).info.dsn, password=os.environ["TEST_ROLE_PASSWORD"])
    return role_dsn


@pytest.fixture
def browser_settings(role_dsn):
    return AuthSettings(
        auth_dsn=role_dsn("app_auth"),
        tenant_dsn=role_dsn("app_tenant"),
        admin_dsn=role_dsn("app_admin"),
        jwt_secret="test-only signing secret with more than 32 bytes",
        redis_url=os.environ["TEST_REDIS_URL"],
        redis_namespace=f"ventureos:test:{uuid7()}",
    )


def mount_api(api):
    @asynccontextmanager
    async def lifespan(_app):
        async with api.router.lifespan_context(api):
            yield

    app = FastAPI(lifespan=lifespan)
    app.mount("/api", api)
    return app


@pytest.fixture
def api_app(browser_settings):
    return create_app(browser_settings)


@pytest.fixture
def browser_app(api_app):
    return mount_api(api_app)


@pytest.fixture
def browser(browser_app):
    with TestClient(browser_app, base_url="https://testserver") as client:
        yield client
