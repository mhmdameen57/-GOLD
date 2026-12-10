"""P4-T23: registration, login, lockout, CSRF, refresh rotation, 2FA, roles."""

from datetime import timedelta

import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from starlette.testclient import TestClient

from app.config import get_settings
from app.core.security import create_token, password_problems, verify_password
from app.models.audit import AuditLog
from app.models.user import RefreshToken, User
from tests.unit.api.conftest import csrf

pytestmark = pytest.mark.real_auth

PASSWORD = "Gold-bars-2026"


@pytest.fixture(autouse=True)
def _open_registration(monkeypatch):  # type: ignore[no-untyped-def]
    """Registration is closed by default (T0-2); these tests exercise the open form."""
    monkeypatch.setattr(get_settings(), "registration_enabled", True)


async def register(api: AsyncClient, email: str = "owner@example.com", **kw) -> dict:  # type: ignore[no-untyped-def, type-arg]
    body = {"email": email, "password": PASSWORD, "disclaimer_accepted": True, **kw}
    res = await api.post("/api/v1/auth/register", json=body)
    assert res.status_code == 201, res.text
    return res.json()["user"]  # type: ignore[no-any-return]


async def promote(sessions, email: str = "owner@example.com") -> None:  # type: ignore[no-untyped-def]
    """What python -m app.users create-admin does: registration never makes an admin."""
    async with sessions() as s:
        user = await s.scalar(select(User).where(User.email == email))
        user.role = "admin"  # type: ignore[union-attr]
        await s.commit()


def test_password_rules() -> None:
    assert password_problems("short1") == ["too_short"]
    assert password_problems("onlyletters-here") == ["needs_digit"]
    assert password_problems("1234567890123") == ["needs_letter"]
    assert password_problems("owner-2026-secret", "owner@example.com") == ["contains_email"]
    assert password_problems(PASSWORD, "owner@example.com") == []
    assert verify_password(None, "anything") == (False, False)


async def test_register_rules_never_an_admin_and_session_cookies(api, sessions) -> None:  # type: ignore[no-untyped-def]
    weak = await api.post(
        "/api/v1/auth/register",
        json={"email": "a@example.com", "password": "weak", "disclaimer_accepted": True},
    )
    assert weak.status_code == 422 and weak.json()["error"]["code"] == "WEAK_PASSWORD"
    assert "too_short" in weak.json()["error"]["details"]["problems"]
    no_disclaimer = await api.post(
        "/api/v1/auth/register",
        json={"email": "a@example.com", "password": PASSWORD, "disclaimer_accepted": False},
    )
    assert no_disclaimer.json()["error"]["code"] == "DISCLAIMER_REQUIRED"

    owner = await register(api, "Owner@Example.com")
    # Not even the first account: an open form must not hand out the trading machine (T0-2).
    assert owner["email"] == "owner@example.com" and owner["role"] == "user"
    assert {"access_token", "refresh_token", "csrf_token"} <= set(api.cookies.keys())
    me = await api.get("/api/v1/me")
    assert me.json()["email"] == "owner@example.com"

    api.cookies.clear()
    second = await register(api, "second@example.com")
    assert second["role"] == "user"
    taken = await api.post(
        "/api/v1/auth/register",
        json={"email": "second@example.com", "password": PASSWORD, "disclaimer_accepted": True},
    )
    assert taken.status_code == 409
    async with sessions() as s:
        stored = await s.scalar(select(User).where(User.email == "owner@example.com"))
        assert stored.password_hash.startswith("$argon2id$")  # type: ignore[union-attr]


async def test_protected_routes_need_a_session_and_admin_routes_a_role(api) -> None:  # type: ignore[no-untyped-def]
    assert (await api.get("/api/v1/signals")).status_code == 401
    assert (await api.get("/api/v1/me")).status_code == 401
    assert (await api.get("/api/v1/health")).status_code in (200, 503)  # public

    await register(api, "owner@example.com")
    api.cookies.clear()
    await register(api, "user@example.com")
    assert (await api.get("/api/v1/signals")).status_code == 200
    forbidden = await api.get("/api/v1/admin/overview")
    assert forbidden.status_code == 403 and forbidden.json()["error"]["code"] == "FORBIDDEN"
    risk = await api.put("/api/v1/settings", json={"risk_percent": 1}, headers=csrf(api))
    assert risk.status_code == 403
    prefs = await api.put("/api/v1/settings", json={"language": "en"}, headers=csrf(api))
    assert prefs.status_code == 200 and prefs.json()["language"] == "en"


async def test_expired_or_forged_access_token_is_rejected(api) -> None:  # type: ignore[no-untyped-def]
    user = await register(api)
    expired = create_token(user["id"], "access", timedelta(seconds=-1))
    api.cookies.delete("access_token")
    api.cookies.set("access_token", expired)
    assert (await api.get("/api/v1/me")).status_code == 401
    wrong_kind = create_token(user["id"], "2fa", timedelta(minutes=5))
    api.cookies.delete("access_token")
    api.cookies.set("access_token", wrong_kind)
    assert (await api.get("/api/v1/me")).status_code == 401


async def test_registration_is_closed_by_default(api, sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(get_settings(), "registration_enabled", False)
    body = {"email": "a@example.com", "password": PASSWORD, "disclaimer_accepted": True}
    res = await api.post("/api/v1/auth/register", json=body)
    assert res.status_code == 403 and res.json()["error"]["code"] == "REGISTRATION_CLOSED"
    async with sessions() as s:
        assert await s.scalar(select(User)) is None


async def test_csrf_double_submit(api, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await register(api)
    await promote(sessions)
    missing = await api.post("/api/v1/kill-switch", json={"active": True})
    assert missing.status_code == 403 and missing.json()["error"]["code"] == "CSRF_FAILED"
    wrong = await api.post(
        "/api/v1/kill-switch", json={"active": True}, headers={"X-CSRF-Token": "nope"}
    )
    assert wrong.status_code == 403
    ok = await api.post("/api/v1/kill-switch", json={"active": True}, headers=csrf(api))
    assert ok.status_code == 200 and ok.json()["changed_by"] == "user:owner@example.com"


async def test_wrong_password_then_lockout_after_five_failures(api, sessions) -> None:  # type: ignore[no-untyped-def]
    await register(api)
    api.cookies.clear()
    body = {"email": "owner@example.com", "password": "wrong-password-1"}
    for _ in range(5):
        res = await api.post("/api/v1/auth/login", json=body)
        assert res.status_code == 401 and res.json()["error"]["code"] == "INVALID_CREDENTIALS"
    locked = await api.post(
        "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
    )
    assert locked.status_code == 429
    assert locked.json()["error"]["details"]["retry_after"] > 0
    async with sessions() as s:
        failures = (
            await s.scalars(select(AuditLog).where(AuditLog.action == "auth.login_failed"))
        ).all()
        assert len(failures) == 5


async def test_unknown_email_fails_like_a_wrong_password(api) -> None:  # type: ignore[no-untyped-def]
    res = await api.post("/api/v1/auth/login", json={"email": "ghost@example.com", "password": "x"})
    assert res.status_code == 401 and res.json()["error"]["code"] == "INVALID_CREDENTIALS"


async def test_refresh_rotates_and_reuse_revokes_the_family(api, sessions) -> None:  # type: ignore[no-untyped-def]
    await register(api)
    old_refresh = api.cookies.get("refresh_token")
    res = await api.post("/api/v1/auth/refresh", headers=csrf(api))
    assert res.status_code == 200
    new_refresh = api.cookies.get("refresh_token")
    assert new_refresh and new_refresh != old_refresh

    # An attacker replays the old token: the whole family dies, including the new one.
    api.cookies.delete("refresh_token")
    api.cookies.set("refresh_token", old_refresh)
    replay = await api.post("/api/v1/auth/refresh", headers=csrf(api))
    assert replay.status_code == 401
    async with sessions() as s:
        tokens = (await s.scalars(select(RefreshToken))).all()
        assert tokens and all(t.revoked_at is not None for t in tokens)


async def test_logout_revokes_and_clears(api, sessions) -> None:  # type: ignore[no-untyped-def]
    await register(api)
    res = await api.post("/api/v1/auth/logout", headers=csrf(api))
    assert res.status_code == 204
    assert "access_token" not in api.cookies
    async with sessions() as s:
        assert all(t.revoked_at for t in (await s.scalars(select(RefreshToken))).all())


async def test_two_factor_setup_login_and_backup_codes(api) -> None:  # type: ignore[no-untyped-def]
    await register(api)
    setup = (await api.post("/api/v1/auth/2fa/setup", headers=csrf(api))).json()
    assert setup["otpauth_url"].startswith("otpauth://totp/")
    totp = pyotp.TOTP(setup["secret"])
    bad = await api.post("/api/v1/auth/2fa/enable", json={"code": "000000"}, headers=csrf(api))
    assert bad.status_code == 422
    enabled = await api.post(
        "/api/v1/auth/2fa/enable", json={"code": totp.now()}, headers=csrf(api)
    )
    codes = enabled.json()["backup_codes"]
    assert len(codes) == 10
    await api.post("/api/v1/auth/logout", headers=csrf(api))

    login = await api.post(
        "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
    )
    body = login.json()
    assert body["two_factor_required"] and "access_token" not in api.cookies
    wrong = await api.post(
        "/api/v1/auth/login/2fa", json={"challenge": body["challenge"], "code": "123456"}
    )
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "INVALID_CODE"
    ok = await api.post(
        "/api/v1/auth/login/2fa", json={"challenge": body["challenge"], "code": codes[0]}
    )
    assert ok.status_code == 200 and "access_token" in api.cookies

    # A backup code works once.
    await api.post("/api/v1/auth/logout", headers=csrf(api))
    again = (
        await api.post(
            "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
        )
    ).json()
    reused = await api.post(
        "/api/v1/auth/login/2fa", json={"challenge": again["challenge"], "code": codes[0]}
    )
    assert reused.status_code == 401
    ok = await api.post(
        "/api/v1/auth/login/2fa", json={"challenge": again["challenge"], "code": totp.now()}
    )
    assert ok.status_code == 200

    disabled = await api.post(
        "/api/v1/auth/2fa/disable",
        json={"password": PASSWORD, "code": totp.now()},
        headers=csrf(api),
    )
    assert disabled.status_code == 200 and disabled.json()["two_factor_enabled"] is False


async def test_invalid_challenge_is_rejected(api) -> None:  # type: ignore[no-untyped-def]
    res = await api.post("/api/v1/auth/login/2fa", json={"challenge": "x.y.z", "code": "123456"})
    assert res.status_code == 401 and res.json()["error"]["code"] == "CHALLENGE_EXPIRED"


def test_websocket_requires_a_session(app) -> None:  # type: ignore[no-untyped-def]
    from starlette.websockets import WebSocketDisconnect

    with TestClient(app) as client, pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/v1/ws"):
            pass
    assert exc.value.code == 1008
