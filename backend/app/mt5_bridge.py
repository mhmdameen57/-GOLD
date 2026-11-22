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
CALL_TIMEOUT = 120.0  # seconds: initialize() can wait for the terminal for a minute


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
        timeout: float = CALL_TIMEOUT,
        connect: Callable[[str, int], Any] | None = None,
    ) -> None:
        self.host, self.port = parse_address(address)
        self.timeout = timeout
        self._connect = connect or rpyc.classic.connect
        self._conn: Any = None
        self._constants: dict[str, Any] = {}

    # --- connection ------------------------------------------------------------------------

    def _connection(self) -> Any:
        if self._conn is None or self._conn.closed:
            try:
                self._conn = self._connect(self.host, self.port)
            except OSError as exc:
                raise BridgeUnavailableError(
                    f"MT5 bridge {self.host}:{self.port} unreachable: {exc}"
                ) from exc
            self._conn._config["sync_request_timeout"] = self.timeout
        return self._conn

    def _remote(self) -> Any:
        return self._connection().modules.MetaTrader5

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
        if name in self._constants:
            return self._constants[name]
        try:
            value = getattr(self._remote(), name)
        except (EOFError, ConnectionError) as exc:
            self.close()
            raise BridgeUnavailableError(f"MT5 bridge lost: {exc}") from exc
        if isinstance(value, BaseNetref):  # a function (or object) of the remote package
            return lambda *args, **kwargs: self._invoke(name, args, kwargs)
        self._constants[name] = value  # TIMEFRAME_M1, ORDER_TYPE_BUY, ...: plain values
        return value

    def _invoke(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        try:
            fn = getattr(self._remote(), name)
            conn = self._connection()
            result = fn(
                *(self._argument(conn, a) for a in args),
                **{k: self._argument(conn, v) for k, v in kwargs.items()},
            )
            return self._local(result)
        except (EOFError, ConnectionError) as exc:
            self.close()
            raise BridgeUnavailableError(f"MT5 bridge lost during {name}: {exc}") from exc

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
