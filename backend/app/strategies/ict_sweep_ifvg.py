"""HTF POI + liquidity sweep + IFVG + CISD (user's four-condition ICT model).

Hypothesis: at a higher-timeframe imbalance (an unfilled FVG) institutions still have orders to
fill; a run below the nearest lower-timeframe swing low there collects sell-side liquidity, and
when the down-leg's delivery flips — price closes back through the last bearish FVG (IFVG) and
through the open of the bearish run that made the low (CISD) — the move toward the opposite
liquidity begins. SELL is the mirror at a bearish HTF FVG.

The discretionary terms, made objective (all tunable):
  HTF POI  an unfilled FVG on `poi_tf` (H1/H4): three candles with low[k] > high[k-2] (bullish)
           and a gap >= fvg_min_atr x HTF ATR14. Usable once candle k has closed; dead once an
           entry-TF candle closes through its far edge, or after poi_max_age HTF bars.
  sweep    entry bar i: low[i] < the lowest low of the swing_lookback bars before it, while
           price is in a live bullish POI (touched at i or within poi_window bars before).
  IFVG     the most recent bearish entry-TF FVG (high[k] < low[k-2]) formed between
           i - leg_lookback and the confirming bar; its top is low[k-2].
  CISD     the open of the first candle of the consecutive bearish run that ends at the lowest
           bar since (and including) the sweep.
  entry    first bar j (i < j <= i + confirm_bars) closing above both the IFVG top and the CISD
           level, with no new low below the setup's lowest low on j itself. The setup's lowest
           low may extend between i and j (the sweep can run further before the reversal).
  filters  kill zones (London 07-10, New York 12-16 UTC in winter, an hour earlier during New
           York's summer time) when `killzones`; stop at least
           assumed_spread / max_cost_r away.
Stop: lowest low since the sweep - sl_buffer_atr x ATR14. Exits: half at rr1 and the stop to
break-even, rest at rr2 (engine `partial` mode); at most 3 entries per trading day.
"""

from collections.abc import Callable
from typing import Any, ClassVar, Literal

import numpy as np
import pandas as pd

from app.analysis.indicators import atr
from app.data.market_hours import session_hours
from app.data.types import TF_DELTA, Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

KILLZONE_HOURS = frozenset({7, 8, 9, 12, 13, 14, 15})  # UTC hours in winter
NEW_YORK_ZONE = "America/New_York"


def _poi_flags(
    entry: pd.DataFrame,
    entry_tf: Timeframe,
    htf: pd.DataFrame,
    htf_tf: Timeframe,
    min_atr: float,
    max_age: int,
    window: int,
) -> tuple["np.ndarray[Any, Any]", "np.ndarray[Any, Any]"]:
    """Per entry bar: is price in a live bullish / bearish HTF FVG now or within `window` bars."""
    n = len(entry)
    lo, hi, c = (entry[k].to_numpy(dtype=float) for k in ("low", "high", "close"))
    close_times = (entry.index + TF_DELTA[entry_tf]).to_numpy()
    hh, ll = htf["high"].to_numpy(dtype=float), htf["low"].to_numpy(dtype=float)
    gap_min = (atr(htf, 14) * min_atr).to_numpy(dtype=float)
    available = (htf.index + TF_DELTA[htf_tf]).to_numpy()
    life = int(max_age * (TF_DELTA[htf_tf] / TF_DELTA[entry_tf]))
    bull = np.zeros(n, dtype=bool)
    bear = np.zeros(n, dtype=bool)
    for k in range(2, len(htf)):
        g = gap_min[k]
        if np.isnan(g):
            continue
        bullish = ll[k] - hh[k - 2] >= max(g, 1e-9)
        bearish = ll[k - 2] - hh[k] >= max(g, 1e-9)
        if not (bullish or bearish):
            continue
        start = int(np.searchsorted(close_times, available[k], side="left"))
        end = min(n, start + life)
        if start >= end:
            continue
        # The zone lives until the bar that closes through its far edge, that bar excluded: a
        # touch before it no longer counts from that bar on (B7: it stayed "reached" for
        # `window` bars after it was dead).
        if bullish:
            bot, top = hh[k - 2], ll[k]
            dead = np.flatnonzero(c[start:end] < bot)
            stop = start + int(dead[0]) if len(dead) else end
            bull[start:stop] |= _reached(lo[start:stop] <= top, window)
        else:
            bot, top = hh[k], ll[k - 2]
            dead = np.flatnonzero(c[start:end] > top)
            stop = start + int(dead[0]) if len(dead) else end
            bear[start:stop] |= _reached(hi[start:stop] >= bot, window)
    return bull, bear


def _reached(touch: "np.ndarray[Any, Any]", window: int) -> "np.ndarray[Any, Any]":
    """True from each touch through the next `window` bars ("reached the POI recently")."""
    seen = np.concatenate([[0], np.cumsum(touch)])
    t = np.arange(len(touch))
    return np.asarray(seen[t + 1] - seen[np.maximum(t - window, 0)] > 0)


@register
class ICTSweepIFVG(Strategy):
    name = "ict_sweep_ifvg"
    timeframe: ClassVar[Timeframe] = "M5"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("H1", "H4")
    warmup = 300
    ttl_bars = 1
    engine_overrides: ClassVar[dict[str, Any]] = {
        "exit_mode": "partial",
        "partial_fraction": 0.5,
        "max_trades_per_day": 3,
    }

    class Params(Strategy.Params):
        poi_tf: Literal["H1", "H4"] = "H1"
        fvg_min_atr: float = 0.1
        poi_max_age: int = 72
        poi_window: int = 12
        swing_lookback: int = 12
        leg_lookback: int = 24
        confirm_bars: int = 12
        sl_buffer_atr: float = 0.1
        killzones: bool = True
        # KILLZONE_HOURS are UTC hours in winter; "new_york" moves them with its summer time.
        session_clock: Literal["new_york", "utc"] = "new_york"
        assumed_spread: float = 0.35
        max_cost_r: float = 0.2
        rr1: float = 1.5
        rr2: float = 3.0

    params: "ICTSweepIFVG.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        f = frames[self.timeframe][["open", "high", "low", "close"]].copy()
        o, h, lo, c = (f[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
        n = len(f)
        f["atr"] = atr(f, 14)
        bull_poi, bear_poi = _poi_flags(
            f, self.timeframe, frames[p.poi_tf], p.poi_tf,
            p.fvg_min_atr, p.poi_max_age, p.poi_window,
        )  # fmt: skip

        swing_low = f["low"].rolling(p.swing_lookback).min().shift(1).to_numpy()
        swing_high = f["high"].rolling(p.swing_lookback).max().shift(1).to_numpy()
        # Entry-TF FVGs, known at the close of their third candle k: the level to close through.
        bear_top = np.full(n, np.nan)  # bearish FVG: high[k] < low[k-2]; its top is low[k-2]
        bull_bot = np.full(n, np.nan)  # bullish FVG: low[k] > high[k-2]; its bottom is high[k-2]
        bear_top[2:] = np.where(h[2:] < lo[:-2], lo[:-2], np.nan)
        bull_bot[2:] = np.where(lo[2:] > h[:-2], h[:-2], np.nan)
        down, up = c < o, c > o

        sig_dir = np.zeros(n, dtype=np.int8)
        sig_ext = np.full(n, np.nan)
        sig_level = np.full(n, np.nan)
        ambiguous = np.zeros(n, dtype=bool)

        def cisd(ext_bar: int, bearish_run: "np.ndarray[Any, Any]") -> float:
            b = ext_bar
            while b >= 0 and not bearish_run[b]:
                b -= 1
            if b < 0:
                return np.nan
            while b > 0 and bearish_run[b - 1]:
                b -= 1
            return float(o[b])

        def last_fvg(levels: "np.ndarray[Any, Any]", first: int, last: int) -> float:
            for k in range(last, max(first, 1) - 1, -1):
                if not np.isnan(levels[k]):
                    return float(levels[k])
            return np.nan

        # BUY: sweep of sell-side liquidity at a bullish POI.
        for i in map(int, np.flatnonzero((lo < swing_low) & bull_poi)):
            ext, ext_bar = lo[i], i
            for j in range(i + 1, min(i + 1 + p.confirm_bars, n)):
                if lo[j] < ext:
                    ext, ext_bar = lo[j], j  # the sweep runs further: wait for the flip
                    continue
                ifvg = last_fvg(bear_top, i - p.leg_lookback, j - 1)
                level = cisd(ext_bar, down)
                if not (np.isnan(ifvg) or np.isnan(level)) and c[j] > max(ifvg, level):
                    if sig_dir[j] == 0:
                        sig_dir[j], sig_ext[j], sig_level[j] = 1, ext, max(ifvg, level)
                    break
        # SELL: sweep of buy-side liquidity at a bearish POI.
        for i in map(int, np.flatnonzero((h > swing_high) & bear_poi)):
            ext, ext_bar = h[i], i
            for j in range(i + 1, min(i + 1 + p.confirm_bars, n)):
                if h[j] > ext:
                    ext, ext_bar = h[j], j
                    continue
                ifvg = last_fvg(bull_bot, i - p.leg_lookback, j - 1)
                level = cisd(ext_bar, up)
                if not (np.isnan(ifvg) or np.isnan(level)) and c[j] < min(ifvg, level):
                    if sig_dir[j] == 1:  # both sides on one bar: ambiguous, skip
                        ambiguous[j] = True
                    elif sig_dir[j] == 0:
                        sig_dir[j], sig_ext[j], sig_level[j] = -1, ext, min(ifvg, level)
                    break
        # Cleared only now: a later sell sweep confirming on the same bar would otherwise have
        # turned an ambiguous bar into a SELL.
        sig_dir[ambiguous], sig_ext[ambiguous], sig_level[ambiguous] = 0, np.nan, np.nan

        f["sig_dir"], f["sweep_ext"], f["flip_level"] = sig_dir, sig_ext, sig_level
        hours = (
            session_hours(f.index, NEW_YORK_ZONE) if p.session_clock == "new_york" else f.index.hour
        )
        f["tradable"] = (
            np.isin(hours, list(KILLZONE_HOURS)) if p.killzones else np.ones(n, dtype=bool)
        ).astype(float)
        return f

    def _ok(self, get: Callable[[str], Any]) -> Any:
        return (get("tradable") == 1) & (get("sig_dir") != 0)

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
            return None
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, stop)),
            confidence=0.62,
            reasons=(
                Reason("htf_poi", {"tf": p.poi_tf}),
                Reason("ltf_sweep", {"side": "low" if direction == "BUY" else "high"}),
                Reason("ifvg", {"tf": self.timeframe}),
                Reason("cisd", {"tf": self.timeframe}),
            ),
        )
