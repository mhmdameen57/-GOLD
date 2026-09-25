"""Momentum after major US releases (news school, docs/research/trading-schools.md).

Hypothesis (declared before testing): gold is repriced by CPI, the jobs report (NFP) and FOMC
decisions, and the market needs time to absorb them — the direction of the first 15 minutes
after the release tends to continue for hours. We do not race the release itself (spread, slip,
our ~1 s latency): we act on the close of the first M15 bar after it.

On the M15 bar that starts exactly at a release time (08:30 ET for CPI/NFP, 14:00 ET for FOMC,
from official sources — app.data.releases):
  1. its body (close − open) must be at least min_impulse_atr × the D1 ATR(14): a real reaction,
  2. the direction of that body is the trade's direction.
Stop: beyond that bar's opposite extreme + sl_buffer_atr × D1 ATR. Targets rr1 R / rr2 R.
The FOMC press conference (30 min after the statement) falls inside the trade: part of the test.

Live note: the engine's news filter rejects signals within ±N minutes of high-impact events.
This strategy trades exactly there, so it needs an exemption before it could ever be enabled.
"""

from typing import Any, ClassVar

import numpy as np
import pandas as pd

from app.analysis.context import attach_higher
from app.analysis.indicators import atr
from app.data.events import EVENTS_KEY
from app.data.types import Timeframe
from app.strategies.base import BarContext, Direction, Reason, Strategy, Vote, register

LABELS = {"cpi": "CPI", "nfp": "NFP", "fomc": "FOMC"}
KIND_CODES = {"cpi": 1, "nfp": 2, "fomc": 3}  # numeric so the feature column stays float


@register
class NewsMomentum(Strategy):
    name = "news_momentum"
    timeframe: ClassVar[Timeframe] = "M15"
    higher_timeframes: ClassVar[tuple[Timeframe, ...]] = ("D1",)
    needs_events = True
    warmup = 96
    ttl_bars = 1

    class Params(Strategy.Params):
        kinds: str = "cpi,nfp,fomc"
        min_impulse_atr: float = 0.1
        sl_buffer_atr: float = 0.1
        rr1: float = 1.5
        rr2: float = 3.0

    params: "NewsMomentum.Params"

    def prepare(self, frames: dict[Timeframe, pd.DataFrame]) -> pd.DataFrame:
        m15 = frames["M15"][["open", "high", "low", "close"]].copy()
        events = frames.get(EVENTS_KEY)
        wanted = {k.strip() for k in self.params.kinds.split(",") if k.strip()}
        codes = pd.Series(np.nan, index=m15.index)
        if events is not None and len(events):
            chosen = events[events["kind"].isin(wanted)]
            codes = (
                chosen["kind"]
                .map(KIND_CODES)
                .groupby(level=0)
                .first()
                .reindex(m15.index)  # exact bar start = release time
                .astype(float)
            )
        m15["event"] = codes.to_numpy()
        d1 = frames["D1"][["open", "high", "low", "close"]].copy()
        d1["atr"] = atr(d1, 14)
        return attach_higher(m15, "M15", d1, "D1", ["atr"], "d1_")

    def candidates(self, features: pd.DataFrame) -> "np.ndarray[Any, np.dtype[np.bool_]]":
        mask = np.array(features["event"].notna().to_numpy(dtype=bool))
        mask[: self.warmup] = False
        return mask

    def evaluate(self, ctx: BarContext) -> Vote | None:
        p = self.params
        event, a = ctx.get("event"), ctx.get("d1_atr")
        if np.isnan(event) or np.isnan(a):
            return None
        o, c = float(ctx.get("open")), float(ctx.get("close"))
        body = c - o
        if abs(body) < p.min_impulse_atr * a:
            return None
        buffer = p.sl_buffer_atr * a
        direction: Direction
        if body > 0:
            direction, stop = "BUY", float(ctx.get("low")) - buffer
        else:
            direction, stop = "SELL", float(ctx.get("high")) + buffer
        stop = round(stop, 3)
        kind = next(k for k, v in KIND_CODES.items() if v == int(event))
        return Vote(
            direction=direction,
            entry=c,
            stop_loss=stop,
            take_profits=tuple(round(t, 3) for t in self.targets(direction, c, stop)),
            confidence=0.62,
            reasons=(Reason("news_momentum", {"event": LABELS[kind]}),),
        )
