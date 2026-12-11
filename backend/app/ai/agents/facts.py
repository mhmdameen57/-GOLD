"""The facts each agent sees, all known at the signal's bar close (nothing from the future).

regime  trend, last swings and volatility on M15/H1/H4/D1, the session, the strategy's style
news    economic events in the last 12 h and the next 6 h, recent headlines with sentiment,
        the dollar / real-yield readings
setup   the trade packet the AI trade review uses (app.ai.trader.build_packet): candles, ATR,
        RSI, EMA distances, structure and room on the entry timeframe, H1 and H4
risk    the paper account, the limits, open signals, this strategy's and the account's recent
        results, the spread and the time left in the session
"""

from datetime import datetime, timedelta
from typing import Any

import pandas as pd
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.indicators import atr
from app.analysis.market_structure import snapshot
from app.data.repository import latest_candles
from app.data.resample import candles_to_frame
from app.data.types import TF_DELTA, Timeframe, as_utc
from app.models.market import EconomicEvent, NewsItem
from app.models.signals import Signal
from app.signals.filters import trading_session
from app.strategies.base import Reason, Vote

LOOKBACK = 600  # candles per timeframe: enough for ATR100 and the structure snapshot
REGIME_TFS: tuple[Timeframe, ...] = ("M15", "H1", "H4", "D1")

# What kind of market each strategy needs: the regime agent judges the fit.
STYLES: dict[str, str] = {
    "london_breakout": "opening-range breakout (London session)",
    "ny_open_breakout": "opening-range breakout (New York session)",
    "daily_trend": "trend following on D1 (channel breakout)",
    "trend_pullback": "trend pullback (buy dips in an uptrend, sell rallies in a downtrend)",
    "squeeze_breakout": "volatility breakout after a squeeze",
    "news_momentum": "momentum after a news release",
    "sweep_bos": "reversal after a liquidity sweep and a break of structure",
    "sweep_reversal": "reversal after a liquidity sweep",
    "ict_sweep_ifvg": "reversal after a liquidity sweep (fair value gap)",
    "sr_bounce": "bounce from a support/resistance zone",
    "structure_bounce": "bounce from market structure in the trend direction",
    "rsi_divergence": "reversal on an RSI divergence",
    "ai_scalper": "zone bounce or sweep with the H1/H4 trend (M5 scalping)",
}


def vote_of(signal: Signal) -> Vote:
    """The signal's levels as a Vote, so the trade-review packet builder can be reused."""
    reasons = tuple(
        Reason(str(r.get("code")), dict(r.get("params") or {}))
        for r in (signal.reasons or {}).get("items", [])
    )
    return Vote(
        direction=signal.direction,  # type: ignore[arg-type]
        entry=float(signal.entry),
        stop_loss=float(signal.stop_loss),
        take_profits=tuple(float(t) for t in (signal.take_profits or {}).get("values", [])),
        confidence=float(signal.confidence),
        reasons=reasons,
    )


async def load_frames(
    session: AsyncSession, symbol: str, timeframes: set[Timeframe], upto: datetime
) -> dict[Timeframe, pd.DataFrame]:
    out: dict[Timeframe, pd.DataFrame] = {}
    for tf in timeframes:
        candles = await latest_candles(session, symbol, tf, to=upto, limit=LOOKBACK)
        if candles:
            out[tf] = candles_to_frame(candles)
    return out


def regime_facts(
    frames: dict[Timeframe, pd.DataFrame], signal: Signal, at: datetime
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "time_utc": at.isoformat(),
        "session": trading_session(at),
        "strategy": signal.strategy,
        "strategy_style": STYLES.get(signal.strategy, "unspecified"),
        "direction": signal.direction,
        "timeframes": {},
    }
    for tf in REGIME_TFS:
        df = frames.get(tf)
        if df is None or len(df) < 120:
            continue
        a14, a100 = atr(df, 14), atr(df, 100)
        close = float(df["close"].iloc[-1])
        last20 = df.iloc[-20:]
        snap = snapshot(df.iloc[-LOOKBACK:])
        out["timeframes"][tf] = {
            "trend": snap["trend"],
            "last_swings": [
                f"{w['label'] or w['kind']}@{w['price']:.2f}" for w in snap["swings"][-4:]
            ],
            "atr14": round(float(a14.iloc[-1]), 2),
            "atr_regime": round(float(a14.iloc[-1] / a100.iloc[-1]), 2),
            "range_20_bars_atr": round(
                float((last20["high"].max() - last20["low"].min()) / a14.iloc[-1]), 2
            ),
            "change_20_bars_atr": round(
                float((close - float(last20["close"].iloc[0])) / a14.iloc[-1]), 2
            ),
        }
    return out


async def news_facts(
    session: AsyncSession, signal: Signal, at: datetime, macro: dict[str, Any] | None
) -> dict[str, Any]:
    events = (
        await session.scalars(
            select(EconomicEvent)
            .where(
                EconomicEvent.time >= at - timedelta(hours=12),
                EconomicEvent.time <= at + timedelta(hours=6),
                EconomicEvent.impact.in_(("high", "medium")),
            )
            .order_by(EconomicEvent.time)
            .limit(30)
        )
    ).all()
    news = (
        await session.scalars(
            select(NewsItem)
            .where(NewsItem.published_at >= at - timedelta(hours=12), NewsItem.published_at <= at)
            .order_by(NewsItem.published_at.desc())
            .limit(40)
        )
    ).all()
    # The most relevant first when the sentiment model has scored them, newest otherwise.
    news = sorted(news, key=lambda n: -(n.relevance or 0))[:12]

    def minutes(t: datetime) -> int:
        return round((as_utc(t) - at).total_seconds() / 60)

    return {
        "time_utc": at.isoformat(),
        "direction": signal.direction,
        "expected_holding": f"up to {_holding(signal)}",
        "events": [
            {
                "minutes_from_now": minutes(e.time),
                "country": e.country,
                "title": e.title,
                "impact": e.impact,
                "actual": e.actual,
                "forecast": e.forecast,
                "previous": e.previous,
            }
            for e in events
        ],
        "headlines": [
            {
                "minutes_ago": -minutes(n.published_at),
                "source": n.source,
                "title": n.title[:200],
                "sentiment": None if n.sentiment is None else round(n.sentiment, 2),
            }
            for n in news
        ],
        "macro": macro,
    }


def _holding(signal: Signal) -> str:
    """A rough holding horizon for the news agent: four entry bars, at least an hour."""
    bars = TF_DELTA[signal.timeframe] * 4  # type: ignore[index]
    return f"{max(bars, timedelta(hours=1)).total_seconds() / 3600:.0f} h"


async def risk_facts(
    session: AsyncSession,
    redis: Redis,
    signal: Signal,
    at: datetime,
    settings: Any,
    account: Any,
) -> dict[str, Any]:
    from app.signals.account import PAPER_STATUSES

    open_rows = (
        await session.scalars(
            select(Signal).where(Signal.status.in_(PAPER_STATUSES), Signal.id != signal.id)
        )
    ).all()
    done = select(Signal.result_r).where(
        Signal.outcome.not_in(("pending", "none")), Signal.result_r.is_not(None)
    )
    mine = (
        await session.scalars(
            done.where(Signal.strategy == signal.strategy)
            .order_by(Signal.outcome_at.desc())
            .limit(10)
        )
    ).all()
    everyone = (await session.scalars(done.order_by(Signal.outcome_at.desc()).limit(10))).all()
    try:
        spread_raw = await redis.get(f"market:spread:{signal.symbol}")
        spread = float(spread_raw) if spread_raw else None
    except Exception:
        spread = None
    balance = float(account.balance) if account else None
    daily_limit = float(settings.daily_loss_limit_percent)
    used = (
        round(max(0.0, -float(account.realized_today)) / balance * 100, 2)
        if account and balance
        else None
    )
    return {
        "time_utc": at.isoformat(),
        "session": trading_session(at),
        "minutes_to_session_end": _minutes_to_session_end(at),
        "direction": signal.direction,
        "strategy": signal.strategy,
        "risk_percent_per_trade": float(settings.risk_percent),
        "daily_loss_limit_percent": daily_limit,
        "daily_loss_used_percent": used,
        "max_open_trades": int(settings.max_open_trades),
        "open_positions": [
            {"strategy": r.strategy, "direction": r.direction, "timeframe": r.timeframe}
            for r in open_rows
        ],
        "floating_pnl": float(account.floating) if account else None,
        "strategy_last_results_r": [round(float(r), 2) for r in mine if r is not None],
        "account_last_results_r": [round(float(r), 2) for r in everyone if r is not None],
        "spread": spread,
        "stop_distance": round(abs(float(signal.entry) - float(signal.stop_loss)), 2),
    }


def _minutes_to_session_end(at: datetime) -> int:
    """Sessions in UTC as app.signals.filters.trading_session defines them: London 07–12,
    New York 12–21, Asia the rest."""
    hour = at.hour + at.minute / 60
    end = 12 if 7 <= hour < 12 else 21 if 12 <= hour < 21 else (7 if hour < 7 else 31)
    return round((end - hour) * 60)


__all__ = [
    "REGIME_TFS",
    "STYLES",
    "load_frames",
    "news_facts",
    "regime_facts",
    "risk_facts",
    "vote_of",
]
