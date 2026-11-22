"""app.mt5_bridge against a real RPyC classic server serving a fake MetaTrader5 module: what
crosses the wire is what crosses it in production (the mt5 container's mt5linux server)."""

import sys
import threading
import types
from collections import namedtuple
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from rpyc.core.netref import BaseNetref
from rpyc.core.service import SlaveService
from rpyc.utils.server import ThreadedServer

from app.mt5_bridge import BridgeModule, BridgeUnavailableError, parse_address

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

    def symbol_info_tick(symbol: str) -> Tick:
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
    saved = sys.modules.get("MetaTrader5")
    sys.modules["MetaTrader5"] = module
    srv = ThreadedServer(SlaveService, hostname="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.start, daemon=True)
    thread.start()
    yield srv, module
    while _clients:  # clients first: a server closed under them leaves noisy threads
        _clients.pop().close()
    srv.close()
    if saved is None:
        sys.modules.pop("MetaTrader5", None)
    else:
        sys.modules["MetaTrader5"] = saved


def bridge(srv: ThreadedServer) -> BridgeModule:
    client = BridgeModule(f"127.0.0.1:{srv.port}")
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


def test_parse_address() -> None:
    assert parse_address("mt5:8001") == ("mt5", 8001)
    assert parse_address("mt5") == ("mt5", 8001)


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
