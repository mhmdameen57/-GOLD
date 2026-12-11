"""M1 liquidity sweep + break of structure, with the M5/M15 trend (user's "V1.0" spec, improved).

Hypothesis: inside an established intraday trend, a quick run below a recent M1 swing low that
is rejected (close back above it, near the bar's high) takes out the stops of late sellers;
when price then closes above the high that preceded the sweep, the pullback is over and the
trend resumes. SELL is the mirror in a downtrend.

BUY on the M1 bar that just closed (j) when:
  trend    M15 and M5: close > EMA50 > EMA200 and EMA50 rising over `slope_bars` bars
           M1: close > the trading day's VWAP (tick-volume weighted; resets 17:00 New York)
  sweep    on a bar i (j-confirm_bars <= i < j): low[i] < the lowest low of bars i-20…i-2,
           close[i] above that low, and the close in the top `close_pos_min` of the bar
  break    close[j] > the highest high of the `structure_lookback` bars before i, with no bar
           between i and j going below low[i] (a deeper low invalidates the sweep)
  filters  ATR14/ATR50 on M1 within [atr_ratio_min, atr_ratio_max]; bar inside
           session_start–session_end UTC; no official US release within ±news_minutes
Stop: low[i] − sl_buffer_atr × ATR14. Exits (engine, `engine_overrides`): half at 1R and stop to
break-even, rest at 1.8R; closed at market if +1R is not reached within 10 bars; per trading
day at most 4 entries, 2 consecutive losses or −1 % — then no new trade that day.

Changes from the original spec (docs/research/sweep-bos.md explains each):
  * MaxSpread 0.20 is replaced by a cost rule: the stop must be at least spread / max_cost_r
    away. Gold spreads are 0.30–0.60 at most brokers (0.38–0.63 on our MT5 feed), so a 0.20 cap
    never trades, while what really decides an M1 system is spread *relative to the stop*.
    The live engine's spread filter still rejects abnormal spreads.
  * The trend/VWAP/volatility filters are checked on the break bar (the moment of entry), not
    on the sweep bar, so the decision uses the newest information.
  * A deeper low between the sweep and the break cancels the setup (the sweep's low is the stop;
    a lower low would already have hit it).
  * The time stop only applies before +1R, the daily guards count per trading day (17:00 NY):
    both are engine rules, so the backtest enforces exactly what is specified.
Not in V1: the partial-close/netting details of MT5 — execution arrives in P5.
"""

from collections.abc import Callable
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.context import attach_higher
from app.analysis.indicators import atr, ema
from app.data.events import EVENTS_KEY
from app.data.market_hours import to_server_wall
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register


def _trend(frame: pd.DataFrame, fast: int, slow: int, slope_bars: int) -> pd.DataFrame:
    f = frame[["close"]].copy()
    ef, es = ema(f["close"], fast), ema(f["close"], slow)
    rising = ef > ef.shift(slope_bars)
    falling = ef < ef.shift(slope_bars)
    f["bull"] = ((f["close"] > ef) & (ef > es) & rising).astype(float)
    f["bear"] = ((f["close"] < ef) & (ef < es) & falling).astype(float)
    return f


type Arr = np.ndarray[Any, Any]


def _confirm(
    buy_sweep: Arr,
    sell_sweep: Arr,
    h: Arr,
    lo: Arr,
    c: Arr,
    struct_high: Arr,
    struct_low: Arr,
    confirm_bars: int,
) -> tuple[Arr, Arr]:
    """Per bar j: +1 / -1 when a sweep's break of structure is confirmed on it (with the sweep's
    extreme for the stop), 0 otherwise — also when a BUY and a SELL both confirm on j."""
    n = len(c)
    sig_dir = np.zeros(n, dtype=np.int8)
    sig_ext = np.full(n, np.nan)
    ambiguous = np.zeros(n, dtype=bool)
    for i in map(int, np.flatnonzero(buy_sweep)):
        for j in range(i + 1, min(i + 1 + confirm_bars, n)):
            if lo[j] < lo[i]:
                break  # deeper low: the sweep failed
            if c[j] > struct_high[i]:
                sig_dir[j], sig_ext[j] = 1, lo[i]
                break
    for i in map(int, np.flatnonzero(sell_sweep)):
        for j in range(i + 1, min(i + 1 + confirm_bars, n)):
            if h[j] > h[i]:
                break
            if c[j] < struct_low[i]:
                if sig_dir[j] == 1:  # both sides at once: ambiguous
                    ambiguous[j] = True
                else:
                    sig_dir[j], sig_ext[j] = -1, h[i]
                break
    # Cleared only after both loops (B10): resetting the bar to 0 inside the loop let a later
    # sell sweep confirmed on the same bar turn an ambiguous bar into a SELL.
    sig_dir[ambiguous], sig_ext[ambiguous] = 0, np.nan
    return sig_dir, sig_ext


@register
class SweepBOS(Strategy):
    name = "sweep_bos"
    timeframe: ClassVar[Timeframe] = "M1"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("M5", "M15")
    needs_events = True
    warmup = 300
    ttl_bars = 1
    engine_overrides: ClassVar[dict[str, Any]] = {
        "exit_mode": "partial",
        "partial_fraction": 0.5,
        "time_stop_bars": 10,
        "max_trades_per_day": 4,
        "max_consecutive_losses": 2,
        "daily_loss_limit_pct": 1.0,
    }

    class Params(Strategy.Params):
        ema_fast: int = 50
        ema_slow: int = 200
        slope_bars: int = 5
        use_vwap: bool = True
        atr_ratio_min: float = 0.7
        atr_ratio_max: float = 1.8
        swing_lookback: int = 20
        structure_lookback: int = 3
        confirm_bars: int = 3
        close_pos_min: float = 0.65
        sl_buffer_atr: float = 0.15
        session_start: int = 12
        session_end: int = 16
        news_minutes: int = 10
        assumed_spread: float = 0.35
        max_cost_r: float = 0.15
        rr1: float = 1.0
        rr2: float = 1.8

    params: "SweepBOS.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        m1 = frames["M1"]
        f = m1[["open", "high", "low", "close"]].copy()
        h, lo, c = (f[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
        n = len(f)

        # Volatility
        f["atr"] = atr(f, 14)
        f["atr_ratio"] = f["atr"] / atr(f, 50)

        # Daily VWAP (trading day starts 17:00 New York = 00:00 server time)
        volume = m1["volume"] if "volume" in m1 else pd.Series(1.0, index=m1.index)
        vol = volume.clip(lower=0).to_numpy(dtype=float) + 1e-9
        day = to_server_wall(pd.DatetimeIndex(f.index)).normalize()
        tp = (h + lo + c) / 3
        pv = pd.Series(tp * vol, index=f.index).groupby(day).cumsum()
        f["vwap"] = pv / pd.Series(vol, index=f.index).groupby(day).cumsum()

        # Trend on M5 and M15 (bars already closed at this M1 close)
        for tf in ("M5", "M15"):
            tr = _trend(frames[tf], p.ema_fast, p.ema_slow, p.slope_bars)
            f = attach_higher(f, "M1", tr, tf, ["bull", "bear"], f"{tf.lower()}_")

        # Sweeps and structure
        swing_low = f["low"].rolling(p.swing_lookback - 1).min().shift(2).to_numpy()
        swing_high = f["high"].rolling(p.swing_lookback - 1).max().shift(2).to_numpy()
        struct_high = f["high"].rolling(p.structure_lookback).max().shift(1).to_numpy()
        struct_low = f["low"].rolling(p.structure_lookback).min().shift(1).to_numpy()
        rng = np.where(h - lo > 0, h - lo, np.nan)
        buy_sweep = (lo < swing_low) & (c > swing_low) & ((c - lo) / rng >= p.close_pos_min)
        sell_sweep = (h > swing_high) & (c < swing_high) & ((h - c) / rng >= p.close_pos_min)

        f["sig_dir"], f["sweep_ext"] = _confirm(
            buy_sweep, sell_sweep, h, lo, c, struct_high, struct_low, p.confirm_bars
        )

        # Session and news windows
        hours = f.index.hour
        session = (hours >= p.session_start) & (hours < p.session_end)
        news = np.zeros(n, dtype=bool)
        events = frames.get(EVENTS_KEY)
        if events is not None and len(events) and p.news_minutes > 0:
            window = pd.Timedelta(minutes=p.news_minutes)
            idx = f.index
            for t in events.index:
                a = idx.searchsorted(t - window)
                b = idx.searchsorted(t + window, side="right")
                news[a:b] = True
        f["tradable"] = (session & ~news).astype(float)
        return f

    def _ok(self, get: Callable[[str], Any]) -> Any:
        """Filter expression shared by candidates (columns) and evaluate (one bar's values)."""
        p = self.params
        d, ratio = get("sig_dir"), get("atr_ratio")
        base = (get("tradable") == 1) & (ratio >= p.atr_ratio_min) & (ratio <= p.atr_ratio_max)
        vwap_up = (get("close") > get("vwap")) if p.use_vwap else True
        vwap_dn = (get("close") < get("vwap")) if p.use_vwap else True
        up = (d == 1) & (get("m5_bull") == 1) & (get("m15_bull") == 1) & vwap_up
        down = (d == -1) & (get("m5_bear") == 1) & (get("m15_bear") == 1) & vwap_dn
        return base & (up | down)

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(self._ok(features.__getitem__).fillna(False).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        if not bool(self._ok(ctx.get)):
            return None
        a, ext = ctx.get("atr"), ctx.get("sweep_ext")
        if np.isnan(a) or np.isnan(ext):
            return None
        close = float(ctx.get("close"))
        direction: Direction = "BUY" if ctx.get("sig_dir") > 0 else "SELL"
        sign = 1 if direction == "BUY" else -1
        stop = round(float(ext) - sign * p.sl_buffer_atr * a, 3)
        risk = sign * (close - stop)
        if risk <= 0 or risk < p.assumed_spread / p.max_cost_r:
            return None  # stop on the wrong side, or so tight that costs eat the edge
        side = "low" if direction == "BUY" else "high"
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, stop)),
            confidence=0.62,
            reasons=(
                Reason("m1_sweep", {"side": side}),
                Reason("structure_break", {"tf": "M1"}),
                Reason("trend_up" if direction == "BUY" else "trend_down", {"tf": "M5+M15"}),
            ),
        )
