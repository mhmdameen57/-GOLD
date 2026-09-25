"""Trend pullback to EMA 50 (P2-T07).

BUY when, on the H1 bar that just closed:
  1. H4 trend is up: EMA50 > EMA200 and market structure = up (HH + HL)
  2. the bar dipped to the H1 EMA50 (low <= EMA50 + touch_atr × ATR) and closed back above it
     as a bullish candle (confirmation)
  3. H1 RSI(14) is in [rsi_low, rsi_high] — a pullback, not a collapse
Stop: below the last confirmed H1 swing low − sl_buffer_atr × ATR, at least min_sl_atr × ATR
away; skipped if wider than max_sl_atr × ATR. Targets: rr1 R and rr2 R. SELL is the mirror.
Entry is at market on the next bar's open (the engine fills it).
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis import patterns
from app.analysis.context import attach_higher
from app.analysis.indicators import atr, ema, rsi
from app.analysis.structure import DOWN, UP, structure
from app.data.types import Timeframe
from app.strategies.base import BarContext, Reason, Strategy, Vote, register


@register
class TrendPullback(Strategy):
    name = "trend_pullback"
    timeframe: ClassVar[Timeframe] = "H1"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("H4",)
    warmup = 250

    class Params(Strategy.Params):
        ema_period: int = 50
        rsi_low: float = 40.0
        rsi_high: float = 55.0
        touch_atr: float = 0.1
        sl_buffer_atr: float = 0.5
        min_sl_atr: float = 0.5
        max_sl_atr: float = 3.0

    params: "TrendPullback.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        h1 = frames["H1"][["open", "high", "low", "close"]].copy()
        h1["ema"] = ema(h1["close"], p.ema_period)
        h1["rsi"] = rsi(h1["close"], 14)
        h1["atr"] = atr(h1, 14)
        st = structure(h1)
        h1["swing_low"] = st["last_swing_low"]
        h1["swing_high"] = st["last_swing_high"]
        h1["bull_pattern"] = patterns.bullish_engulfing(h1) | patterns.hammer(h1)
        h1["bear_pattern"] = patterns.bearish_engulfing(h1) | patterns.shooting_star(h1)

        h4 = frames["H4"][["open", "high", "low", "close"]].copy()
        h4["ema20"] = ema(h4["close"], 20)
        h4["ema50"] = ema(h4["close"], 50)
        h4["ema200"] = ema(h4["close"], 200)
        h4["trend"] = structure(h4)["trend"]
        return attach_higher(
            h1, "H1", h4, "H4", ["ema20", "ema50", "ema200", "trend", "close"], "h4_"
        )

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        p, f = self.params, features
        touch = p.touch_atr * f["atr"]
        up = (
            (f["h4_ema50"] > f["h4_ema200"])
            & (f["h4_trend"] == UP)
            & (f["low"] <= f["ema"] + touch)
            & (f["close"] > f["ema"])
            & (f["close"] > f["open"])
            & f["rsi"].between(p.rsi_low, p.rsi_high)
        )
        down = (
            (f["h4_ema50"] < f["h4_ema200"])
            & (f["h4_trend"] == DOWN)
            & (f["high"] >= f["ema"] - touch)
            & (f["close"] < f["ema"])
            & (f["close"] < f["open"])
            & f["rsi"].between(100 - p.rsi_high, 100 - p.rsi_low)
        )
        mask = np.array((up | down).to_numpy(dtype=bool))  # writable copy (pandas CoW)
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        close, open_, low, high = (ctx.get(k) for k in ("close", "open", "low", "high"))
        line, a, r = ctx.get("ema"), ctx.get("atr"), ctx.get("rsi")
        if np.isnan(a) or np.isnan(line) or np.isnan(r) or np.isnan(ctx.get("h4_ema200")):
            return None
        trend_up = ctx.get("h4_ema50") > ctx.get("h4_ema200") and ctx.get("h4_trend") == UP
        trend_down = ctx.get("h4_ema50") < ctx.get("h4_ema200") and ctx.get("h4_trend") == DOWN

        if (
            trend_up
            and low <= line + p.touch_atr * a
            and close > line
            and close > open_
            and p.rsi_low <= r <= p.rsi_high
        ):
            swing = ctx.get("swing_low")
            stop = min(
                close - p.min_sl_atr * a,
                (swing if not np.isnan(swing) else np.inf) - p.sl_buffer_atr * a,
            )
            return self._vote(
                "BUY", close, stop, a, r, bool(ctx.get("bull_pattern")), close > ctx.get("h4_ema20")
            )
        if (
            trend_down
            and high >= line - p.touch_atr * a
            and close < line
            and close < open_
            and 100 - p.rsi_high <= r <= 100 - p.rsi_low
        ):
            swing = ctx.get("swing_high")
            stop = max(
                close + p.min_sl_atr * a,
                (swing if not np.isnan(swing) else -np.inf) + p.sl_buffer_atr * a,
            )
            return self._vote(
                "SELL",
                close,
                stop,
                a,
                r,
                bool(ctx.get("bear_pattern")),
                close < ctx.get("h4_ema20"),
            )
        return None

    def _vote(
        self,
        direction: str,
        entry: float,
        stop: float,
        a: float,
        r: float,
        pattern: bool,
        momentum: bool,
    ) -> Vote | None:
        if not np.isfinite(stop) or abs(entry - stop) > self.params.max_sl_atr * a:
            return None
        stop = round(float(stop), 3)  # targets derive from the exact stop the vote carries
        up = direction == "BUY"
        reasons = [
            Reason("trend_up" if up else "trend_down", {"tf": "H4"}),
            Reason("pullback_ema", {"period": self.params.ema_period}),
            Reason("rsi_pullback", {"value": round(float(r), 1)}),
        ]
        if pattern:
            reasons.append(Reason("bullish_engulfing" if up else "bearish_engulfing"))
        confidence = 0.6 + (0.1 if pattern else 0.0) + (0.05 if momentum else 0.0)
        return Vote(
            direction="BUY" if up else "SELL",
            entry=float(entry),
            stop_loss=stop,
            take_profits=tuple(
                round(t, 3) for t in self.targets("BUY" if up else "SELL", entry, stop)
            ),
            confidence=round(confidence, 3),
            reasons=tuple(reasons),
        )
