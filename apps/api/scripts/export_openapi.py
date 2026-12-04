"""Emit the API contract without a database or Redis connection."""
import json

from ventureos.identity.http import AuthSettings
from ventureos.main import create_app

if __name__ == "__main__":
    settings = AuthSettings(auth_dsn="", tenant_dsn="", jwt_secret="openapi-generation-placeholder-secret", redis_url="redis://localhost")
    print(json.dumps(create_app(settings).openapi(), indent=2, sort_keys=True))
