from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from uuid6 import uuid7

from test_auth_http import AUTH, PASSWORD, auth_header, csrf_header, register

NEW_PASSWORD = "password issued through recovery"


def issue_invite(browser, owner, role="buyer"):
    response = browser.post(f"{AUTH}/invite-links", headers=auth_header(owner), json={"role": role})
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def join_existing(browser, token, account):
    return browser.post(
        f"{AUTH}/links/consume", headers=auth_header(account), json={"kind": "invite", "token": token},
    )


def apply_reset(browser, token):
    return browser.post(
        f"{AUTH}/links/consume", json={"kind": "reset", "token": token, "new_password": NEW_PASSWORD},
    )


def signup_via_invite(browser, token):
    email = f"{uuid7()}@example.com"
    response = browser.post(
        f"{AUTH}/links/consume",
        json={
            "kind": "invite", "token": token,
            "registration": {"email": email, "password": PASSWORD, "display_name": "Invited buyer"},
        },
    )
    return email, response


def test_issue_revoke_and_consume_invite(browser, connect_as):
    _, owner = register(browser)
    _, other_owner = register(browser)
    invitation = issue_invite(browser, owner, "supplier")
    expires_at = datetime.fromisoformat(invitation["expires_at"])
    assert 6.99 < (expires_at - datetime.now(UTC)).total_seconds() / 86400 <= 7

    revoke_url = f"{AUTH}/invite-links/{invitation['id']}"
    assert browser.delete(revoke_url, headers=auth_header(other_owner)).status_code == 410
    joined = join_existing(browser, invitation["token"], other_owner)
    assert joined.status_code == 200
    assert joined.json()["tenant_id"] == owner.json()["tenant_id"]
    assert joined.json()["user_id"] == other_owner.json()["user_id"]
    assert joined.json()["role"] == "supplier"
    assert join_existing(browser, invitation["token"], other_owner).status_code == 410

    second = issue_invite(browser, owner)
    assert browser.delete(f"{AUTH}/invite-links/{second['id']}", headers=auth_header(owner)).status_code == 204
    _, denied = signup_via_invite(browser, second["token"])
    assert denied.status_code == 410

    third = issue_invite(browser, owner)
    email, registered = signup_via_invite(browser, third["token"])
    assert registered.status_code == 200
    buyer = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD})
    assert buyer.json()["role"] == "buyer"
    assert browser.post(f"{AUTH}/invite-links", headers=auth_header(buyer), json={"role": "owner"}).status_code == 403

    expired = issue_invite(browser, owner)
    auth = connect_as("app_auth")
    auth.execute("UPDATE auth_links SET expires_at = clock_timestamp() - interval '1 minute' WHERE id = %s", (expired["id"],))
    _, denied = signup_via_invite(browser, expired["token"])
    assert denied.status_code == 410
    audit = connect_as("app_admin")
    assert audit.execute(
        "SELECT action FROM audit_log WHERE entity_id = %s ORDER BY action", (second["id"],)
    ).fetchall() == [("auth.invite.issue",), ("auth.invite.revoke",)]


def test_owner_reset_single_use_and_session_revocation(browser):
    _, owner = register(browser)
    invite = issue_invite(browser, owner)
    email, joined = signup_via_invite(browser, invite["token"])
    assert joined.status_code == 200
    old_login = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD})
    reset = browser.post(
        f"{AUTH}/reset-links", headers=auth_header(owner), json={"user_id": joined.json()["user_id"]},
    )
    assert reset.status_code == 201
    expires = datetime.fromisoformat(reset.json()["expires_at"])
    assert 23.99 < (expires - datetime.now(UTC)).total_seconds() / 3600 <= 24

    outstanding = browser.post(
        f"{AUTH}/reset-links", headers=auth_header(owner), json={"user_id": joined.json()["user_id"]},
    )
    assert outstanding.status_code == 201

    raw = reset.json()["token"]
    assert apply_reset(browser, raw).status_code == 204
    assert apply_reset(browser, raw).status_code == 410
    assert apply_reset(browser, outstanding.json()["token"]).status_code == 410
    assert browser.get(f"{AUTH}/me", headers=auth_header(old_login)).status_code == 401
    assert browser.post(f"{AUTH}/refresh", headers=csrf_header(browser)).status_code == 401
    assert browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD}).status_code == 401
    assert browser.post(f"{AUTH}/login", json={"email": email, "password": NEW_PASSWORD}).status_code == 200


def test_owner_reset_rechecks_tenant_scope_and_expiry(browser, connect_as):
    _, owner = register(browser)
    _, other_owner = register(browser)
    invite = issue_invite(browser, owner)
    email, resident = signup_via_invite(browser, invite["token"])
    resident_id = resident.json()["user_id"]

    def issue_reset(issuer, target):
        return browser.post(f"{AUTH}/reset-links", headers=auth_header(issuer), json={"user_id": target})

    assert issue_reset(other_owner, resident_id).status_code == 403
    assert issue_reset(owner, owner.json()["user_id"]).status_code == 403
    old = issue_reset(owner, resident_id)
    assert old.status_code == 201
    connect_as("app_auth").execute(
        "UPDATE auth_links SET expires_at = clock_timestamp() - interval '1 minute' WHERE id = %s", (old.json()["id"],),
    )
    assert apply_reset(browser, old.json()["token"]).status_code == 410

    scoped = issue_reset(owner, resident_id)
    assert scoped.status_code == 201
    resident_session = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD})
    other_invite = issue_invite(browser, other_owner)
    assert join_existing(browser, other_invite["token"], resident_session).status_code == 200
    assert issue_reset(owner, resident_id).status_code == 403
    assert apply_reset(browser, scoped.json()["token"]).status_code == 410
    assert browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD}).status_code == 200


def test_password_change_validates_current_password_and_invalidates_access(browser):
    email, account = register(browser)
    route = f"{AUTH}/password/change"
    headers = auth_header(account)
    change = {"current_password": "wrong", "new_password": NEW_PASSWORD}
    assert browser.post(route, headers=headers, json=change).status_code == 401
    change["current_password"] = PASSWORD
    assert browser.post(route, headers=headers, json=change).status_code == 204
    assert browser.get(f"{AUTH}/me", headers=headers).status_code == 401
    assert browser.post(f"{AUTH}/refresh", headers=csrf_header(browser)).status_code == 401
    login = browser.post(f"{AUTH}/login", json={"email": email, "password": NEW_PASSWORD})
    assert login.status_code == 200
    assert browser.get(f"{AUTH}/me", headers=auth_header(login)).status_code == 200


def test_admin_recovery_requires_attestation_and_commits_once(browser, browser_app, connect_as):
    email, admin_account = register(browser)
    _, target = register(browser)
    scoped_url = f"/api/admin/users/{target.json()['user_id']}/reset-link"
    case = {"case_reference": "REC-42", "channels": ["registered_phone", "in_person"]}
    assert browser.post(scoped_url, headers=auth_header(admin_account), json=case).status_code == 403

    conn = connect_as("app_auth")
    conn.execute("UPDATE users SET is_platform_admin = true WHERE id = %s", (admin_account.json()["user_id"],))
    elevated = browser.post(f"{AUTH}/login", json={"email": email, "password": PASSWORD, "platform_admin": True})
    assert elevated.status_code == 200
    same_channel = {**case, "channels": ["registered_phone", "registered_phone"]}
    assert browser.post(scoped_url, headers=auth_header(elevated), json=same_channel).status_code == 422
    assert browser.post(scoped_url, headers=auth_header(elevated), json={}).status_code == 422
    response = browser.post(scoped_url, headers=auth_header(elevated), json=case)
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    token = response.json()["token"]
    audit = connect_as("app_admin")
    actor, payload = audit.execute(
        "SELECT actor_user_id, payload FROM audit_log WHERE entity_id = %s AND action = 'auth.reset.admin_issue'",
        (response.json()["id"],),
    ).fetchone()
    assert str(actor) == admin_account.json()["user_id"]
    assert payload == {**case, "target_user_id": target.json()["user_id"]}

    def consume():
        with closing(TestClient(browser_app, base_url="https://testserver")) as client:
            return apply_reset(client, token).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = [executor.submit(consume) for _ in range(2)]
        assert sorted(attempt.result() for attempt in attempts) == [204, 410]
    assert browser.get(f"{AUTH}/me", headers=auth_header(target)).status_code == 401
