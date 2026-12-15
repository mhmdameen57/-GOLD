"""The broker account set from the admin page (app.broker_settings) and how the MT5 processes
follow it: stored passwords, attach mode, and switching accounts without a restart."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest

from app.broker_settings import (
    VERSION_KEY,
    bump_version,
    env_profile,
    load_profile,
    profile_version,
    seal,
    unseal,
    wait_for_change,
)
from app.core.security import encrypt_text
from app.execution.base import BrokerError
from app.execution.mt5 import MT5Broker
from app.models.broker import BrokerSettings


async def save_row(sessions, **kw: Any) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        s.add(BrokerSettings(id=1, **{"login": 5589236, "server": "Vebson-Server", **kw}))
        await s.commit()


async def test_env_applies_until_an_account_is_saved(sessions) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        profile = await load_profile(s)
    assert profile.source == "env"
    assert profile == env_profile()


async def test_a_saved_account_replaces_env_with_its_passwords_decrypted(sessions) -> None:  # type: ignore[no-untyped-def]
    await save_row(
        sessions,
        symbol="XAUUSD.x",
        server_utc_offset=2.0,
        password_enc=seal("investor-pass"),
        trading_password_enc=seal("master-pass"),
        prop_initial_balance=Decimal("10000"),
        prop_max_daily_loss=Decimal("500"),
        prop_max_total_loss=Decimal("1000"),
        prop_min_trading_days=4,
    )
    async with sessions() as s:
        profile = await load_profile(s)
    assert profile.source == "database"
    assert profile.label == "5589236@Vebson-Server"
    assert (profile.symbol, profile.utc_offset) == ("XAUUSD.x", 2.0)
    assert (profile.password, profile.trading_password) == ("investor-pass", "master-pass")
    assert profile.prop.enabled
    assert profile.prop.daily_cap == Decimal("400.00")  # 20 % short of the firm's limit
    assert profile.prop.min_trading_days == 4
    assert "master-pass" not in repr(profile)  # never in a log line


async def test_no_password_saved_means_attach(sessions) -> None:  # type: ignore[no-untyped-def]
    await save_row(sessions)
    async with sessions() as s:
        profile = await load_profile(s)
    assert profile.password == profile.trading_password == ""


def test_stored_passwords_are_encrypted_for_their_own_purpose() -> None:
    blob = seal("master-pass")
    assert blob is not None and b"master-pass" not in blob
    assert unseal(blob, "trading_password") == "master-pass"
    assert seal("") is None and unseal(None, "password") == ""
    # Encrypted for another purpose (the TOTP key), or before SECRET_KEY changed: unreadable,
    # so the process attaches instead of crashing.
    assert unseal(encrypt_text("master-pass", "totp"), "trading_password") == ""


async def test_a_save_is_noticed_by_the_watchers() -> None:
    redis = fakeredis.FakeAsyncRedis()
    version = await profile_version(redis)
    assert version == "0"
    waiting = asyncio.create_task(wait_for_change(redis, version, every=0.01))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    await bump_version(redis)
    await asyncio.wait_for(waiting, 1)
    assert await redis.get(VERSION_KEY) == b"1"


# --- The execution adapter in attach mode ---------------------------------------------------------


def _terminal(login: int, server: str) -> Any:
    calls: list[dict[str, Any]] = []

    def initialize(**kwargs: Any) -> bool:
        calls.append(kwargs)
        return True

    return SimpleNamespace(
        calls=calls,
        initialize=initialize,
        ACCOUNT_TRADE_MODE_DEMO=0,
        ACCOUNT_MARGIN_MODE_RETAIL_HEDGING=2,
        account_info=lambda: SimpleNamespace(
            login=login,
            server=server,
            currency="USD",
            balance=10000.0,
            equity=10000.0,
            margin_free=10000.0,
            trade_allowed=True,
            trade_expert=True,
            trade_mode=0,
            margin_mode=2,
        ),
        terminal_info=lambda: SimpleNamespace(connected=True, trade_allowed=True),
        last_error=lambda: (1, "x"),
    )


async def test_without_a_password_the_adapter_attaches_to_the_terminals_login() -> None:
    mt5 = _terminal(5589236, "Vebson-Server")
    broker = MT5Broker(5589236, "", "Vebson-Server", auto_launch=True, mt5_module=mt5)
    account = await broker.connect()
    assert mt5.calls == [{}]  # no login sent: the terminal keeps its saved one
    assert account.login == "5589236"


async def test_attach_refuses_a_terminal_logged_in_to_another_account() -> None:
    mt5 = _terminal(117049173, "MetaQuotes-Demo")
    broker = MT5Broker(5589236, "", "Vebson-Server", auto_launch=True, mt5_module=mt5)
    with pytest.raises(BrokerError) as err:
        await broker.connect()
    assert err.value.code == "BROKER_DISCONNECTED"
    assert "117049173@MetaQuotes-Demo" in err.value.message


async def test_with_a_password_the_adapter_logs_in() -> None:
    mt5 = _terminal(5589236, "Vebson-Server")
    broker = MT5Broker(5589236, "master", "Vebson-Server", auto_launch=True, mt5_module=mt5)
    await broker.connect()
    assert mt5.calls == [{"login": 5589236, "password": "master", "server": "Vebson-Server"}]


# --- The execution worker follows a save ------------------------------------------------------------


async def test_the_worker_switches_to_a_newly_saved_account(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.broker_settings as broker_settings
    import app.execution.worker as worker_module

    redis = fakeredis.FakeAsyncRedis()
    started: list[str] = []
    stopped: list[str] = []

    class FakeWorker:
        def __init__(self, profile: Any) -> None:
            self.label = profile.label
            self.service = SimpleNamespace(_lock=asyncio.Lock())
            self.broker = SimpleNamespace(shutdown=self.shutdown)

        async def run(self) -> None:
            started.append(self.label)
            await asyncio.Event().wait()  # trades until stopped

        async def shutdown(self) -> None:
            stopped.append(self.label)

    monkeypatch.setattr(worker_module, "build_worker", lambda _s, _r, p: FakeWorker(p))
    real_wait = broker_settings.wait_for_change
    monkeypatch.setattr(worker_module, "wait_for_change", lambda r, v: real_wait(r, v, every=0.01))
    await save_row(sessions, login=111, server="Old-Server")
    running = asyncio.create_task(worker_module.run_accounts(sessions, redis))
    await asyncio.sleep(0.05)
    assert started == ["111@Old-Server"]

    async with sessions() as s:
        row = await s.get(BrokerSettings, 1)
        assert row is not None
        row.login, row.server = 5589236, "Vebson-Server"
        await s.commit()
    await bump_version(redis)
    for _ in range(100):
        if len(started) == 2:
            break
        await asyncio.sleep(0.01)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert started == ["111@Old-Server", "5589236@Vebson-Server"]
    assert stopped == ["111@Old-Server"]


async def test_the_worker_waits_for_an_order_in_progress_before_switching(
    sessions, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    import app.broker_settings as broker_settings
    import app.execution.worker as worker_module

    redis = fakeredis.FakeAsyncRedis()
    lock = asyncio.Lock()
    events: list[str] = []

    class FakeWorker:
        def __init__(self, profile: Any) -> None:
            self.service = SimpleNamespace(_lock=lock)
            self.broker = SimpleNamespace(shutdown=self.shutdown)

        async def run(self) -> None:
            await asyncio.Event().wait()

        async def shutdown(self) -> None:
            events.append("stopped")

    monkeypatch.setattr(worker_module, "build_worker", lambda _s, _r, p: FakeWorker(p))
    real_wait = broker_settings.wait_for_change
    monkeypatch.setattr(worker_module, "wait_for_change", lambda r, v: real_wait(r, v, every=0.01))
    await save_row(sessions)
    running = asyncio.create_task(worker_module.run_accounts(sessions, redis))
    await asyncio.sleep(0.03)
    await lock.acquire()  # an order is being sent
    await bump_version(redis)
    await asyncio.sleep(0.1)
    assert events == []  # not stopped mid-order
    events.append("order sent")
    lock.release()
    await asyncio.sleep(0.05)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert events[:2] == ["order sent", "stopped"]
