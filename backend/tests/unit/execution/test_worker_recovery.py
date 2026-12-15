"""M1-T14 (E10, R6): an unexpected error reconnects the worker or the price feed; it no longer
ends the process with a position open and nothing managing it."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import fakeredis
import pytest

from app.core.events import EVENT_PREFIX
from app.execution.base import BrokerAccount
from app.execution.fake import FakeBroker
from app.execution.service import ExecutionConfig
from app.execution.worker import STATUS_KEY, ExecutionWorker


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


class FlakyBroker(FakeBroker):
    """connect(): raises the scripted errors in turn, then stops the test (CancelledError)."""

    def __init__(self, *errors: BaseException) -> None:
        super().__init__(bid=2000.0, spread=0.3)
        self.errors = list(errors)
        self.attempts = 0

    async def connect(self) -> BrokerAccount:
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)
        raise asyncio.CancelledError  # enough: the loop came back for another attempt


async def test_an_unexpected_error_reconnects_and_alerts(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    broker = FlakyBroker(RuntimeError("redis restarting"), RuntimeError("again"))
    worker = ExecutionWorker(sessions, redis, broker, ExecutionConfig())
    worker.retry_delay = 0.0
    pubsub = redis.pubsub()
    await pubsub.subscribe(f"{EVENT_PREFIX}system")
    await pubsub.get_message(timeout=0.1)  # the subscribe confirmation

    with pytest.raises(asyncio.CancelledError):
        await worker.run()

    assert broker.attempts == 3  # two failures, then a third attempt: the worker kept going
    status = json.loads(await redis.get(STATUS_KEY))
    assert status["connected"] is False and status["error"] == "RuntimeError: again"
    alerts = []
    while (msg := await pubsub.get_message(timeout=0.1)) is not None:
        alerts.append(json.loads(msg["data"]))
    assert [a["type"] for a in alerts] == ["execution.worker_error"] * 2
    await pubsub.aclose()

    from app.notifications.bot import ALERT_TYPES
    from app.notifications.templates import alert_message

    assert "execution.worker_error" in ALERT_TYPES  # reaches the admins on Telegram
    text = alert_message("execution.worker_error", alerts[0]["data"])
    assert text is not None and "RuntimeError: redis restarting" in text


async def test_a_task_crash_after_connecting_also_reconnects(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    broker = FlakyBroker()
    connected = 0

    async def connect() -> BrokerAccount:
        nonlocal connected
        connected += 1
        if connected > 1:
            raise asyncio.CancelledError
        return await FakeBroker.connect(broker)

    broker.connect = connect  # type: ignore[method-assign]
    worker = ExecutionWorker(sessions, redis, broker, ExecutionConfig())
    worker.retry_delay = 0.0
    calls = 0
    original = worker.monitor.run_once

    async def run_once() -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:  # the reconciliation at connect passes; the monitor loop then breaks
            raise KeyError("a bug in the monitor")
        return await original()

    worker.monitor.run_once = run_once  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await worker.run()
    assert connected == 2
    assert "KeyError" in json.loads(await redis.get(STATUS_KEY))["error"]


async def test_the_price_feed_restarts_after_an_unexpected_error(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """R6: only MT5Error was caught, so a Postgres or Redis restart ended the price process."""
    from app.config import get_settings
    from app.data import live
    from app.data.sources.mt5 import MT5Error, MT5Source

    errors: list[BaseException] = [
        ConnectionRefusedError("postgres restarting"),
        MT5Error("terminal closed"),
        asyncio.CancelledError(),  # the test stops here: the loop came back twice
    ]
    attempts = 0

    async def connect(self: MT5Source) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        raise errors.pop(0)

    class NoWait:  # the 5 s → 60 s backoff, without the waiting
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, _: float) -> None:
            return None

    import app.broker_settings as broker_settings

    async def env_account(_session: Any) -> broker_settings.BrokerProfile:
        return broker_settings.env_profile()  # no admin-page account: .env's

    monkeypatch.setattr(MT5Source, "connect", connect)
    monkeypatch.setattr(live, "asyncio", NoWait())
    monkeypatch.setattr(broker_settings, "load_profile", env_account)
    monkeypatch.setattr(get_settings(), "mt5_login", 1)
    monkeypatch.setattr(get_settings(), "mt5_server", "Demo")
    monkeypatch.setattr(get_settings(), "mt5_bridge", "")
    with pytest.raises(asyncio.CancelledError):
        await live.run_mt5("XAUUSD")
    assert attempts == 3


async def test_the_price_feed_waits_out_a_database_that_cannot_give_the_account(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """The account is read from Postgres at every connection (app.broker_settings): Postgres
    restarting must not end the price process either."""
    import app.broker_settings as broker_settings
    from app.config import get_settings
    from app.data import live
    from app.data.sources.mt5 import MT5Source

    reads = 0

    async def flaky(_session: Any) -> broker_settings.BrokerProfile:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise ConnectionRefusedError("postgres restarting")
        return broker_settings.env_profile()

    async def connect(self: MT5Source) -> dict[str, Any]:
        raise asyncio.CancelledError  # reached: the loop survived the failed read

    class NoWait:
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, _: float) -> None:
            return None

    monkeypatch.setattr(broker_settings, "load_profile", flaky)
    monkeypatch.setattr(MT5Source, "connect", connect)
    monkeypatch.setattr(live, "asyncio", NoWait())
    monkeypatch.setattr(get_settings(), "mt5_login", 1)
    monkeypatch.setattr(get_settings(), "mt5_server", "Demo")
    monkeypatch.setattr(get_settings(), "mt5_bridge", "")
    with pytest.raises(asyncio.CancelledError):
        await live.run_mt5("XAUUSD")
    assert reads == 2


async def test_a_bad_auto_event_does_not_stop_automatic_execution(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    worker = ExecutionWorker(sessions, redis, FakeBroker(bid=2000.0, spread=0.3), ExecutionConfig())
    handled: list[dict[str, Any]] = []

    async def handle(command: dict[str, Any]) -> None:
        handled.append(command)

    worker.handle = handle  # type: ignore[method-assign]
    task = asyncio.create_task(worker.auto_forever())
    await asyncio.sleep(0.05)  # subscribed
    channel = f"{EVENT_PREFIX}signals"
    await redis.publish(channel, "not json")
    await redis.publish(
        channel, json.dumps({"type": "signal.created", "data": {"status": "active"}})
    )
    good = {"type": "signal.created", "data": {"status": "active", "id": "s1"}}
    await redis.publish(channel, json.dumps(good))
    for _ in range(50):
        if handled:
            break
        await asyncio.sleep(0.02)
    assert not task.done()  # the bad events did not end it
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert handled == [{"op": "execute", "signal_id": "s1", "actor": "auto"}]
