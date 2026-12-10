"""T0-2: what a signed-in account that is not an admin may not do or see.

The trading actions (kill switch, cancel, close, Telegram linking) and the broker account's data
(balance, positions, executions, P/L) belong to admins; a plain user keeps the signals."""

import json
import uuid

import fakeredis
import pytest
from starlette.testclient import TestClient

from app.api.deps import redis_dep, ws_user
from app.config import get_settings
from app.models.user import User
from tests.unit.api.conftest import csrf

pytestmark = pytest.mark.real_auth

ANY_ID = uuid.UUID("00000000-0000-4000-8000-0000000000aa")

ADMIN_ONLY = [
    ("POST", "/api/v1/kill-switch", {"active": True}),
    ("POST", f"/api/v1/signals/{ANY_ID}/cancel", None),
    ("POST", f"/api/v1/signals/{ANY_ID}/execute", None),
    ("POST", f"/api/v1/trades/{ANY_ID}/close", None),
    ("POST", "/api/v1/telegram/link", None),
    ("GET", "/api/v1/telegram/links", None),
    ("GET", "/api/v1/account", None),
    ("GET", "/api/v1/trades", None),
    ("GET", "/api/v1/trades/external", None),
    ("GET", "/api/v1/performance", None),
    ("GET", "/api/v1/executions", None),
    ("GET", "/api/v1/execution/status", None),
]


@pytest.fixture
async def plain_user(api, monkeypatch):  # type: ignore[no-untyped-def]
    """`api` signed in as a freshly registered account, which is never an admin."""
    monkeypatch.setattr(get_settings(), "registration_enabled", True)
    res = await api.post(
        "/api/v1/auth/register",
        json={
            "email": "viewer@example.com",
            "password": "Gold-bars-2026",
            "disclaimer_accepted": True,
        },
    )
    assert res.status_code == 201 and res.json()["user"]["role"] == "user"
    return api


@pytest.mark.parametrize(("method", "path", "body"), ADMIN_ONLY)
async def test_a_plain_user_is_refused(plain_user, method, path, body) -> None:  # type: ignore[no-untyped-def]
    res = await plain_user.request(method, path, json=body, headers=csrf(plain_user))
    assert res.status_code == 403, f"{method} {path}: {res.status_code}"
    assert res.json()["error"]["code"] == "FORBIDDEN"


async def test_a_plain_user_still_sees_the_signals(plain_user) -> None:  # type: ignore[no-untyped-def]
    assert (await plain_user.get("/api/v1/signals")).status_code == 200
    assert (
        await plain_user.get("/api/v1/kill-switch")
    ).status_code == 200  # the state, not the switch


def test_the_trades_channel_is_not_forwarded_to_a_plain_user(app) -> None:  # type: ignore[no-untyped-def]
    viewer = User(
        id=uuid.uuid4(), email="viewer@example.com", password_hash="x", role="user", is_active=True
    )
    server = fakeredis.FakeServer()
    app.dependency_overrides[ws_user] = lambda: viewer
    app.dependency_overrides[redis_dep] = lambda: fakeredis.FakeAsyncRedis(
        server=server, decode_responses=True
    )
    publisher = fakeredis.FakeRedis(server=server, decode_responses=True)
    with TestClient(app).websocket_connect("/api/v1/ws") as ws:
        ws.send_json({"op": "subscribe", "channels": ["trades", "signals"]})
        ws.send_json({"op": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        publisher.publish(
            "events:trades",
            json.dumps({"type": "trade.opened", "channel": "trades", "data": {"ticket": 1}}),
        )
        publisher.publish(
            "events:signals", json.dumps({"type": "signal.created", "channel": "signals"})
        )
        assert ws.receive_json()["type"] == "signal.created"  # the trade event was dropped
