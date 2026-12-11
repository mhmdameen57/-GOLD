import contextlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import fakeredis
import httpx
import pytest
from sqlalchemy import select

from app.api.v1.signals import redis_dep
from app.db import get_session
from app.models.signals import Signal, TelegramLink
from app.models.user import User
from app.notifications import templates as tpl
from app.notifications.bot import BotService
from app.notifications.telegram import TelegramClient, TelegramError
from tests.conftest import TEST_ADMIN

T0 = datetime(2024, 1, 3, 10, 0, tzinfo=UTC)
I18N = Path(__file__).resolve().parents[4] / "frontend" / "assets" / "i18n" / "ar.json"


@pytest.fixture
async def api(app, client, sessions, redis):  # type: ignore[no-untyped-def]
    async def session_override():  # type: ignore[no-untyped-def]
        async with sessions() as s:
            yield s

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[redis_dep] = lambda: redis
    return client


async def add_signal(sessions, minutes: int = 0, **kw) -> str:  # type: ignore[no-untyped-def]
    fields = dict(
        timeframe="M15",
        candle_time=T0 + timedelta(minutes=minutes),
        direction="BUY",
        entry=Decimal("2004"),
        stop_loss=Decimal("2000"),
        take_profits={"values": [2010.0, 2016.0]},
        risk_reward=Decimal("1.5"),
        confidence=Decimal("0.67"),
        strategy="london_breakout",
        votes={
            "items": [
                {
                    "strategy": "london_breakout",
                    "weight": 1.0,
                    "confidence": 0.67,
                    "direction": "BUY",
                }
            ]
        },
        reasons={
            "items": [
                {"code": "asian_range_break", "params": {"side": "high"}},
                {"code": "session_open", "params": {"session": "london"}},
            ]
        },
        status="active",
        valid_until=T0 + timedelta(hours=1),
        lots=Decimal("0.12"),
        risk_amount=Decimal("48"),
        outcome="pending",
    )
    fields.update(kw)
    async with sessions() as s:
        sig = Signal(**fields)
        s.add(sig)
        await s.commit()
        return str(sig.id)


# --- Signals API ------------------------------------------------------------------------------


async def test_list_filter_and_detail_with_audit(api, sessions) -> None:  # type: ignore[no-untyped-def]
    a = await add_signal(sessions)
    await add_signal(
        sessions,
        15,
        status="rejected",
        reject_reason="FILTER_NEWS",
        outcome="none",
        direction="SELL",
        entry=Decimal("1996"),
        stop_loss=Decimal("2000"),
        take_profits={"values": [1990.0, 1984.0]},
    )
    page = (await api.get("/api/v1/signals")).json()
    assert page["total"] == 2 and page["items"][0]["status"] == "rejected"  # newest first
    active = (await api.get("/api/v1/signals", params={"status": "active,expired"})).json()
    assert [s["id"] for s in active["items"]] == [a]
    assert (await api.get("/api/v1/signals", params={"direction": "SELL"})).json()["total"] == 1
    assert (await api.get("/api/v1/signals", params={"status": "bogus"})).status_code == 422

    detail = (await api.get(f"/api/v1/signals/{a}")).json()
    assert (
        detail["take_profits"] == [2010.0, 2016.0]
        and detail["strategies"][0]["name"] == "london_breakout"
    )
    assert detail["audit"] == []


async def test_cancel_signal(api, sessions, events) -> None:  # type: ignore[no-untyped-def]
    sid = await add_signal(sessions)
    res = await api.post(f"/api/v1/signals/{sid}/cancel")
    assert res.status_code == 200 and res.json()["status"] == "cancelled"
    again = await api.post(f"/api/v1/signals/{sid}/cancel")
    assert again.status_code == 409 and again.json()["error"]["code"] == "INVALID_STATE"
    assert [e["type"] for e in await events()] == ["signal.updated"]
    detail = (await api.get(f"/api/v1/signals/{sid}")).json()
    assert [a["action"] for a in detail["audit"]] == ["signal.cancelled"]
    assert (
        await api.get("/api/v1/signals/00000000-0000-0000-0000-000000000000")
    ).status_code == 404


# --- Strategy configs & engine settings ---------------------------------------------------------


async def test_strategy_configs(api) -> None:  # type: ignore[no-untyped-def]
    configs = {c["name"]: c for c in (await api.get("/api/v1/strategy-configs")).json()}
    assert (
        configs["london_breakout"]["enabled"]
        and configs["london_breakout"]["params"]["window_start"] == 8
    )
    assert configs["london_breakout"]["params"]["asia_start"] == 0  # merged with defaults
    assert not configs["trend_pullback"]["enabled"]

    res = await api.put(
        "/api/v1/strategy-configs/trend_pullback",
        json={"enabled": True, "weight": 0.5, "params": {"rsi_low": 35}},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["enabled"] and body["weight"] == 0.5 and body["params"]["rsi_low"] == 35
    assert body["disabled_reason"] is None

    bad = await api.put("/api/v1/strategy-configs/trend_pullback", json={"params": {"typo": 1}})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "VALIDATION_ERROR"
    assert (
        await api.put("/api/v1/strategy-configs/nope", json={"enabled": True})
    ).status_code == 404
    assert (
        await api.put("/api/v1/strategy-configs/trend_pullback", json={"weight": 9})
    ).status_code == 422
    audit = (await api.get("/api/v1/audit", params={"entity": "strategy"})).json()
    assert audit[0]["payload"]["after"]["weight"] == 0.5


async def test_engine_settings(api) -> None:  # type: ignore[no-untyped-def]
    current = (await api.get("/api/v1/engine/settings")).json()
    assert current["risk_percent"] == "0.50" and current["min_confidence"] == 0.6
    updated = (
        await api.put("/api/v1/engine/settings", json={**current, "risk_percent": "1.25"})
    ).json()
    assert updated["risk_percent"] == "1.25"
    too_risky = await api.put("/api/v1/engine/settings", json={**current, "risk_percent": "2.5"})
    assert too_risky.status_code == 422
    bad_country = await api.put(
        "/api/v1/engine/settings", json={**current, "news_countries": "usd"}
    )
    assert bad_country.status_code == 422


async def test_kill_switch_api(api, events) -> None:  # type: ignore[no-untyped-def]
    assert (await api.get("/api/v1/kill-switch")).json()["active"] is False
    res = (
        await api.post("/api/v1/kill-switch", json={"active": True, "close_positions": True})
    ).json()
    assert res["active"] and res["close_positions"] and res["changed_by"] == "user:admin@test.local"
    assert (await api.get("/api/v1/kill-switch")).json()["active"] is True
    assert [e["type"] for e in await events()] == ["killswitch.changed"]
    assert (await api.post("/api/v1/kill-switch", json={})).status_code == 422


async def test_telegram_link_token(api, redis) -> None:  # type: ignore[no-untyped-def]
    res = (await api.post("/api/v1/telegram/link")).json()
    assert len(res["token"]) >= 16 and res["expires_in"] == 600
    assert await redis.ttl(f"telegram:link:{res['token']}") > 590
    # The admin's id, so the bot can tie the chat to this account (T0-1).
    assert await redis.get(f"telegram:link:{res['token']}") == str(TEST_ADMIN.id)
    assert (await api.get("/api/v1/telegram/links")).json() == []


# --- WebSocket ------------------------------------------------------------------------------------


def test_websocket_forwards_subscribed_channels_only(app) -> None:  # type: ignore[no-untyped-def]
    from starlette.testclient import TestClient

    server = fakeredis.FakeServer()
    app.dependency_overrides[redis_dep] = lambda: fakeredis.FakeAsyncRedis(
        server=server, decode_responses=True
    )
    publisher = fakeredis.FakeRedis(server=server, decode_responses=True)
    with TestClient(app).websocket_connect("/api/v1/ws") as ws:
        ws.send_json({"op": "ping"})
        assert ws.receive_json() == {"type": "pong"}
        ws.send_json({"op": "subscribe", "channels": ["signals", "not-a-channel"]})
        ws.send_text("not json")  # ignored, connection survives
        ws.send_json({"op": "ping"})
        assert ws.receive_json() == {"type": "pong"}  # subscription is active after this round-trip
        publisher.publish(
            "events:system", json.dumps({"type": "killswitch.changed", "channel": "system"})
        )
        publisher.publish(
            "events:signals",
            json.dumps({"type": "signal.created", "channel": "signals", "data": {"id": "x"}}),
        )
        assert ws.receive_json()["type"] == "signal.created"  # the system event was not forwarded
        ws.send_json({"op": "unsubscribe", "channels": ["signals"]})
        ws.send_json({"op": "ping"})
        assert ws.receive_json() == {"type": "pong"}


# --- Telegram ---------------------------------------------------------------------------------------


class FakeTelegram:
    """Records Bot API calls; `fail` maps chat_id → error code for sendMessage."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []  # type: ignore[type-arg]
        self.fail: dict[int, int] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        self.calls.append((method, body))
        if method == "sendMessage" and body.get("chat_id") in self.fail:
            code = self.fail[body["chat_id"]]
            return httpx.Response(
                code, json={"ok": False, "error_code": code, "description": "Forbidden"}
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    def sent(self) -> list[tuple[int, str]]:
        return [(b["chat_id"], b["text"]) for m, b in self.calls if m == "sendMessage"]


@pytest.fixture
def telegram(sessions, redis):  # type: ignore[no-untyped-def]
    fake = FakeTelegram()
    client = TelegramClient(
        "123:ABC", httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    )
    return fake, BotService(client, sessions, redis, admin_chat_ids=[999])


def msg(chat_id: int, text: str, *, sender: int | None = None, chat_type: str = "private") -> dict:  # type: ignore[type-arg]
    """A message in a private chat, where Telegram's chat id is the sender's user id."""
    return {
        "update_id": 1,
        "message": {
            "chat": {"id": chat_id, "type": chat_type},
            "from": {"id": sender or chat_id, "username": "ali"},
            "text": text,
        },
    }


def button(chat_id: int, data: str, *, sender: int | None = None) -> dict:  # type: ignore[type-arg]
    cq = {
        "id": "cb",
        "data": data,
        "from": {"id": sender or chat_id},
        "message": {"message_id": 7, "chat": {"id": chat_id}},
    }
    return {"update_id": 2, "callback_query": cq}


async def add_admin(sessions, email: str = "owner@example.com", **kw) -> User:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        user = User(email=email, password_hash="x", role="admin", is_active=True, **kw)
        s.add(user)
        await s.commit()
        return user


async def add_links(sessions, *chat_ids: int, inactive: tuple[int, ...] = ()) -> User:  # type: ignore[no-untyped-def]
    """Chats linked by one admin, each by the Telegram account with the chat's id."""
    admin = await add_admin(sessions)
    async with sessions() as s:
        for c in (*chat_ids, *inactive):
            s.add(
                TelegramLink(
                    chat_id=c, user_id=admin.id, telegram_user_id=c, active=c not in inactive
                )
            )
        await s.commit()
    return admin


async def test_linking_requires_a_valid_one_time_token(telegram, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await bot.handle_update(msg(42, "/status"))
    assert "غير مرتبطة" in fake.sent()[-1][1]  # unlinked chats can't use commands
    await bot.handle_update(msg(42, "/start wrong"))
    assert "غير صالح" in fake.sent()[-1][1]

    admin = await add_admin(sessions)
    await redis.set("telegram:link:tok123", str(admin.id), ex=600)
    await bot.handle_update(msg(-100, "/start tok123", sender=42, chat_type="group"))
    assert "الخاصة" in fake.sent()[-1][1]  # never a group: every member would get the buttons
    assert await redis.get("telegram:link:tok123")  # not used up: retry in the private chat
    await bot.handle_update(msg(42, "/start tok123"))
    assert "تم ربط" in fake.sent()[-1][1]
    assert await redis.get("telegram:link:tok123") is None  # single use
    async with sessions() as s:
        link = await s.get(TelegramLink, 42)
        assert link and link.active and link.username == "ali"
        assert link.user_id == admin.id and link.telegram_user_id == 42

    await bot.handle_update(msg(42, "/status"))
    assert "حالة المنصة" in fake.sent()[-1][1] and "كسر افتتاح لندن" in fake.sent()[-1][1]
    await bot.handle_update(msg(42, "/signals"))
    assert fake.sent()[-1][1] == "لا توجد إشارات نشطة الآن."


async def test_stop_needs_confirmation_via_button(telegram, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 42)
    await bot.handle_update(msg(42, "/stop"))
    keyboard = fake.calls[-1][1]["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in keyboard] == ["kill:on", "kill:cancel"]
    from app.risk.kill_switch import is_active

    assert not await is_active(redis)  # nothing happens without the tap
    await bot.handle_update(button(42, "kill:on"))
    assert await is_active(redis)
    assert fake.calls[-1][0] == "editMessageText" and "تفعيل" in fake.calls[-1][1]["text"]
    # A callback from an unlinked chat is ignored.
    await bot.handle_update(button(7, "kill:off"))
    assert await is_active(redis)


async def test_a_link_lasts_only_while_its_account_is_an_active_admin(
    telegram, sessions, redis
) -> None:  # type: ignore[no-untyped-def]
    """T0-1: the chat acts for the admin who linked it, checked again at every command and tap."""
    from app.risk.kill_switch import is_active

    fake, bot = telegram
    viewer = User(email="viewer@example.com", password_hash="x", role="user", is_active=True)
    async with sessions() as s:
        s.add(viewer)
        await s.commit()
    await redis.set("telegram:link:t1", str(viewer.id), ex=600)
    await bot.handle_update(msg(50, "/start t1"))
    assert "غير صالح" in fake.sent()[-1][1]  # a token of a non-admin links nothing
    await redis.set("telegram:link:t2", "user:old-format@example.com", ex=600)
    await bot.handle_update(msg(50, "/start t2"))
    assert "غير صالح" in fake.sent()[-1][1]  # nor a token issued before T0-1

    admin = await add_links(sessions, 42)
    await bot.handle_update(msg(42, "/status", sender=43))  # someone else's account
    assert "غير مرتبطة" in fake.sent()[-1][1]
    await bot.broadcast("ping")
    assert fake.sent()[-1] == (42, "ping")

    async with sessions() as s:
        (await s.get(User, admin.id)).role = "user"  # type: ignore[union-attr]
        await s.commit()
    await bot.handle_update(msg(42, "/status"))
    assert "غير مرتبطة" in fake.sent()[-1][1]
    await bot.handle_update(button(42, "kill:on"))
    assert not await is_active(redis)
    assert await bot.linked_chats() == []  # and the signals stop

    async with sessions() as s:
        user = await s.get(User, admin.id)
        user.role, user.is_active = "admin", False  # type: ignore[union-attr]
        await s.commit()
    await bot.handle_update(button(42, "kill:on"))
    assert not await is_active(redis) and await bot.linked_chats() == []


async def test_dispatch_signals_outcomes_and_deduped_alerts(telegram, sessions) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 1, 2, inactive=(3,))
    sid = await add_signal(sessions)
    from app.signals.serialize import signal_to_dict

    async with sessions() as s:
        sig = signal_to_dict((await s.scalars(select(Signal))).one())

    assert await bot.dispatch({"type": "signal.created", "data": sig})
    assert sorted(c for c, _ in fake.sent()) == [1, 2]  # inactive chat skipped
    text = fake.sent()[0][1]
    assert "إشارة شراء" in text and "2004.00" in text and "كسر النطاق الآسيوي (القمة)" in text
    assert "افتتاح جلسة لندن" in text and "0.12 لوت" in text

    assert not await bot.dispatch({"type": "signal.created", "data": {**sig, "status": "rejected"}})
    done = {**sig, "outcome": "tp2", "result_r": 2.25}
    assert await bot.dispatch({"type": "signal.updated", "data": done})
    assert not await bot.dispatch({"type": "signal.updated", "data": done})  # once per signal
    assert "+2.25R" in fake.sent()[-1][1]

    stale = {"type": "data.stale", "data": {"last_tick": T0.isoformat()}}
    assert await bot.dispatch(stale)
    assert 999 in [c for c, _ in fake.sent()[-3:]]  # admins get system alerts too
    assert not await bot.dispatch(stale)  # deduped for 10 minutes
    limit = {"type": "risk.limit_reached", "data": {"reason": "RISK_DAILY_LIMIT"}}
    assert await bot.dispatch(limit) and not await bot.dispatch(limit)  # once per trading day
    assert "حد الخسارة اليومي" in fake.sent()[-1][1]
    assert sid


async def test_watchdog_alert_reaches_telegram_through_the_bus(telegram, sessions, redis) -> None:  # type: ignore[no-untyped-def]
    """End to end: the watchdog publishes, the running dispatcher receives it, the admin gets it.
    (The watchdog once published on a channel nobody listened to, so a dead feed was silent.)"""
    import asyncio

    from app.data.watchdog import last_tick_key, run_watchdog

    fake, bot = telegram
    task = asyncio.create_task(bot.dispatch_forever())
    await asyncio.sleep(0.05)  # let the dispatcher subscribe
    try:
        wed_noon = datetime(2024, 1, 3, 12, tzinfo=UTC)
        await redis.set(last_tick_key("XAUUSD"), str((wed_noon - timedelta(minutes=5)).timestamp()))
        assert (await run_watchdog(redis, now=wed_noon)).transition == "stale"
        for _ in range(50):
            if fake.sent():
                break
            await asyncio.sleep(0.02)
    finally:
        # Awaited: cancelled mid-send it could leave the outbox write open on the test's
        # database connection, and the next test then waited on it forever.
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert fake.sent() and fake.sent()[0][0] == 999 and "توقف تدفق الأسعار" in fake.sent()[0][1]


async def test_blocked_chat_is_deactivated(telegram, sessions) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 5)
    fake.fail[5] = 403
    await bot.broadcast("hi")
    async with sessions() as s:
        assert not (await s.get(TelegramLink, 5)).active  # type: ignore[union-attr]


async def test_client_raises_on_api_errors() -> None:
    client = TelegramClient(
        "t",
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    400, json={"ok": False, "error_code": 400, "description": "Bad Request"}
                )
            )
        ),
    )
    with pytest.raises(TelegramError, match="400"):
        await client.send_message(1, "x")
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        TelegramClient("")


def test_bot_texts_match_the_web_ui() -> None:
    """The bot and the website must say exactly the same thing."""
    ar = json.loads(I18N.read_text(encoding="utf-8"))
    assert tpl.REASON == ar["reason"]
    assert tpl.STRATEGY == ar["strategy"]
    assert tpl.SESSION == ar["session"]
    assert tpl.SIDE == ar["side"]
    missing = {k: v for k, v in tpl.REJECT.items() if ar["reject"].get(k) != v}
    assert not missing, f"frontend ar.json 'reject' is missing/different: {missing}"


def test_html_is_escaped() -> None:
    text = tpl.signal_message(
        {
            "direction": "BUY",
            "timeframe": "<b>M15</b>",
            "strategy": "x<script>",
            "entry": 1.0,
            "stop_loss": 0.5,
            "take_profits": [2.0],
            "risk_reward": 2.0,
            "confidence": 0.7,
            "entry_type": "MARKET",
            "reasons": [{"code": "<i>x</i>", "params": {}}],
            "valid_until": None,
        }
    )
    assert "<script>" not in text and "&lt;b&gt;M15&lt;/b&gt;" in text and "&lt;i&gt;" in text


# --- Semi-auto execution from Telegram (P5-T08) -------------------------------------------------


SECRET = "s" * 40


def test_execute_button_is_signed_and_expires() -> None:
    from app.notifications.actions import execute_callback, parse_execute_callback

    sid = "7a4c9f9c-1047-417c-a7d8-a1a3d2f98cb2"
    data = execute_callback(SECRET, sid, T0 + timedelta(hours=1))
    assert len(data.encode()) <= 64  # Telegram's callback_data limit
    assert parse_execute_callback(SECRET, data, T0) == sid
    assert parse_execute_callback(SECRET, data, T0 + timedelta(hours=2)) is None  # expired
    assert parse_execute_callback("other-secret" * 3, data, T0) is None
    forged = data.replace(data.split(":")[1], "0" * 32)
    assert parse_execute_callback(SECRET, forged, T0) is None
    assert parse_execute_callback(SECRET, "kill:on", T0) is None


async def test_semi_auto_signal_has_execute_button_that_queues(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    from app.execution.worker import COMMANDS_KEY
    from app.notifications.actions import PREFIX
    from app.signals.config import load_settings

    fake = FakeTelegram()
    client = TelegramClient(
        "123:ABC", httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    )
    bot = BotService(client, sessions, redis, secret=SECRET)
    await add_links(sessions, 42)
    signal = {
        "id": "7a4c9f9c-1047-417c-a7d8-a1a3d2f98cb2",
        "direction": "BUY",
        "timeframe": "M15",
        "strategy": "london_breakout",
        "entry": 2000.0,
        "stop_loss": 1995.0,
        "take_profits": [2010.0],
        "risk_reward": 2.0,
        "confidence": 0.7,
        "status": "active",
        "valid_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    # signals only → no button
    await bot.dispatch({"type": "signal.created", "data": signal})
    assert "reply_markup" not in fake.calls[-1][1] or fake.calls[-1][1]["reply_markup"] is None

    async with sessions() as s:
        (await load_settings(s)).execution_mode = "semi_auto"
        await s.commit()
    await bot.dispatch({"type": "signal.created", "data": signal})
    execute = fake.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]
    assert execute["callback_data"].startswith(f"{PREFIX}:")

    await bot.handle_update(button(42, execute["callback_data"]))
    command = json.loads(await redis.lpop(COMMANDS_KEY))
    assert command == {
        "op": "execute",
        "signal_id": signal["id"],
        "actor": "telegram:owner@example.com",
    }
    assert fake.calls[-1][0] == "answerCallbackQuery"

    # an unlinked chat, a forged button, or someone else pressing it queues nothing
    good = execute["callback_data"]
    await bot.handle_update(button(7, good))
    # Always a different last character: "+ '0'" equalled the real button when its signature
    # happened to end in 0, and the test then failed now and then.
    await bot.handle_update(button(42, good[:-1] + ("1" if good.endswith("0") else "0")))
    await bot.handle_update(button(42, good, sender=43))
    assert await redis.llen(COMMANDS_KEY) == 0


async def test_execution_results_are_reported(telegram, sessions) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 1)
    ex = {
        "side": "BUY",
        "account": "1@Demo",
        "lots": 0.09,
        "fill_price": 2000.3,
        "stop_loss": 1995.0,
        "ticket": "1001",
        "pnl": -47.7,
        "close_reason": "broker",
    }
    await bot.dispatch({"type": "execution.result", "data": {"ok": True, "execution": ex}})
    assert "تم تنفيذ شراء" in fake.sent()[-1][1] and "#1001" in fake.sent()[-1][1]
    await bot.dispatch({"type": "execution.result", "data": {"ok": False, "code": "NO_MONEY"}})
    assert "الهامش غير كافٍ" in fake.sent()[-1][1]
    await bot.dispatch({"type": "execution.closed", "data": ex})
    assert "-47.70$" in fake.sent()[-1][1]
    assert await bot.dispatch({"type": "execution.orphan", "data": {"tickets": ["5"]}})
    assert "#5" in fake.sent()[-1][1]


# --- M1-T11: the outbox --------------------------------------------------------------------------


async def _outbox(sessions):  # type: ignore[no-untyped-def]
    from app.models.signals import TelegramOutbox

    async with sessions() as s:
        return (await s.scalars(select(TelegramOutbox).order_by(TelegramOutbox.id))).all()


async def test_a_message_telegram_did_not_take_is_sent_again(telegram, sessions) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 1)
    fake.fail[1] = 502  # Telegram down for a moment
    await bot.broadcast("تنبيه")
    [row] = await _outbox(sessions)
    assert row.status == "pending" and row.attempts == 1 and "502" in row.last_error

    del fake.fail[1]
    later = datetime.now(UTC) + timedelta(minutes=1)
    assert await bot.resend_pending(later) == 1
    [row] = await _outbox(sessions)
    assert row.status == "sent" and row.sent_at is not None and row.attempts == 2
    assert fake.sent()[-1] == (1, "تنبيه")
    assert await bot.resend_pending(later) == 0  # nothing left


async def test_the_network_down_leaves_the_message_pending(telegram, sessions) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 1)

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    handler, fake.handler = fake.handler, unreachable  # type: ignore[method-assign]
    bot.client = TelegramClient(
        "123:ABC", httpx.AsyncClient(transport=httpx.MockTransport(unreachable))
    )
    await bot.broadcast("hi")  # no exception: the outbox keeps it
    [row] = await _outbox(sessions)
    assert row.status == "pending" and "ConnectError" in row.last_error
    bot.client = TelegramClient(
        "123:ABC", httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    assert await bot.resend_pending(datetime.now(UTC) + timedelta(minutes=1)) == 1


async def test_a_signal_no_longer_valid_is_resent_as_missed_without_its_button(
    telegram, sessions
) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 1)
    sid = await add_signal(sessions)  # valid until T0 + 1 h, long past
    fake.fail[1] = 502
    await bot.broadcast("إشارة شراء", markup={"inline_keyboard": [[{"text": "x"}]]}, signal_id=sid)
    del fake.fail[1]
    assert await bot.resend_pending(datetime.now(UTC) + timedelta(minutes=1)) == 1
    method, body = fake.calls[-1]
    assert method == "sendMessage" and body["text"].startswith("⌛")
    assert "إشارة شراء" in body["text"] and "reply_markup" not in body  # never executable


async def test_a_still_valid_signal_is_resent_as_it_was(telegram, sessions) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 1)
    sid = await add_signal(sessions, valid_until=datetime.now(UTC) + timedelta(hours=2))
    fake.fail[1] = 502
    await bot.broadcast("إشارة شراء", markup={"inline_keyboard": [[{"text": "x"}]]}, signal_id=sid)
    del fake.fail[1]
    await bot.resend_pending(datetime.now(UTC) + timedelta(minutes=1))
    _, body = fake.calls[-1]
    assert body["text"] == "إشارة شراء" and "reply_markup" in body


async def test_old_or_refused_messages_are_dropped(telegram, sessions) -> None:  # type: ignore[no-untyped-def]
    fake, bot = telegram
    await add_links(sessions, 1, 5)
    fake.fail[1], fake.fail[5] = 502, 403
    await bot.broadcast("old news")
    sent_before = len(fake.sent())
    assert await bot.resend_pending(datetime.now(UTC) + timedelta(days=2)) == 0
    assert {r.chat_id: r.status for r in await _outbox(sessions)} == {1: "dropped", 5: "dropped"}
    assert len(fake.sent()) == sent_before  # nothing sent a day late
