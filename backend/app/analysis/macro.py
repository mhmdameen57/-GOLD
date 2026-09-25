"""Macro score for gold in [-1, 1] (positive = supportive of gold), P6-T05.

Components (fixed a priori, not fitted — so any backtest of them is out of sample):
  dollar      DTWEXBGS change over 20 observations; +2 % → about -0.76 (tanh(ch / 2 %)), sign
              flipped: a rising dollar weighs on gold
  real yield  DFII10 change over 20 observations; +25 bp → about -0.76 (tanh(Δ / 0.25)),
              sign flipped: rising real yields weigh on gold
  news        relevance-weighted news sentiment of the last 24 h (AI, P6-T02), when available
score = weighted mean of the available components (weights 0.4 / 0.4 / 0.2), clipped to [-1, 1].

No lookahead: an observation counts only from the moment it was published — DFII10 the next
day (FRED updates in the US evening), DTWEXBGS about a week later (H.10 is released weekly on
Mondays for the previous week), so each observation is usable from date + PUBLICATION_LAG.

The engine shifts confidence by at most ±10 % with it only when MACRO_FILTER_ENABLED is on — off by
default until docs/reports/macro-score.md shows it improves results.
"""

from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.market import MacroSeries

DOLLAR, REAL_YIELD = "DTWEXBGS", "DFII10"
PUBLICATION_LAG = {DOLLAR: timedelta(days=10), REAL_YIELD: timedelta(days=2)}
WINDOW = 20
DOLLAR_SCALE = 0.02  # 2 % in 20 observations
REAL_SCALE = 0.25  # 25 bp
WEIGHTS = {"dollar": 0.4, "real_yield": 0.4, "news": 0.2}


def component_series(dollar: pd.Series, real: pd.Series) -> pd.DataFrame:
    """Per publication time: the dollar and real-yield components (gold-positive sign).

    `dollar` / `real` are indexed by observation date (any order)."""
    out = []
    for name, series, lag in (
        ("dollar", dollar, PUBLICATION_LAG[DOLLAR]),
        ("real_yield", real, PUBLICATION_LAG[REAL_YIELD]),
    ):
        s = series.sort_index().astype(float)
        change = (
            s.pct_change(WINDOW) / DOLLAR_SCALE if name == "dollar" else s.diff(WINDOW) / REAL_SCALE
        )
        comp = -np.tanh(change)
        idx = pd.DatetimeIndex(pd.to_datetime(s.index))
        idx = (idx.tz_localize("UTC") if idx.tz is None else idx) + lag
        out.append(pd.Series(comp.to_numpy(), index=idx, name=name).dropna())
    frame = pd.concat(out, axis=1).sort_index().ffill()
    frame.index.name = "available_at"
    return frame


def combine(dollar: float | None, real: float | None, news: float | None) -> float:
    parts = {"dollar": dollar, "real_yield": real, "news": news}
    used = {k: v for k, v in parts.items() if v is not None and not np.isnan(v)}
    if not used:
        return 0.0
    total = sum(WEIGHTS[k] for k in used)
    return float(np.clip(sum(WEIGHTS[k] * v for k, v in used.items()) / total, -1, 1))


def score_at(components: pd.DataFrame, times: pd.DatetimeIndex) -> pd.Series:
    """Macro score (without news) known at each of `times` — for backtests."""
    if components.empty:
        return pd.Series(0.0, index=times)
    aligned = components.reindex(components.index.union(times)).ffill().reindex(times)
    return pd.Series(
        [
            combine(d, r, None)
            for d, r in zip(aligned["dollar"], aligned["real_yield"], strict=True)
        ],
        index=times,
    )


async def load_components(session: AsyncSession, at: datetime) -> pd.DataFrame:
    since = (at - timedelta(days=120)).date()
    rows = (
        await session.execute(
            select(MacroSeries.series_id, MacroSeries.date, MacroSeries.value).where(
                MacroSeries.series_id.in_((DOLLAR, REAL_YIELD)), MacroSeries.date >= since
            )
        )
    ).all()
    data: dict[str, dict[Any, float]] = {DOLLAR: {}, REAL_YIELD: {}}
    for sid, d, v in rows:
        data[sid][d] = v
    if len(data[DOLLAR]) <= WINDOW or len(data[REAL_YIELD]) <= WINDOW:
        return pd.DataFrame(columns=["dollar", "real_yield"])
    return component_series(pd.Series(data[DOLLAR]), pd.Series(data[REAL_YIELD]))


async def macro_details(session: AsyncSession, at: datetime) -> dict[str, Any]:
    """Score and its parts as known at `at` (market card, signal record, report)."""
    from app.ai.sentiment import sentiment_summary

    comps = await load_components(session, at)
    ts = pd.Timestamp(at)
    known = comps[comps.index <= ts] if not comps.empty else comps
    dollar = float(known["dollar"].dropna().iloc[-1]) if len(known.get("dollar", [])) else None
    real = (
        float(known["real_yield"].dropna().iloc[-1]) if len(known.get("real_yield", [])) else None
    )
    news = await sentiment_summary(session, at)
    news_score = news["score"] if news else None
    return {
        "score": round(combine(dollar, real, news_score), 3),
        "dollar": round(dollar, 3) if dollar is not None else None,
        "real_yield": round(real, 3) if real is not None else None,
        "news": news_score,
    }


async def macro_score(session: AsyncSession, at: datetime) -> float:
    return float((await macro_details(session, at))["score"])
