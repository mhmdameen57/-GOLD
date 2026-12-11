"""Container healthcheck: the bridge answers, and the terminal behind it is connected to the broker.

Exit 0 healthy, 1 not. Run by the container engine (docker-compose.yml, service mt5) with the
image's Linux Python and its rpyc (the same 5.0.1 as app.mt5_bridge), over the same protocol as
the platform's clients: MT5_BRIDGE_TOKEN first, then bridge_server.py's `call`. A port that is
open is not enough: a hung bridge or a terminal that lost the broker still listens.

terminal_info() needs the shared MetaTrader5 session the clients opened with initialize(); before
any client has, it attaches to the running terminal with a plain initialize() (no login: it never
changes the account the clients use).
"""

import json
import os
import socket
import sys

import rpyc
from rpyc.core.stream import SocketStream
from rpyc.utils.factory import connect_stream

PORT = 8001
TIMEOUT = 20  # seconds per call; the engine's own timeout must be longer


def call(conn, name):
    kind, data = conn.root.call(name, json.dumps({"args": [], "kwargs": {}}))
    return json.loads(data) if kind == "json" else None


def main():
    token = os.environ.get("MT5_BRIDGE_TOKEN", "")
    try:
        sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
        sock.sendall(token.encode() + b"\n")
        conn = connect_stream(
            SocketStream(sock),
            service=rpyc.VoidService,
            config={"allow_public_attrs": False, "allow_pickle": False},
        )
    except Exception as exc:
        print("bridge not reachable: %r" % (exc,))
        return 1
    try:
        conn._config["sync_request_timeout"] = TIMEOUT
        info = call(conn, "terminal_info")
        if info is None and call(conn, "initialize"):
            info = call(conn, "terminal_info")
        if info is None:
            print("terminal not reachable: %s" % (call(conn, "last_error"),))
            return 1
        if not info["__record__"].get("connected"):
            print("terminal not connected to the broker")
            return 1
        return 0
    except Exception as exc:  # timeout, lost connection, wrong token, remote error
        print("bridge not answering: %r" % (exc,))
        return 1
    finally:
        conn.close()  # never shutdown(): the session is shared with the clients


if __name__ == "__main__":
    sys.exit(main())
