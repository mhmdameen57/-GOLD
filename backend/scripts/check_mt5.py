"""Quick MT5 connection check: reads credentials from backend/.env, prints the gold symbol spec,
the last tick, and the broker clock offset from UTC. Read-only: places no orders.

    uv run --extra mt5 python scripts/check_mt5.py
"""

import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import MetaTrader5 as mt5  # noqa: N813 — the package's documented alias

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import get_settings

settings = get_settings()
if not settings.mt5_login or not settings.mt5_password or not settings.mt5_server:
    raise SystemExit("Set MT5_LOGIN, MT5_PASSWORD and MT5_SERVER in backend/.env")
ok = mt5.initialize(
    path=settings.mt5_path or None,
    login=settings.mt5_login,
    password=settings.mt5_password,
    server=settings.mt5_server,
)
if not ok:
    raise SystemExit(f"initialize failed: {mt5.last_error()}")

account = mt5.account_info()
terminal = mt5.terminal_info()
print(
    f"connected: server={account.server} trade_mode={account.trade_mode} "
    f"trade_allowed={account.trade_allowed} terminal_connected={terminal.connected}"
)

symbol = settings.mt5_symbol
if not mt5.symbol_select(symbol, True):
    raise SystemExit(f"symbol {symbol!r} not found - check the name in Market Watch")

info = mt5.symbol_info(symbol)
print(
    f"{symbol}: contract={info.trade_contract_size} min_lot={info.volume_min} "
    f"max_lot={info.volume_max} step={info.volume_step} digits={info.digits} "
    f"spread_points={info.spread} tick_value={info.trade_tick_value} "
    f"tick_size={info.trade_tick_size}"
)

tick = mt5.symbol_info_tick(symbol)
now = time.time()
print(f"bid={tick.bid} ask={tick.ask} spread={round(tick.ask - tick.bid, 3)}")
# MT5 tick times are in the broker's server clock, not UTC: measure the offset.
offset_h = (tick.time - now) / 3600
print(
    f"tick time (server clock)={datetime.fromtimestamp(tick.time, UTC):%Y-%m-%d %H:%M:%S} "
    f"utc now={datetime.fromtimestamp(now, UTC):%Y-%m-%d %H:%M:%S} offset~{offset_h:+.2f} h"
)
last = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, 3)
print("last M1 bars (server clock):")
for bar in last:
    opened = datetime.fromtimestamp(int(bar["time"]), UTC)
    print(f"  {opened:%Y-%m-%d %H:%M} o={bar['open']} c={bar['close']}")
mt5.shutdown()
