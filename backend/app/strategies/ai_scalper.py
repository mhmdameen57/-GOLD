"""AI scalper (M5): structure setups proposed by rules, approved and sized by the AI reviewer.

The deterministic part finds candidate scalps in the London / New York kill zones:
  BUY   a bar that touches a support zone (>= 2 swings, not pierced by more than pierce_atr x
        ATR) and closes back above it, or sweeps the lowest low of the last swing_lookback bars
        and closes back above it — while neither the H1 nor the H4 structure is a downtrend
  SELL  the mirror at resistance / above the last swing high, while neither H1 nor H4 is up
Stop: the touched edge (or sweep low) - sl_buffer_atr x ATR. Targets 1 R and 2.5 R.

The vote's confidence is 0.5 — below the engine's 0.6 threshold — and its reasons include
`ai_pending`: it is only a proposal. The engine passes it to app.ai.trader.review_vote, which
approves (setting the confidence and adjusting the levels within guardrails) or skips. Without
an AI provider the strategy therefore never trades. A backtest of this strategy measures the
setups *without* the AI decision (the baseline the model has to beat; see
docs/research/ai-scalper.md).

Exits (engine_overrides): half at target 1 and stop to break-even; live, the rest has no
fixed target at the broker and the stop trails 1 R behind price (trail_after_tp1), while the
backtest takes it at target 2. A trade that has not reached target 1 within time_stop_bars is
closed; at most max_trades_per_day.
"""

from collections.abc import Callable
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.context import attach_higher
from app.analysis.indicators import atr
from app.analysis.market_structure import DOWN, UP, analyze_structure
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

KILLZONE_HOURS = frozenset({7, 8, 9, 12, 13, 14, 15})
PROVISIONAL_CONFIDENCE = 0.5


@register
class AIScalper(Strategy):
    name = "ai_scalper"
    timeframe: ClassVar[Timeframe] = "M5"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("H1", "H4")
    needs_ai = True
    demo_forward_test = True
    trail_after_tp1 = True
    warmup = 300
    ttl_bars = 1
    engine_overrides: ClassVar[dict[str, Any]] = {
        "exit_mode": "partial",
        "partial_fraction": 0.5,
        "time_stop_bars": 24,
        "max_trades_per_day": 6,
    }

    class Params(Strategy.Params):
        swing_atr: float = 1.5
        zone_atr: float = 0.3
        min_touches: int = 2
        pierce_atr: float = 0.3
        swing_lookback: int = 12
        sl_buffer_atr: float = 0.15
        killzones: bool = True
        assumed_spread: float = 0.35
        max_cost_r: float = 0.15
        rr1: float = 1.0
        rr2: float = 2.5

    params: "AIScalper.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        f = frames[self.timeframe][["open", "high", "low", "close"]].copy()
        f["atr"] = atr(f, 14)
        st = analyze_structure(
            f, swing_atr=p.swing_atr, zone_atr=p.zone_atr, min_touches=p.min_touches
        )
        f = f.join(st[["sup_top", "sup_bottom", "res_top", "res_bottom", "trend"]])
        h1 = frames["H1"][["open", "high", "low", "close"]].copy()
        h1["h1_trend"] = analyze_structure(h1, swing_atr=p.swing_atr)["trend"].astype(float)
        f = attach_higher(f, self.timeframe, h1, "H1", ["h1_trend"], "")
        h4 = frames["H4"][["open", "high", "low", "close"]].copy()
        h4["h4_trend"] = analyze_structure(h4, swing_atr=p.swing_atr)["trend"].astype(float)
        f = attach_higher(f, self.timeframe, h4, "H4", ["h4_trend"], "")
        h, lo, c, a = (f[k] for k in ("high", "low", "close", "atr"))
        sup_top, sup_bot = f["sup_top"].shift(1), f["sup_bottom"].shift(1)
        res_top, res_bot = f["res_top"].shift(1), f["res_bottom"].shift(1)
        swing_low = lo.rolling(p.swing_lookback).min().shift(1)
        swing_high = h.rolling(p.swing_lookback).max().shift(1)
        buy_touch = (lo <= sup_top) & (lo >= sup_bot - p.pierce_atr * a) & (c > sup_top)
        buy_sweep = (lo < swing_low) & (c > swing_low)
        sell_touch = (h >= res_bot) & (h <= res_top + p.pierce_atr * a) & (c < res_bot)
        sell_sweep = (h > swing_high) & (c < swing_high)
        # Never against the H1 or H4 structure (the reviewer rejected those anyway).
        buy = (buy_touch | buy_sweep) & (f["h1_trend"] != DOWN) & (f["h4_trend"] != DOWN)
        sell = (sell_touch | sell_sweep) & (f["h1_trend"] != UP) & (f["h4_trend"] != UP)
        f["sig_dir"] = np.where(buy & ~sell, 1, np.where(sell & ~buy, -1, 0)).astype(np.int8)
        f["setup"] = np.where(
            buy_touch, "support_touch", np.where(sell_touch, "resistance_touch", "sweep")
        )
        buy_edge = np.where(buy_touch, np.minimum(lo, sup_bot), lo)
        sell_edge = np.where(sell_touch, np.maximum(h, res_top), h)
        f["edge"] = np.where(f["sig_dir"] > 0, buy_edge, sell_edge)
        hours = f.index.hour
        f["tradable"] = (
            np.isin(hours, list(KILLZONE_HOURS)) if p.killzones else np.ones(len(f), dtype=bool)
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
        a, edge = ctx.get("atr"), ctx.get("edge")
        if np.isnan(a) or np.isnan(edge):
            return None
        close = float(ctx.get("close"))
        direction: Direction = "BUY" if ctx.get("sig_dir") > 0 else "SELL"
        sign = 1 if direction == "BUY" else -1
        stop = round(float(edge) - sign * p.sl_buffer_atr * a, 3)
        risk = sign * (close - stop)
        if risk <= 0 or risk < p.assumed_spread / p.max_cost_r:
            return None
        setup = str(ctx.get("setup"))
        trend = int(ctx.get("h1_trend")) if not np.isnan(ctx.get("h1_trend")) else 0
        first = (
            Reason("ltf_sweep", {"side": "low" if direction == "BUY" else "high"})
            if setup == "sweep"
            else Reason(setup, {"touches": p.min_touches})
        )
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, stop)),
            confidence=PROVISIONAL_CONFIDENCE,
            reasons=(
                first,
                Reason(
                    {UP: "trend_up", DOWN: "trend_down"}.get(trend, "trend_sideways"), {"tf": "H1"}
                ),
                Reason("ai_pending", {}),
            ),
        )
