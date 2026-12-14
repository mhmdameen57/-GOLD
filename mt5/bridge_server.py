"""The MT5 bridge server (M1-T17): the MetaTrader5 package of this terminal, over RPyC, limited.

Runs in the Windows Python under Wine (Python 3.9: keep the syntax to 3.9), started and kept
alive by start.sh. It replaces mt5linux's RPyC "classic" server, which ran any Python a client
sent, with no password, as the user that is logged in to the trading account. Now:

  * a client proves it knows MT5_BRIDGE_TOKEN before RPyC starts (the token is the first line
    on the socket, compared in constant time); without the variable the server does not start
  * only the functions in ALLOWED can be called, by name; nothing else of Python is reachable
    (a plain rpyc.Service: no modules, no eval, no attribute walking, no pickle)
  * arguments and results cross as values: JSON for arguments, JSON or .npy bytes for results
    (named tuples become dicts, numpy arrays are saved); the client is app.mt5_bridge

The bridge listens on the platform's private network only (docker-compose.yml, `mt5net`).
Traffic there is not encrypted: the token keeps out anything else on the host, the network
keeps out everything else. Bridge versions must match the client: rpyc 5.0.1.

    python bridge_server.py --port 8001
"""

import argparse
import hmac
import io
import json
import os
import sys
import threading
from datetime import datetime, timezone

import rpyc
from rpyc.utils.authenticators import AuthenticationError
from rpyc.utils.server import ThreadedServer

TOKEN_ENV = "MT5_BRIDGE_TOKEN"
MAX_TOKEN_LINE = 512

# What the platform calls (app.data.sources.mt5, app.execution.mt5, the healthcheck). Adding a
# function here is a review decision: each one is a thing a client may do to the account.
ALLOWED = frozenset(
    {
        "initialize",
        "login",
        "last_error",
        "version",
        "terminal_info",
        "account_info",
        "symbol_info",
        "symbol_info_tick",
        "symbol_select",
        "copy_rates_from_pos",
        "copy_rates_range",
        "copy_ticks_from",
        "copy_ticks_range",
        "orders_get",
        "positions_get",
        "history_deals_get",
        "history_orders_get",
        "order_calc_profit",
        "order_calc_margin",
        "order_check",
        "order_send",
    }
)


def _plain(value):
    """A result as JSON-able values: named tuples → records, tuples → lists, numpy → Python."""
    if hasattr(value, "_asdict"):
        return {"__record__": {k: _plain(v) for k, v in value._asdict().items()}}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if type(value).__module__ == "numpy":  # a numpy scalar inside a record
        return value.item()
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp()
    return value


def call_package(fn, args, kwargs):
    """fn(*args), adding **kwargs only when there are some. The package's order_send and
    order_check refuse an empty keyword dict next to their request: order_send(request, **{})
    returns None with last_error (-2, 'Unnamed arguments not allowed') and sends nothing, so
    every order over the bridge failed (2026-12-14)."""
    return fn(*args, **kwargs) if kwargs else fn(*args)


def encode(result):
    """("npy", bytes) for a numpy array (rates, ticks), else ("json", text)."""
    if hasattr(result, "dtype") and hasattr(result, "shape"):
        import numpy as np

        buffer = io.BytesIO()
        np.save(buffer, result, allow_pickle=False)
        return "npy", buffer.getvalue()
    return "json", json.dumps(_plain(result))


class MT5Service(rpyc.Service):
    def __init__(self, mt5):
        super().__init__()
        self._mt5 = mt5
        # One MetaTrader5 call at a time. The package is not thread-safe and every client (price
        # feed, execution, healthcheck) has its own server thread: on the server, initialize()
        # from three clients at once left the bridge answering nobody (2026-12-11).
        self._lock = threading.Lock()

    def exposed_constants(self):
        """The package's constants (TIMEFRAME_M1, ORDER_TYPE_BUY...), as JSON."""
        values = {
            k: v
            for k, v in vars(self._mt5).items()
            if k.isupper() and type(v) in (int, float, str)
        }
        return json.dumps(values)

    def exposed_call(self, name, args_json):
        name = str(name)
        if name not in ALLOWED:
            # ValueError, not PermissionError: that is an OSError, which a client takes for a
            # lost connection and retries forever.
            raise ValueError("not allowed over the bridge: %s" % name)
        payload = json.loads(str(args_json))
        args = list(payload.get("args", []))
        kwargs = {str(k): v for k, v in payload.get("kwargs", {}).items()}
        # shutdown is never remote: the session is shared by every client (price feed, orders)
        with self._lock:
            return encode(call_package(getattr(self._mt5, name), args, kwargs))


def token_authenticator(token):
    """The first line on the socket must be the token; then the RPyC protocol starts."""
    expected = token.encode()

    def authenticate(sock):
        line = b""
        while not line.endswith(b"\n"):
            chunk = sock.recv(1)
            if not chunk or len(line) >= MAX_TOKEN_LINE:
                raise AuthenticationError("no token")
            line += chunk
        if not hmac.compare_digest(line.strip(), expected):
            raise AuthenticationError("wrong token")
        return sock, None

    return authenticate


def make_server(mt5, token, host="0.0.0.0", port=8001):
    return ThreadedServer(
        MT5Service(mt5),
        hostname=host,
        port=port,
        authenticator=token_authenticator(token),
        protocol_config={"allow_public_attrs": False, "allow_pickle": False},
    )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="bridge_server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args(argv)
    token = os.environ.get(TOKEN_ENV, "").strip()
    if len(token) < 24:
        print("%s is missing or shorter than 24 characters: not starting." % TOKEN_ENV)
        return 1
    import MetaTrader5

    print("MT5 bridge on %s:%d (%d functions)" % (args.host, args.port, len(ALLOWED)))
    make_server(MetaTrader5, token, args.host, args.port).start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
