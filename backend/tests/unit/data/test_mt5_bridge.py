"""app.mt5_bridge against the real bridge server (mt5/bridge_server.py) serving a fake
MetaTrader5 module: what crosses the wire is what crosses it in production."""

import importlib.util
import threading
import time
import types
from collections import namedtuple
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from rpyc.core.netref import BaseNetref
from rpyc.utils.server import ThreadedServer

from app.mt5_bridge import BridgeModule, BridgeUnavailableError, open_bridge, parse_address

TOKEN = "test-bridge-token-0123456789abcdef"
_SERVER_FILE = Path(__file__).resolve().parents[4] / "mt5" / "bridge_server.py"


def _bridge_server() -> Any:
    spec = importlib.util.spec_from_file_location("bridge_server", _SERVER_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge_server = _bridge_server()

Tick = namedtuple("Tick", "time bid ask time_msc")
Position = namedtuple("Position", "ticket symbol volume sl")
Request = namedtuple("Request", "action symbol volume")
Result = namedtuple("Result", "retcode order request")


def fake_mt5() -> types.ModuleType:
    m = types.ModuleType("MetaTrader5")
    m.TIMEFRAME_M1 = 1
    m.ORDER_TYPE_BUY = 0
    m.calls = []
    m.shut = False
    m.hang = 0.0  # seconds every call sleeps: a terminal that stopped answering

    def symbol_info_tick(symbol: str) -> Tick:
        time.sleep(m.hang)
        return Tick(1_795_215_540, 3525.78, 3526.01, 1_795_215_540_123)

    def copy_rates_from_pos(symbol: str, timeframe: int, start: int, count: int) -> Any:
        rates = np.zeros(count, dtype=[("time", "i8"), ("open", "f8"), ("close", "f8")])
        rates["time"] = [1_795_215_420 + 60 * i for i in range(count)]
        rates["close"] = 3519.0
        return rates

    def copy_ticks_from(symbol: str, date_from: Any, count: int, flags: int) -> Any:
        if not isinstance(date_from, int):  # the real package rejects a proxied datetime
            raise TypeError(f"date_from must be int, got {type(date_from).__name__}")
        m.calls.append(("copy_ticks_from", date_from))
        return np.zeros(count, dtype=[("time_msc", "i8"), ("bid", "f8")])

    def positions_get(**kwargs: Any) -> tuple[Position, ...]:
        m.calls.append(("positions_get", kwargs))
        return (Position(1001, "XAUUSD", 0.05, 2000.0), Position(1002, "XAUUSD", 0.1, 0.0))

    def order_send(request: Any) -> Result:
        time.sleep(m.hang)
        if type(request) is not dict:  # exactly a dict, as the package requires
            raise TypeError("request must be a dict")
        return Result(10009, 555, Request(request["action"], request["symbol"], request["volume"]))

    def shutdown() -> None:
        m.shut = True

    for fn in (symbol_info_tick, copy_rates_from_pos, copy_ticks_from, positions_get, order_send):
        setattr(m, fn.__name__, fn)
    m.shutdown = shutdown
    m.last_error = lambda: (1, "Success")
    return m


_clients: list[BridgeModule] = []


@pytest.fixture
def server() -> Iterator[tuple[ThreadedServer, types.ModuleType]]:
    module = fake_mt5()
    srv = bridge_server.make_server(module, TOKEN, host="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.start, daemon=True)
    thread.start()
    yield srv, module
    while _clients:  # clients first: a server closed under them leaves noisy threads
        _clients.pop().close()
    srv.close()


def bridge(srv: ThreadedServer, **kwargs: Any) -> BridgeModule:
    kwargs.setdefault("token", TOKEN)
    client = BridgeModule(f"127.0.0.1:{srv.port}", **kwargs)
    _clients.append(client)
    return client


def test_constants_and_named_tuples_arrive_as_local_values(server) -> None:  # type: ignore[no-untyped-def]
    srv, _ = server
    mt5 = bridge(srv)
    assert mt5.TIMEFRAME_M1 == 1 and type(mt5.TIMEFRAME_M1) is int
    tick = mt5.symbol_info_tick("XAUUSD")
    assert isinstance(tick, SimpleNamespace) and not isinstance(tick, BaseNetref)
    assert (tick.bid, tick.ask, tick.time_msc) == (3525.78, 3526.01, 1_795_215_540_123)
    assert mt5.last_error() == (1, "Success")


def test_numpy_results_are_copied_back(server) -> None:  # type: ignore[no-untyped-def]
    srv, _ = server
    rates = bridge(srv).copy_rates_from_pos("XAUUSD", 1, 0, 3)
    assert isinstance(rates, np.ndarray) and not isinstance(rates, BaseNetref)
    assert [int(r["time"]) for r in rates] == [1_795_215_420, 1_795_215_480, 1_795_215_540]


def test_datetimes_cross_as_epoch_seconds(server) -> None:  # type: ignore[no-untyped-def]
    srv, module = server
    mt5 = bridge(srv)
    aware = datetime(2026, 11, 20, 22, 59, tzinfo=UTC)
    assert len(mt5.copy_ticks_from("XAUUSD", aware, 5, 0)) == 5
    mt5.copy_ticks_from("XAUUSD", aware.replace(tzinfo=None), 5, 0)  # naive = UTC
    assert module.calls == [("copy_ticks_from", 1_795_215_540)] * 2


def test_keyword_queries_and_tuples_of_records(server) -> None:  # type: ignore[no-untyped-def]
    srv, module = server
    positions = bridge(srv).positions_get(symbol="XAUUSD")
    assert isinstance(positions, tuple) and len(positions) == 2
    assert positions[0].ticket == 1001 and positions[1].volume == 0.1
    assert module.calls == [("positions_get", {"symbol": "XAUUSD"})]


def test_order_request_is_sent_as_a_real_dict(server) -> None:  # type: ignore[no-untyped-def]
    srv, _ = server
    result = bridge(srv).order_send({"action": 1, "symbol": "XAUUSD", "volume": 0.05})
    assert result.retcode == 10009 and result.order == 555
    assert result.request.symbol == "XAUUSD" and not isinstance(result.request, BaseNetref)


def test_keywords_are_passed_only_when_there_are_some() -> None:
    seen: list[tuple[Any, ...]] = []
    bridge_server.call_package(lambda *a, **k: seen.append((a, k)), [1, 2], {})
    bridge_server.call_package(lambda *a, **k: seen.append((a, k)), [], {"symbol": "XAUUSD"})
    assert seen == [((1, 2), {}), ((), {"symbol": "XAUUSD"})]


def test_the_real_package_takes_an_order_request_from_the_server() -> None:
    """order_send(request, **{}) is refused by the package itself, before any terminal is
    reached: (-2, 'Unnamed arguments not allowed'). A Python fake cannot tell f(x) from
    f(x, **{}), so this needs the real package (Windows, `uv sync --extra mt5`)."""
    mt5 = pytest.importorskip("MetaTrader5")
    for name in ("order_send", "order_check"):
        bridge_server.call_package(getattr(mt5, name), [{"action": 1}], {})
        assert mt5.last_error()[0] != -2, name  # no terminal here: an IPC error, not -2


def test_shutdown_closes_this_client_only(server) -> None:  # type: ignore[no-untyped-def]
    srv, module = server
    mt5 = bridge(srv)
    mt5.symbol_info_tick("XAUUSD")
    mt5.shutdown()
    assert module.shut is False  # the shared session of the other clients stays up
    assert mt5.symbol_info_tick("XAUUSD").bid == 3525.78  # reconnects on the next call


def test_unreachable_bridge_raises_a_connection_error() -> None:
    mt5 = BridgeModule("127.0.0.1:1", timeout=2)
    with pytest.raises(BridgeUnavailableError):
        mt5.symbol_info_tick("XAUUSD")


# --- M1-T17: a limited server ------------------------------------------------------------------


def test_a_wrong_or_missing_token_gets_nothing(server) -> None:  # type: ignore[no-untyped-def]
    srv, _ = server
    for token in ("wrong-token-0123456789abcdef", ""):
        with pytest.raises(BridgeUnavailableError):
            bridge(srv, token=token).symbol_info_tick("XAUUSD")


def test_only_allowed_functions_and_nothing_else_of_python(server) -> None:  # type: ignore[no-untyped-def]
    srv, module = server
    module.dangerous = lambda: "ran"  # present in the module, absent from ALLOWED
    with pytest.raises(ValueError, match="not allowed"):
        bridge(srv).dangerous()
    conn = open_bridge("127.0.0.1", srv.port, TOKEN)
    try:
        with pytest.raises(AttributeError):
            conn.root._mt5  # noqa: B018 - the module object is not reachable
        with pytest.raises(Exception):  # noqa: B017 - no classic access: modules, eval
            conn.modules.os.system("echo pwned")
    finally:
        conn.close()
    assert "shutdown" not in bridge_server.ALLOWED  # the session is shared


def test_the_server_refuses_to_start_without_a_token(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("MT5_BRIDGE_TOKEN", raising=False)
    assert bridge_server.main(["--port", "0"]) == 1
    assert "MT5_BRIDGE_TOKEN" in capsys.readouterr().out


def test_the_container_healthcheck_speaks_the_same_protocol(server, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    srv, module = server
    spec = importlib.util.spec_from_file_location(
        "healthcheck", _SERVER_FILE.parent / "healthcheck.py"
    )
    assert spec is not None and spec.loader is not None
    health = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(health)
    monkeypatch.setattr(health, "PORT", srv.port)
    monkeypatch.setenv("MT5_BRIDGE_TOKEN", TOKEN)
    terminal = namedtuple("TerminalInfo", "connected trade_allowed")

    module.terminal_info = lambda: terminal(True, True)
    assert health.main() == 0
    module.terminal_info = lambda: terminal(False, True)  # the broker is gone
    assert health.main() == 1
    monkeypatch.setenv("MT5_BRIDGE_TOKEN", "wrong-token-0123456789abcdef")
    module.terminal_info = lambda: terminal(True, True)
    assert health.main() == 1


def test_the_server_file_stays_python_39() -> None:
    """It runs in the Windows Python 3.9 under Wine."""
    import ast

    ast.parse(_SERVER_FILE.read_text(encoding="utf-8"), feature_version=(3, 9))


def test_parse_address() -> None:
    assert parse_address("mt5:8001") == ("mt5", 8001)
    assert parse_address("mt5") == ("mt5", 8001)


# --- M1-T13: no network outside a call, and a hung terminal is a lost bridge -----------------


def test_reading_a_function_crosses_nothing() -> None:
    """`self._call(self.mt5.order_send, ...)` reads the attribute in the event loop's thread:
    that must not connect (a 2-minute freeze of candles and Redis writes before)."""
    attempts: list[tuple[str, int]] = []

    def connect(host: str, port: int) -> Any:
        attempts.append((host, port))
        raise ConnectionRefusedError("down")

    mt5 = BridgeModule("mt5:8001", connect=connect)
    send, last_error = mt5.order_send, mt5.last_error
    assert callable(send) and callable(last_error) and attempts == []
    with pytest.raises(BridgeUnavailableError):  # the call itself connects, in its thread
        send({"action": 1})
    assert attempts == [("mt5", 8001)]


def test_constants_arrive_with_the_connection_and_survive_a_reconnect(server) -> None:  # type: ignore[no-untyped-def]
    srv, _ = server
    mt5 = bridge(srv)
    mt5.symbol_info_tick("XAUUSD")  # connects: the constants come in the same step
    mt5.close()
    assert mt5._conn is None
    assert (mt5.TIMEFRAME_M1, mt5.ORDER_TYPE_BUY) == (1, 0)  # no reconnect needed
    assert mt5._conn is None
    with pytest.raises(AttributeError):
        mt5.NO_SUCH_CONSTANT  # noqa: B018


def test_a_call_that_hangs_is_a_lost_bridge_and_the_next_one_reconnects(server) -> None:  # type: ignore[no-untyped-def]
    srv, module = server
    mt5 = bridge(srv, timeout=0.3)
    mt5.symbol_info_tick("XAUUSD")
    module.hang = 1.0
    started = time.monotonic()
    with pytest.raises(BridgeUnavailableError, match="symbol_info_tick"):
        mt5.symbol_info_tick("XAUUSD")
    assert time.monotonic() - started < 0.9  # the limit, not the terminal, decides
    assert mt5._conn is None  # never reused: a late reply could answer the next call
    module.hang = 0.0
    # The bridge runs one MetaTrader5 call at a time (the package is not thread-safe): the next
    # call starts once the slow one has returned on the server.
    time.sleep(max(0.0, 1.1 - (time.monotonic() - started)))
    assert mt5.symbol_info_tick("XAUUSD").bid == 3525.78


def test_each_kind_of_call_has_its_own_limit() -> None:
    from app.mt5_bridge import call_timeout

    assert call_timeout("initialize") == 120.0
    assert call_timeout("order_send") == 10.0
    assert call_timeout("symbol_info_tick") == 5.0
    assert call_timeout("copy_rates_range") == call_timeout("history_deals_get") == 30.0
    assert call_timeout("positions_get") == 10.0


async def test_an_order_that_times_out_on_the_bridge_is_unknown(server) -> None:  # type: ignore[no-untyped-def]
    from app.execution.base import BrokerError
    from app.execution.mt5 import MT5Broker

    srv, module = server
    broker = MT5Broker(1, "x", "Demo", mt5_module=bridge(srv, timeout=0.3))
    module.hang = 1.0
    with pytest.raises(BrokerError) as info:
        await broker._send({"action": 1, "symbol": "XAUUSD", "volume": 0.05})
    assert info.value.code == "UNKNOWN"  # it may have reached the broker: reconcile first


async def test_last_error_is_read_in_the_executor_thread() -> None:
    from app.execution.base import BrokerError
    from app.execution.mt5 import MT5Broker

    threads: list[str] = []
    module = SimpleNamespace(
        symbol_info_tick=lambda symbol: None,  # no quote
        last_error=lambda: threads.append(threading.current_thread().name) or (-1, "no tick"),
    )
    broker = MT5Broker(1, "x", "Demo", mt5_module=module)
    with pytest.raises(BrokerError, match="no tick"):
        await broker.quote("XAUUSD")
    assert threads and threads[0].startswith("mt5-exec")


# --- the platform's handling of a lost bridge ----------------------------------------------


class _LostBridge:
    """Every call fails the way BridgeModule does when the container is gone."""

    def __getattr__(self, name: str) -> Any:
        def fail(*_: Any, **__: Any) -> Any:
            raise BridgeUnavailableError("MT5 bridge mt5:8001 unreachable")

        return fail


async def test_price_feed_sees_a_lost_bridge_as_an_mt5_error() -> None:
    from app.data.sources.mt5 import MT5Config, MT5Error, MT5Source

    # auto_launch: skip the local "is a terminal running?" check (Windows only).
    source = MT5Source(MT5Config(1, "", "Demo", auto_launch=True), mt5_module=_LostBridge())
    with pytest.raises(MT5Error, match="unreachable"):  # the feed's reconnect loop catches it
        await source.connect()


async def test_execution_sees_a_lost_bridge_as_a_disconnect_but_a_lost_order_as_unknown() -> None:
    from app.execution.base import BrokerError
    from app.execution.mt5 import MT5Broker

    broker = MT5Broker(1, "x", "Demo", mt5_module=_LostBridge())
    with pytest.raises(BrokerError) as info:
        await broker.quote("XAUUSD")
    assert info.value.code == "BROKER_DISCONNECTED"  # nothing was sent: safe to retry
    with pytest.raises(BrokerError) as info:
        await broker._send({"action": 1})
    assert info.value.code == "UNKNOWN"  # it may have reached the broker: reconcile first
