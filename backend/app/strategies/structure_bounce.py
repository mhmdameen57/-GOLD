"""Bounce from support/resistance zones, in the direction the structure allows.

Hypothesis: a price zone where several swings turned (support/resistance) holds resting orders;
a rejection there — price trades into the zone and closes back out of it — continues when the
market structure agrees: buy at support in an uptrend or a sideways market (range floor), sell at
resistance in a downtrend or a sideways market (range ceiling). Never against the trend.

Structure (app.analysis.market_structure, all causal): ATR zigzag swings, trend up/down/sideways,
zones from clustered swings with >= min_touches.
BUY on the bar that just closed when:
  touch      low <= support zone top (the bar reached the zone)
  hold       low >= zone bottom - pierce_atr x ATR (not broken through) and close > zone top
  rejection  close in the top `close_pos_min` of the bar's range
  structure  trend is up, or sideways when `allow_sideways`
  room       the next resistance zone (if any) is at least rr1 x risk away
Stop: min(low, zone bottom) - sl_buffer_atr x ATR. SELL mirrors at resistance.
"""

from collections.abc import Callable
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.indicators import atr
from app.analysis.market_structure import DOWN, UP, analyze_structure
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register


@register
class StructureBounce(Strategy):
    name = "structure_bounce"
    timeframe: ClassVar[Timeframe] = "H1"
    warmup = 300
    ttl_bars = 1
    engine_overrides: ClassVar[dict[str, Any]] = {"exit_mode": "partial", "partial_fraction": 0.5}

    class Params(Strategy.Params):
        swing_atr: float = 1.5
        zone_atr: float = 0.3
        max_age: int = 500
        min_touches: int = 2
        pierce_atr: float = 0.3
        close_pos_min: float = 0.6
        allow_sideways: bool = True
        sl_buffer_atr: float = 0.2
        check_room: bool = True
        assumed_spread: float = 0.35
        max_cost_r: float = 0.1
        rr1: float = 1.5
        rr2: float = 3.0

    params: "StructureBounce.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        p = self.params
        f = frames[self.timeframe][["open", "high", "low", "close"]].copy()
        f["atr"] = atr(f, 14)
        st = analyze_structure(
            f,
            swing_atr=p.swing_atr,
            zone_atr=p.zone_atr,
            max_age=p.max_age,
            min_touches=p.min_touches,
        )
        f = f.join(st)
        h, lo, c, a = (f[k] for k in ("high", "low", "close", "atr"))
        pos = (c - lo) / (h - lo).where(h > lo)
        # Zones as they stood at the previous close: the bar being judged must not move them.
        sup_top, sup_bot = f["sup_top"].shift(1), f["sup_bottom"].shift(1)
        res_top, res_bot = f["res_top"].shift(1), f["res_bottom"].shift(1)
        trend = f["trend"]
        buy_trend = (trend == UP) | ((trend == 0) & p.allow_sideways)
        sell_trend = (trend == DOWN) | ((trend == 0) & p.allow_sideways)
        buy = (
            (lo <= sup_top)
            & (lo >= sup_bot - p.pierce_atr * a)
            & (c > sup_top)
            & (pos >= p.close_pos_min)
            & buy_trend
        )
        sell = (
            (h >= res_bot)
            & (h <= res_top + p.pierce_atr * a)
            & (c < res_bot)
            & (pos <= 1 - p.close_pos_min)
            & sell_trend
        )
        f["sig_dir"] = np.where(buy & ~sell, 1, np.where(sell & ~buy, -1, 0)).astype(np.int8)
        f["zone_edge"] = np.where(f["sig_dir"] > 0, np.minimum(lo, sup_bot), np.maximum(h, res_top))
        f["room_up"] = res_bot.where(res_bot > c)  # next resistance above a BUY
        f["room_down"] = sup_top.where(sup_top < c)
        return f

    def _ok(self, get: Callable[[str], Any]) -> Any:
        return get("sig_dir") != 0

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(self._ok(features.__getitem__).fillna(False).to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        if not bool(self._ok(ctx.get)):
            return None
        a, edge = ctx.get("atr"), ctx.get("zone_edge")
        if np.isnan(a) or np.isnan(edge):
            return None
        close = float(ctx.get("close"))
        direction: Direction = "BUY" if ctx.get("sig_dir") > 0 else "SELL"
        sign = 1 if direction == "BUY" else -1
        stop = round(float(edge) - sign * p.sl_buffer_atr * a, 3)
        risk = sign * (close - stop)
        if risk <= 0 or risk < p.assumed_spread / p.max_cost_r:
            return None
        if p.check_room:
            nxt = ctx.get("room_up" if direction == "BUY" else "room_down")
            if not np.isnan(nxt) and sign * (float(nxt) - close) < p.rr1 * risk:
                return None  # the opposite zone is closer than the first target
        trend = int(ctx.get("trend"))
        touches = int(
            np.nan_to_num(ctx.get("sup_touches" if direction == "BUY" else "res_touches"))
        )
        return Vote(
            direction=direction,
            entry=close,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, close, stop)),
            confidence=0.6,
            reasons=(
                Reason(
                    "support_touch" if direction == "BUY" else "resistance_touch",
                    {"touches": touches},
                ),
                Reason(
                    {UP: "trend_up", DOWN: "trend_down"}.get(trend, "trend_sideways"),
                    {"tf": self.timeframe},
                ),
            ),
        )
