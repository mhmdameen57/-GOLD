"""MetaTrader 5 on Linux: the MetaTrader5 package of a terminal running under Wine, over RPyC.

The `mt5` container (mt5/) runs the terminal and the Windows MetaTrader5 package under Wine, and
serves that Python over an RPyC "classic" bridge (mt5linux, port 8001, reachable only on the
platform's container network). `BridgeModule` stands in for `import MetaTrader5`, so
app.data.sources.mt5.MT5Source and app.execution.mt5.MT5Broker run unchanged:

    MT5Source(config, mt5_module=BridgeModule("mt5:8001"))

What crosses the bridge, and how:
  arguments  datetime → epoch seconds (the remote package rejects a proxied datetime); a dict
             (order_send's request) is copied to the remote side, never proxied
  results    numpy arrays and named tuples (ticks, rates, positions, deals, results) are copied
             back as plain local values, so reading them costs no further round trips
  shutdown() closes this connection only: the bridge serves one MetaTrader5 session to every
             client (price feed and execution worker), and a remote shutdown would end theirs

Where the network is touched (M1-T13): only inside a call, which the callers make in their
executor thread. Reading `mt5.order_send` returns a local function without a round trip, and the
constants (TIMEFRAME_M1, ORDER_TYPE_BUY...) arrive in one batch when the connection opens. So the
event loop never waits on the bridge, and the connection is used from one thread only.

A call that times out (each kind has its own limit) or loses the connection closes it and raises
BridgeUnavailableError, a ConnectionError: the callers map it to MT5Error / BROKER_DISCONNECTED,
and order_send's to UNKNOWN (the order may have reached the broker).

Bridge versions must match the server (mt5/Containerfile): rpyc 5.0.1.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import rpyc
from rpyc.core.netref import BaseNetref
from rpyc.utils.classic import deliver, obtain

DEFAULT_PORT = 8001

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

# The package's constants, read in one round trip when a connection opens.
_CONSTANTS = (
    "{k: v for k, v in vars(__import__('MetaTrader5')).items()"
    " if k.isupper() and type(v) in (int, float, str)}"
)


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


class BridgeModule:
    """Duck-typed stand-in for the MetaTrader5 module. Not thread-safe: the callers use one
    worker thread each (their ThreadPoolExecutor)."""

    def __init__(
        self,
        address: str,
        *,
        timeout: float | None = None,
        connect: Callable[[str, int], Any] | None = None,
    ) -> None:
        """`timeout`: one limit for every call instead of CALL_TIMEOUTS (tests)."""
        self.host, self.port = parse_address(address)
        self.timeout = timeout
        self._connect = connect or rpyc.classic.connect
        self._conn: Any = None
        self._constants: dict[str, Any] = {}  # kept across reconnects: they never change

    # --- connection ------------------------------------------------------------------------

    def _connection(self) -> Any:
        if self._conn is None or self._conn.closed:
            try:
                conn = self._connect(self.host, self.port)
                conn._config["sync_request_timeout"] = self.timeout or DEFAULT_TIMEOUT
                if not self._constants:
                    self._constants = dict(obtain(conn.eval(_CONSTANTS)))
            except (EOFError, OSError) as exc:  # OSError: refused, reset and TimeoutError
                raise BridgeUnavailableError(
                    f"MT5 bridge {self.host}:{self.port} unreachable: {exc!r}"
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
        try:
            conn._config["sync_request_timeout"] = self.timeout or call_timeout(name)
            fn = getattr(conn.modules.MetaTrader5, name)
            result = fn(
                *(self._argument(conn, a) for a in args),
                **{k: self._argument(conn, v) for k, v in kwargs.items()},
            )
            return self._local(result)
        except (EOFError, OSError) as exc:
            # TimeoutError (rpyc's sync_request_timeout) is an OSError, not a ConnectionError.
            # The connection may still carry the late reply: never reuse it.
            self.close()
            raise BridgeUnavailableError(f"MT5 bridge lost during {name}: {exc!r}") from exc

    @staticmethod
    def _argument(conn: Any, value: Any) -> Any:
        if isinstance(value, datetime):
            aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
            return int(aware.timestamp())
        if isinstance(value, dict):
            return deliver(conn, value)
        return value

    def _local(self, value: Any) -> Any:
        """A copy of a remote result made of local values (named tuples → namespaces)."""
        if not isinstance(value, BaseNetref):
            return value  # brined already: numbers, strings, None, tuples of those
        if hasattr(value, "_asdict"):
            fields = {str(k): self._local(v) for k, v in value._asdict().items()}
            return SimpleNamespace(**fields)
        if hasattr(value, "dtype"):  # numpy array (rates, ticks)
            return obtain(value)
        if type(value).__name__ in ("tuple", "list"):
            return tuple(self._local(v) for v in value)
        return obtain(value)


__all__ = ["BridgeModule", "BridgeUnavailableError", "parse_address"]
