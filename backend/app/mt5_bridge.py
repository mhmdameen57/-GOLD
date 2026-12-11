"""MetaTrader 5 on Linux: the MetaTrader5 package of a terminal running under Wine, over RPyC.

The `mt5` container (mt5/) runs the terminal and the Windows MetaTrader5 package under Wine, and
serves it with mt5/bridge_server.py (port 8001, reachable only on the platform's `mt5net`
network). `BridgeModule` stands in for `import MetaTrader5`, so
app.data.sources.mt5.MT5Source and app.execution.mt5.MT5Broker run unchanged:

    MT5Source(config, mt5_module=BridgeModule("mt5:8001", token=...))

The server is limited (M1-T17): a client first sends MT5_BRIDGE_TOKEN, then may call only the
package functions the server allows, by name. It used to be an RPyC "classic" server that ran
any Python sent to it, with no password, next to a logged-in trading account.

What crosses the bridge, and how (values only, never remote objects):
  arguments  JSON; datetime → epoch seconds (what the package takes), order_send's dict as is
  results    JSON (named tuples → namespaces, tuples stay tuples) or a numpy array (.npy bytes:
             rates, ticks), so reading them costs no further round trips
  shutdown() closes this connection only: the bridge serves one MetaTrader5 session to every
             client (price feed and execution worker), and a remote shutdown would end theirs

Where the network is touched (M1-T13): only inside a call, which the callers make in their
executor thread. Reading `mt5.order_send` returns a local function without a round trip, and the
constants (TIMEFRAME_M1, ORDER_TYPE_BUY...) arrive in one batch when the connection opens. So the
event loop never waits on the bridge, and the connection is used from one thread only.

A call that times out (each kind has its own limit) or loses the connection closes it and raises
BridgeUnavailableError, a ConnectionError: the callers map it to MT5Error / BROKER_DISCONNECTED,
and order_send's to UNKNOWN (the order may have reached the broker).

Bridge versions must match the server (mt5/Dockerfile, start.sh): rpyc 5.0.1.
"""

import io
import json
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import numpy as np
import rpyc
from rpyc.core.stream import SocketStream
from rpyc.utils.factory import connect_stream

DEFAULT_PORT = 8001
CONNECT_TIMEOUT = 5.0

# Seconds a call may take before the bridge counts as lost. initialize() can wait for the
# terminal for a minute; an order must answer fast or be reconciled; a tick is polled every 0.2 s.
CALL_TIMEOUTS: dict[str, float] = {
    "initialize": 120.0,
    "login": 120.0,
    "symbol_info_tick": 5.0,
    "order_send": 10.0,
    "order_check": 10.0,
}
BULK_TIMEOUT = 30.0  # copy_rates_*, copy_ticks_*, history_*: a backfill moves a lot of data
DEFAULT_TIMEOUT = 10.0
PROTOCOL = {"allow_public_attrs": False, "allow_pickle": False}


def call_timeout(name: str) -> float:
    if name in CALL_TIMEOUTS:
        return CALL_TIMEOUTS[name]
    if name.startswith(("copy_", "history_")):
        return BULK_TIMEOUT
    return DEFAULT_TIMEOUT


class BridgeUnavailableError(ConnectionError):
    """The bridge (or the terminal behind it) cannot be reached."""


def parse_address(address: str) -> tuple[str, int]:
    host, _, port = address.strip().rpartition(":")
    if not host:  # "mt5" without a port
        return port, DEFAULT_PORT
    return host, int(port)


def open_bridge(host: str, port: int, token: str) -> Any:
    """An RPyC connection to mt5/bridge_server.py: the token line first, then the protocol."""
    sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
    try:
        sock.sendall(token.encode() + b"\n")
        return connect_stream(SocketStream(sock), service=rpyc.VoidService, config=PROTOCOL)
    except BaseException:
        sock.close()
        raise


def _local(value: Any) -> Any:
    """JSON from the server back to what the package returns: records → namespaces, lists →
    tuples (positions_get and friends return tuples)."""
    if isinstance(value, dict):
        if "__record__" in value:
            return SimpleNamespace(**{k: _local(v) for k, v in value["__record__"].items()})
        return {k: _local(v) for k, v in value.items()}
    if isinstance(value, list):
        return tuple(_local(v) for v in value)
    return value


def decode(kind: str, data: Any) -> Any:
    if kind == "npy":
        return np.load(io.BytesIO(bytes(data)), allow_pickle=False)
    return _local(json.loads(str(data)))


class BridgeModule:
    """Duck-typed stand-in for the MetaTrader5 module. Not thread-safe: the callers use one
    worker thread each (their ThreadPoolExecutor)."""

    def __init__(
        self,
        address: str,
        *,
        token: str = "",
        timeout: float | None = None,
        connect: Callable[[str, int], Any] | None = None,
    ) -> None:
        """`token`: MT5_BRIDGE_TOKEN, as the server has it. `timeout`: one limit for every call
        instead of CALL_TIMEOUTS (tests)."""
        self.host, self.port = parse_address(address)
        self.timeout = timeout
        self._connect = connect or (lambda host, port: open_bridge(host, port, token))
        self._conn: Any = None
        self._constants: dict[str, Any] = {}  # kept across reconnects: they never change

    # --- connection ------------------------------------------------------------------------

    def _connection(self) -> Any:
        if self._conn is None or self._conn.closed:
            try:
                conn = self._connect(self.host, self.port)
                conn._config["sync_request_timeout"] = self.timeout or DEFAULT_TIMEOUT
                if not self._constants:
                    self._constants = json.loads(str(conn.root.constants()))
            except (EOFError, OSError) as exc:  # refused, reset, a wrong token, TimeoutError
                raise BridgeUnavailableError(
                    f"MT5 bridge {self.host}:{self.port} unreachable (or the token is wrong): "
                    f"{exc!r}"
                ) from exc
            self._conn = conn
        return self._conn

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None and not conn.closed:
            conn.close()

    # --- the module surface --------------------------------------------------------------

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name == "shutdown":  # this client only, never the shared remote session
            return self.close
        if name.isupper():  # TIMEFRAME_M1, ORDER_TYPE_BUY...: plain values
            if not self._constants:
                # Only before the first call: every caller connects (in its executor) first.
                self._connection()
            try:
                return self._constants[name]
            except KeyError:
                raise AttributeError(name) from None
        # A function of the package: nothing crosses the bridge until it is called.
        return lambda *args, **kwargs: self._invoke(name, args, kwargs)

    def _invoke(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        conn = self._connection()
        payload = json.dumps(
            {
                "args": [self._argument(a) for a in args],
                "kwargs": {k: self._argument(v) for k, v in kwargs.items()},
            }
        )
        try:
            conn._config["sync_request_timeout"] = self.timeout or call_timeout(name)
            kind, data = conn.root.call(name, payload)
            return decode(str(kind), data)
        except (EOFError, OSError) as exc:
            # TimeoutError (rpyc's sync_request_timeout) is an OSError, not a ConnectionError.
            # The connection may still carry the late reply: never reuse it.
            self.close()
            raise BridgeUnavailableError(f"MT5 bridge lost during {name}: {exc!r}") from exc

    @staticmethod
    def _argument(value: Any) -> Any:
        if isinstance(value, datetime):
            aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
            return int(aware.timestamp())
        return value


__all__ = ["BridgeModule", "BridgeUnavailableError", "open_bridge", "parse_address"]
