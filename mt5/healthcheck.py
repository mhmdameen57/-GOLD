"""Container healthcheck: the bridge answers, and the terminal behind it is connected to the broker.

Exit 0 healthy, 1 not. Run by the container engine (docker-compose.yml, service mt5) with the
image's Linux Python, which has the same rpyc as app.mt5_bridge. A port that is open is not
enough: a hung bridge or a terminal that lost the broker still listens.

terminal_info() needs the shared MetaTrader5 session the clients opened with initialize(); before
any client has, it attaches to the running terminal with a plain initialize() (no login: it never
changes the account the clients use).
"""

import sys

import rpyc

PORT = 8001
TIMEOUT = 20  # seconds per call; the engine's own timeout must be longer


def main() -> int:
    try:
        conn = rpyc.classic.connect("127.0.0.1", PORT)
    except OSError as exc:
        print(f"bridge not reachable: {exc!r}")
        return 1
    try:
        conn._config["sync_request_timeout"] = TIMEOUT
        mt5 = conn.modules.MetaTrader5
        info = mt5.terminal_info()
        if info is None and mt5.initialize():
            info = mt5.terminal_info()
        if info is None:
            print(f"terminal not reachable: {mt5.last_error()}")
            return 1
        if not info.connected:
            print("terminal not connected to the broker")
            return 1
        return 0
    except Exception as exc:  # timeout, lost connection, remote error
        print(f"bridge not answering: {exc!r}")
        return 1
    finally:
        conn.close()  # never mt5.shutdown(): the session is shared with the clients


if __name__ == "__main__":
    sys.exit(main())
