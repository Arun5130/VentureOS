from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256

import jwt
from fastapi.testclient import TestClient
from uuid6 import uuid7

from ventureos.identity import http as identity_http
from ventureos.identity.http import CSRF_COOKIE, REFRESH_COOKIE
from ventureos.identity.service import Registration, signup

AUTH = "/api/auth"
PASSWORD = "integration test password"


def register(browser):
    email = f"{uuid7()}@example.com"
    response = browser.post(
        f"{AUTH}/signup",
        json={"email": email, "password": PASSWORD, "display_name": "HTTP Cafe", "can_supply": True},
    )
    assert response.status_code == 201
    return email, response


def auth_header(response):
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def csrf_header(browser):
    return {"X-CSRF-Token": browser.cookies[CSRF_COOKIE]}


def snapshot_cookies(browser):
    return {
        "Cookie": f"{REFRESH_COOKIE}={browser.cookies[REFRESH_COOKIE]}; {CSRF_COOKIE}={browser.cookies[CSRF_COOKIE]}",
        **csrf_header(browser),
    }


def test_http_signup_login_profile_and_logout(browser, connect_as):
    email, signup_response = register(browser)
    principal = signup_response.json()
    assert principal["role"] == "owner"
    assert principal["expires_in"] == 600
    assert signup_response.headers["cache-control"] == "no-store"
    refresh, csrf = [cookie.lower() for cookie in signup_response.headers.get_list("set-cookie")]
    assert "httponly" in refresh and "path=/api/auth" in refresh
    assert "httponly" not in csrf and "path=/" in csrf
    assert all("secure" in cookie and "samesite=strict" in cookie for cookie in (refresh, csrf))
    assert "refresh_token" not in principal

    auth = connect_as("app_auth")
    raw_token = browser.cookies[REFRESH_COOKIE]
    stored_token, = auth.execute(
        "SELECT token_hash FROM auth_refresh_tokens WHERE user_id = %s", (principal["user_id"],)
    ).fetchone()
    assert stored_token == sha256(raw_token.encode()).hexdigest()

    denied = browser.post(f"{AUTH}/login", json={"email": email, "password": "wrong"})
    assert denied.status_code == 401
    login = browser.post(f"{AUTH}/login", json={"email": email.upper(), "password": PASSWORD})
    assert login.status_code == 200
    me = browser.get(f"{AUTH}/me", headers=auth_header(login))
    assert me.json() == {
        "user_id": principal["user_id"],
        "tenant_id": principal["tenant_id"],
        "role": "owner",
        "memberships": [{"tenant_id": principal["tenant_id"], "role": "owner"}],
    }
    admin = connect_as("app_admin")
    assert admin.execute(
        "SELECT can_buy, can_supply FROM tenants WHERE id = %s", (principal["tenant_id"],)
    ).fetchone() == (True, True)

    assert browser.post(f"{AUTH}/logout").status_code == 403
    stale = snapshot_cookies(browser)
    logout = browser.post(f"{AUTH}/logout", headers=csrf_header(browser))
    assert logout.status_code == 204
    assert logout.content == b""
    assert REFRESH_COOKIE not in browser.cookies and CSRF_COOKIE not in browser.cookies
    assert browser.post(f"{AUTH}/refresh", headers=stale).status_code == 401


def test_tenant_switch_refresh_and_live_role_checks(browser, connect_as):
    email, registered = register(browser)
    first = registered.json()
    auth = connect_as("app_auth")
    admin = connect_as("app_admin")
    second = signup(auth, Registration(f"{uuid7()}@example.test", PASSWORD, "Other Cafe"))
    invitee = first["user_id"]
    admin.execute(
        "INSERT INTO memberships (id, tenant_id, user_id, role) VALUES (%s, %s, %s, 'buyer')",
        (uuid7(), second.tenant_id, invitee),
    )
    headers = {**auth_header(registered), **csrf_header(browser)}

    unknown_tenant = str(uuid7())
    forbidden = browser.post(f"{AUTH}/switch-tenant", json={"tenant_id": unknown_tenant}, headers=headers)
    assert forbidden.status_code == 403
    assert browser.post(
        f"{AUTH}/login", json={"email": email, "password": PASSWORD, "tenant_id": unknown_tenant}
    ).status_code == 403

    no_csrf = browser.post(
        f"{AUTH}/switch-tenant", json={"tenant_id": str(second.tenant_id)}, headers=auth_header(registered)
    )
    assert no_csrf.status_code == 403
    switched = browser.post(f"{AUTH}/switch-tenant", json={"tenant_id": str(second.tenant_id)}, headers=headers)
    assert switched.status_code == 200
    assert switched.json()["tenant_id"] == str(second.tenant_id)
    assert switched.json()["role"] == "buyer"

    admin.execute(
        "UPDATE memberships SET role = 'owner' WHERE user_id = %s AND tenant_id = %s",
        (invitee, second.tenant_id),
    )
    profile = browser.get(f"{AUTH}/me", headers=auth_header(switched))
    assert profile.json()["role"] == "owner"
    assert {item["tenant_id"] for item in profile.json()["memberships"]} == {
        first["tenant_id"], str(second.tenant_id),
    }

    refresh = browser.post(f"{AUTH}/refresh", headers=csrf_header(browser))
    assert refresh.status_code == 200
    assert refresh.json()["tenant_id"] == str(second.tenant_id)
    assert refresh.json()["role"] == "owner"

    admin.execute(
        "DELETE FROM memberships WHERE user_id = %s AND tenant_id = %s", (invitee, second.tenant_id)
    )
    assert browser.get(f"{AUTH}/me", headers=auth_header(refresh)).status_code == 403
    assert browser.post(f"{AUTH}/refresh", headers=csrf_header(browser)).status_code == 403


def test_refresh_replay_revokes_family(browser, connect_as):
    _, registered = register(browser)
    original = snapshot_cookies(browser)
    csrf = browser.post(f"{AUTH}/refresh", headers={"X-CSRF-Token": "mismatch"})
    assert csrf.status_code == 403
    assert csrf.json()["error"]["code"] == "CSRF_REJECTED"
    assert browser.post(f"{AUTH}/refresh").status_code == 403

    refresh = browser.post(f"{AUTH}/refresh", headers=csrf_header(browser))
    assert refresh.status_code == 200
    assert browser.cookies[REFRESH_COOKIE] not in original["Cookie"]

    replay = browser.post(f"{AUTH}/refresh", headers=original)
    assert replay.status_code == 401
    assert browser.post(f"{AUTH}/refresh", headers=csrf_header(browser)).status_code == 401

    auth = connect_as("app_auth")
    count, active, expiries = auth.execute(
        """
        SELECT count(*), count(*) FILTER (WHERE revoked_at IS NULL), count(DISTINCT expires_at)
        FROM auth_refresh_tokens WHERE user_id = %s
        """,
        (registered.json()["user_id"],),
    ).fetchone()
    assert (count, active, expiries) == (2, 0, 1)


def test_concurrent_refresh_cannot_leave_an_active_replacement(browser, browser_app):
    register(browser)
    captured = snapshot_cookies(browser)

    def refresh():
        with closing(TestClient(browser_app, base_url="https://testserver")) as client:
            return client.post(f"{AUTH}/refresh", headers=captured)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(refresh)
        second = executor.submit(refresh)
        results = [first.result(), second.result()]
    assert sorted(response.status_code for response in results) == [200, 401]
    winner = next(response for response in results if response.status_code == 200)
    fresh_token, csrf = winner.cookies[REFRESH_COOKIE], winner.cookies[CSRF_COOKIE]
    assert browser.post(
        f"{AUTH}/refresh",
        headers={"Cookie": f"{REFRESH_COOKIE}={fresh_token}; {CSRF_COOKIE}={csrf}", "X-CSRF-Token": csrf},
    ).status_code == 401


def test_tenantless_admin_refresh_rechecks_platform_privilege(browser, connect_as):
    email, registered = register(browser)
    user_id = registered.json()["user_id"]
    login = {"email": email, "password": PASSWORD, "platform_admin": True}
    assert browser.post(f"{AUTH}/login", json=login).status_code == 403

    auth = connect_as("app_auth")
    auth.execute("UPDATE users SET is_platform_admin = true WHERE id = %s", (user_id,))
    admin = browser.post(f"{AUTH}/login", json=login)
    assert admin.status_code == 200
    assert admin.json()["tenant_id"] is None
    assert admin.json()["role"] == "platform_admin"
    assert browser.get(f"{AUTH}/me", headers=auth_header(admin)).status_code == 200
    assert browser.post(f"{AUTH}/refresh", headers=csrf_header(browser)).status_code == 200

    auth.execute("UPDATE users SET is_platform_admin = false WHERE id = %s", (user_id,))
    assert browser.get(f"{AUTH}/me", headers=auth_header(admin)).status_code == 403
    assert browser.post(f"{AUTH}/refresh", headers=csrf_header(browser)).status_code == 403


def test_auth_error_body_omits_submitted_password(browser):
    invalid = browser.post(
        f"{AUTH}/signup", json={"email": "invalid", "password": "sensitive value", "display_name": "Cafe"}
    )
    assert invalid.status_code == 422
    assert "sensitive value" not in invalid.text
    assert invalid.json()["error"]["code"] == "INVALID_REQUEST"


def test_switch_requires_matching_bearer_and_refresh_account(browser):
    _, first = register(browser)
    _, second = register(browser)
    response = browser.post(
        f"{AUTH}/switch-tenant",
        json={"tenant_id": first.json()["tenant_id"]},
        headers={**auth_header(first), **csrf_header(browser)},
    )
    assert response.status_code == 401
    refresh = browser.post(f"{AUTH}/refresh", headers=csrf_header(browser))
    assert refresh.json()["user_id"] == second.json()["user_id"]


def test_access_token_issued_at_skew_preserves_validity_boundaries(browser, browser_settings, monkeypatch):
    _, registered = register(browser)
    token = registered.json()["access_token"]
    claims = jwt.decode(token, browser_settings.jwt_secret, algorithms=["HS256"], audience=identity_http.AUDIENCE,
                        options={"verify_iat": False})
    issued = claims["iat"]

    # Put the verifier exactly thirty seconds behind the real signup issuer.
    class VerifierClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(issued - 30, tz=tz or UTC)

    monkeypatch.setattr(identity_http, "datetime", VerifierClock)
    monkeypatch.setattr(jwt.api_jwt, "datetime", VerifierClock)
    assert browser.get(f"{AUTH}/me", headers=auth_header(registered)).status_code == 200
    for changes in ({"iat": issued + 1}, {"iat": "invalid"}, {"iat": True},
                    {"iat": issued - 60, "exp": issued - 30}, {"nbf": issued - 29}):
        invalid = jwt.encode(claims | changes, browser_settings.jwt_secret, algorithm="HS256")
        response = browser.get(f"{AUTH}/me", headers={"Authorization": f"Bearer {invalid}"})
        assert response.status_code == 401, changes
