"""The admin page's broker account (app.api.v1.broker): password re-entry, encrypted storage,
nothing secret in answers or the audit log, and the terminal's auth subrequest for nginx."""

import json
import uuid
from typing import Any

import pyotp
import pytest
from sqlalchemy import select

from app.api.deps import current_user
from app.broker_settings import VERSION_KEY, unseal
from app.core.security import encrypt_secret, hash_password
from app.models import AuditLog, BrokerSettings, User
from tests.unit.api.conftest import csrf

PASSWORD = "Correct-horse-42"
URL = "/api/v1/admin/broker"


def admin(**kw: Any) -> User:
    return User(
        id=uuid.UUID("00000000-0000-4000-8000-0000000000a1"),
        email="owner@test.local",
        password_hash=hash_password(PASSWORD),
        role=kw.pop("role", "admin"),
        is_active=True,
        two_factor_enabled=kw.pop("two_factor_enabled", False),
        disclaimer_accepted=True,
        **kw,
    )


@pytest.fixture
def owner(app) -> User:  # type: ignore[no-untyped-def]
    user = admin()
    app.dependency_overrides[current_user] = lambda: user
    return user


def body(**kw: Any) -> dict[str, Any]:
    return {
        "login": 5589236,
        "server": "Vebson-Server",
        "symbol": "XAUUSD",
        "password": "investor-secret",
        "trading_password": "master-secret",
        "prop": {"initial_balance": 10000, "max_daily_loss": 500, "max_total_loss": 1000},
        "current_password": PASSWORD,
        **kw,
    }


async def stored(sessions) -> BrokerSettings | None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        return await s.get(BrokerSettings, 1)


async def test_env_account_until_one_is_saved(api, owner) -> None:  # type: ignore[no-untyped-def]
    r = await api.get(URL)
    assert r.status_code == 200
    data = r.json()
    assert data["source"] == "env"
    assert {"password_set", "trading_password_set", "prop", "status", "terminal"} <= set(data)


async def test_save_needs_the_admins_password(api, sessions, redis, owner) -> None:  # type: ignore[no-untyped-def]
    r = await api.put(URL, json=body(current_password="wrong"), headers=csrf(api))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_PASSWORD"
    assert await stored(sessions) is None
    assert await redis.get(VERSION_KEY) is None  # nothing reconnects


async def test_save_stores_encrypted_passwords_and_tells_the_services(
    api, sessions, redis, owner
) -> None:  # type: ignore[no-untyped-def]
    r = await api.put(URL, json=body(), headers=csrf(api))
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["source"] == "database"
    assert (data["login"], data["server"]) == (5589236, "Vebson-Server")
    assert data["password_set"] and data["trading_password_set"]
    assert data["prop"]["max_daily_loss"] == 500
    assert "master-secret" not in r.text and "investor-secret" not in r.text

    row = await stored(sessions)
    assert row is not None and row.trading_password_enc is not None
    assert b"master-secret" not in row.trading_password_enc
    assert unseal(row.trading_password_enc, "trading_password") == "master-secret"
    assert row.updated_by == "owner@test.local"
    assert await redis.get(VERSION_KEY) == "1"

    async with sessions() as s:
        entry = (await s.scalars(select(AuditLog).where(AuditLog.action == "broker.updated"))).one()
    text = json.dumps(entry.payload)
    assert "master-secret" not in text and "investor-secret" not in text
    assert entry.payload["trading_password"] == "set"
    assert entry.actor == "user:owner@test.local"


async def test_a_left_out_password_is_kept_only_for_the_same_account(api, sessions, owner) -> None:  # type: ignore[no-untyped-def]
    await api.put(URL, json=body(), headers=csrf(api))
    same = body(password=None, trading_password=None, symbol="XAUUSD.x")
    r = await api.put(URL, json=same, headers=csrf(api))
    assert r.json()["trading_password_set"] is True
    assert (await stored(sessions)).symbol == "XAUUSD.x"  # type: ignore[union-attr]

    other = body(login=999, password=None, trading_password=None)
    r = await api.put(URL, json=other, headers=csrf(api))
    data = r.json()
    assert data["login"] == 999
    assert data["password_set"] is False and data["trading_password_set"] is False


async def test_an_empty_password_clears_it_for_attach_mode(api, owner) -> None:  # type: ignore[no-untyped-def]
    await api.put(URL, json=body(), headers=csrf(api))
    r = await api.put(URL, json=body(password="", trading_password=""), headers=csrf(api))
    data = r.json()
    assert data["password_set"] is False and data["trading_password_set"] is False


async def test_two_factor_code_is_required_when_on(app, api, sessions) -> None:  # type: ignore[no-untyped-def]
    secret = pyotp.random_base32()
    user = admin(two_factor_enabled=True, totp_secret_enc=encrypt_secret(secret))
    app.dependency_overrides[current_user] = lambda: user
    r = await api.put(URL, json=body(), headers=csrf(api))
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_CODE"
    assert await stored(sessions) is None
    r = await api.put(URL, json=body(code=pyotp.TOTP(secret).now()), headers=csrf(api))
    assert r.status_code == 200


async def test_wrong_passwords_count_against_the_login_limiter(api, owner) -> None:  # type: ignore[no-untyped-def]
    for _ in range(5):
        await api.put(URL, json=body(current_password="wrong"), headers=csrf(api))
    r = await api.put(URL, json=body(), headers=csrf(api))
    assert r.status_code == 429


@pytest.mark.parametrize(
    "bad",
    [
        {"login": 0},
        {"server": " "},
        {"server": "a\nb"},
        {"symbol": "XAU USD"},
        {"server_utc_offset": 20},
        {"prop": {"buffer_percent": 95}},
        {"prop": {"max_daily_loss": -1}},
    ],
)
async def test_invalid_values_are_refused(api, sessions, owner, bad) -> None:  # type: ignore[no-untyped-def]
    r = await api.put(URL, json=body(**bad), headers=csrf(api))
    assert r.status_code == 422
    assert await stored(sessions) is None


async def test_reset_goes_back_to_env(api, sessions, redis, owner) -> None:  # type: ignore[no-untyped-def]
    await api.put(URL, json=body(), headers=csrf(api))
    r = await api.post(f"{URL}/reset", json={"current_password": "wrong"}, headers=csrf(api))
    assert r.status_code == 422 and await stored(sessions) is not None
    r = await api.post(f"{URL}/reset", json={"current_password": PASSWORD}, headers=csrf(api))
    assert r.json()["source"] == "env"
    assert await stored(sessions) is None
    assert await redis.get(VERSION_KEY) == "2"


async def test_only_admins(app, api) -> None:  # type: ignore[no-untyped-def]
    user = admin(role="user")
    app.dependency_overrides[current_user] = lambda: user
    assert (await api.get(URL)).status_code == 403
    assert (await api.put(URL, json=body(), headers=csrf(api))).status_code == 403
    assert (await api.get("/api/v1/admin/terminal/auth")).status_code == 403


async def test_terminal_auth_gives_nginx_the_desktop_login(api, owner, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.api.v1.broker as broker_api
    from app.config import get_settings

    r = await api.get("/api/v1/admin/terminal/auth")
    assert r.status_code == 404  # no MT5_WEB_PASSWORD: no desktop to open

    assert (await api.get(URL)).json()["terminal"]["available"] is False

    # The API container has no MT5_BRIDGE (only live and execution do): the password is enough.
    configured = get_settings().model_copy(
        update={"mt5_web_password": "desk-pass", "mt5_bridge": ""}
    )
    monkeypatch.setattr(broker_api, "get_settings", lambda: configured)
    assert (await api.get(URL)).json()["terminal"]["available"] is True
    r = await api.get("/api/v1/admin/terminal/auth")
    assert r.status_code == 204
    assert r.headers["X-Terminal-Authorization"] == "Basic Z29sZDpkZXNrLXBhc3M="  # gold:desk-pass
