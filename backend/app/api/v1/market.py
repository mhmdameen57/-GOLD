"""GET /candles and GET /events (P1-T11).

Candle JSON matches the frontend mock (times in UNIX seconds).
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import RedisDep
from app.config import get_settings
from app.data.repository import latest_candles
from app.data.types import Timeframe, as_utc
from app.db import get_session
from app.models.market import EconomicEvent

router = APIRouter(tags=["market"])

MAX_CANDLES = 5000


class CandleOut(BaseModel):
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


class CandlesResponse(BaseModel):
    symbol: str
    timeframe: Timeframe
    candles: list[CandleOut]


def _ts(value: int | None) -> datetime | None:
    return datetime.fromtimestamp(value, UTC) if value is not None else None


@router.get("/candles", response_model=CandlesResponse)
async def get_candles(
    session: Annotated[AsyncSession, Depends(get_session)],
    tf: Timeframe = "H1",
    to: Annotated[int | None, Query(ge=0, description="UNIX seconds, inclusive")] = None,
    from_: Annotated[int | None, Query(alias="from", ge=0, description="UNIX seconds")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_CANDLES)] = 500,
    symbol: str | None = None,
) -> CandlesResponse:
    sym = symbol or get_settings().symbol
    candles = await latest_candles(session, sym, tf, to=_ts(to), start=_ts(from_), limit=limit)
    return CandlesResponse(
        symbol=sym,
        timeframe=tf,
        candles=[
            CandleOut(
                time=int(c.time.timestamp()),
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
            )
            for c in candles
        ],
    )


class EventOut(BaseModel):
    id: int
    time: datetime
    country: str
    title: str
    impact: Literal["low", "medium", "high", "holiday"]
    actual: str | None
    forecast: str | None
    previous: str | None


class EventsResponse(BaseModel):
    items: list[EventOut]


@router.get("/events", response_model=EventsResponse)
async def get_events(
    session: Annotated[AsyncSession, Depends(get_session)],
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    impact: Literal["low", "medium", "high", "holiday"] | None = None,
    country: Annotated[str | None, Query(max_length=3)] = None,
) -> EventsResponse:
    now = datetime.now(UTC)
    start = as_utc(from_) if from_ else now - timedelta(days=1)
    end = as_utc(to) if to else now + timedelta(days=7)
    stmt = select(EconomicEvent).where(EconomicEvent.time >= start, EconomicEvent.time <= end)
    if impact:
        stmt = stmt.where(EconomicEvent.impact == impact)
    if country:
        stmt = stmt.where(EconomicEvent.country == country.upper())
    rows = await session.scalars(stmt.order_by(EconomicEvent.time).limit(500))
    return EventsResponse(
        items=[
            EventOut(
                id=r.id,
                time=as_utc(r.time),
                country=r.country,
                title=r.title,
                impact=r.impact,
                actual=r.actual,
                forecast=r.forecast,
                previous=r.previous,
            )
            for r in rows
        ]
    )


# --- Indicators & levels (P2) -------------------------------------------------------------

INDICATOR_WARMUP = 300  # extra candles so EMA200 etc. are warmed up on the first returned bar


class IndicatorsResponse(BaseModel):
    symbol: str
    timeframe: Timeframe
    columns: list[str]
    rows: list[list[float | None]]  # [time, col1, col2, …]; NaN → null


@router.get("/indicators", response_model=IndicatorsResponse)
async def get_indicators(
    session: Annotated[AsyncSession, Depends(get_session)],
    tf: Timeframe = "H1",
    to: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_CANDLES)] = 500,
) -> IndicatorsResponse:
    from app.analysis.indicators import compute_all
    from app.data.resample import candles_to_frame

    sym = get_settings().symbol
    candles = await latest_candles(session, sym, tf, to=_ts(to), limit=limit + INDICATOR_WARMUP)
    if not candles:
        return IndicatorsResponse(symbol=sym, timeframe=tf, columns=["time"], rows=[])
    frame = compute_all(candles_to_frame(candles)).iloc[-limit:]
    cols = [c for c in frame.columns if c not in ("open", "high", "low", "close", "volume")]
    values = frame[cols].round(4).astype(object).where(frame[cols].notna(), None)
    rows = [
        [int(t.timestamp()), *row]
        for t, row in zip(frame.index, values.itertuples(index=False, name=None), strict=True)
    ]
    return IndicatorsResponse(symbol=sym, timeframe=tf, columns=["time", *cols], rows=rows)


class LevelOut(BaseModel):
    price: float
    touches: int
    kind: Literal["support", "resistance"]
    first_touch: datetime
    last_touch: datetime


class LevelsResponse(BaseModel):
    timeframe: Timeframe
    levels: list[LevelOut]
    pivots: dict[str, dict[str, float]]


@router.get("/levels", response_model=LevelsResponse)
async def get_levels(
    session: Annotated[AsyncSession, Depends(get_session)], tf: Timeframe = "H4"
) -> LevelsResponse:
    from app.analysis.indicators import atr
    from app.analysis.levels import find_levels, pivot_points
    from app.data.resample import candles_to_frame

    sym = get_settings().symbol
    pivots: dict[str, dict[str, float]] = {}
    for name, ptf in (("daily", "D1"), ("weekly", "W1")):
        # The newest candle may still be forming: pivots use the previous completed one.
        prev = await latest_candles(session, sym, ptf, limit=2)  # type: ignore[arg-type]
        if len(prev) == 2:
            p = prev[0]
            pivots[name] = {k: round(v, 3) for k, v in pivot_points(p.high, p.low, p.close).items()}

    candles = await latest_candles(session, sym, tf, limit=500)
    if len(candles) < 30:
        return LevelsResponse(timeframe=tf, levels=[], pivots=pivots)
    frame = candles_to_frame(candles)
    atr_value = float(atr(frame, 14).iloc[-1])
    levels = find_levels(frame, atr_value)
    return LevelsResponse(
        timeframe=tf,
        levels=[LevelOut(**lv.__dict__) for lv in levels],
        pivots=pivots,
    )


@router.get("/market/structure")
async def get_structure(
    session: Annotated[AsyncSession, Depends(get_session)],
    tf: Timeframe = "H1",
    swing_atr: Annotated[float, Query(ge=0.5, le=5)] = 1.5,
) -> dict[str, Any]:
    """Swings (HH/HL/LH/LL), support/resistance zones and the trend state for the chart
    (app.analysis.market_structure; the same algorithm as the structure_bounce strategy)."""
    from app.analysis.market_structure import snapshot
    from app.data.resample import candles_to_frame

    candles = await latest_candles(session, get_settings().symbol, tf, limit=1000)
    if len(candles) < 50:
        return {"timeframe": tf, "trend": None, "swings": [], "zones": []}
    return {"timeframe": tf, **snapshot(candles_to_frame(candles), swing_atr=swing_atr)}


# --- Market status (P4-T14 dashboard card) ---------------------------------------------------

TREND_NAMES = {1: "up", -1: "down", 0: "range"}


async def _redis_value(key: str) -> str | None:
    """Best effort: the status card still renders from the database when Redis is down."""
    from redis.exceptions import RedisError

    from app.redis_client import get_redis

    try:
        value = await get_redis().get(key)
    except (RedisError, OSError):
        return None
    return str(value) if value is not None else None


async def _watch_levels(session: AsyncSession, symbol: str, now: datetime) -> dict[str, Any]:
    """What the enabled strategies are watching right now, for the dashboard chart.

    london_breakout: today's Asian range (known once the session has closed) and the window in
    which a close outside it becomes a signal. Other strategies have no fixed levels to draw."""
    from app.data.repository import load_candles
    from app.signals.config import load_configs
    from app.strategies import LondonBreakout

    out: dict[str, Any] = {"levels": [], "window": None}
    config = (await load_configs(session)).get("london_breakout")
    if config is None or not config.enabled:
        return out
    p = LondonBreakout.Params(**(config.params or {}))
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    out["window"] = {
        "strategy": "london_breakout",
        "from": (day + timedelta(hours=p.window_start)).isoformat(),
        "to": (day + timedelta(hours=p.window_end)).isoformat(),
    }
    if now < day + timedelta(hours=p.asia_end):
        return out  # the range is still forming
    bars = await load_candles(
        session,
        symbol,
        "M15",
        day + timedelta(hours=p.asia_start),
        day + timedelta(hours=p.asia_end),
    )
    if bars:
        out["levels"] = [
            {
                "strategy": "london_breakout",
                "kind": "asia_high",
                "price": max(b.high for b in bars),
            },
            {"strategy": "london_breakout", "kind": "asia_low", "price": min(b.low for b in bars)},
        ]
    return out


@router.get("/market/status")
async def get_market_status(
    session: Annotated[AsyncSession, Depends(get_session)], redis: RedisDep
) -> dict[str, Any]:
    import json

    from app.ai.sentiment import sentiment_summary
    from app.analysis.indicators import atr
    from app.analysis.macro import macro_details
    from app.analysis.structure import structure
    from app.core.events import DATA_STALE_KEY
    from app.data.market_hours import is_market_open
    from app.data.resample import candles_to_frame
    from app.data.watchdog import recent_candle_gap
    from app.signals.filters import trading_session

    sym = get_settings().symbol
    now = datetime.now(UTC)
    trend: dict[str, str | None] = {}
    frames = {}
    for tf in ("D1", "H4", "H1"):
        candles = await latest_candles(session, sym, tf, limit=300)
        if len(candles) < 20:
            trend[tf] = None
            continue
        frames[tf] = frame = candles_to_frame(candles)
        trend[tf] = TREND_NAMES[int(structure(frame)["trend"].iloc[-1])]

    volatility: dict[str, Any] = {"atr_h1": None, "level": None}
    if "H1" in frames:
        series = atr(frames["H1"], 14).dropna()
        if len(series) > 20:
            current, typical = float(series.iloc[-1]), float(series.iloc[-100:].median())
            ratio = current / typical if typical else 1.0
            volatility = {
                "atr_h1": round(current, 2),
                "level": "high" if ratio > 1.3 else "low" if ratio < 0.75 else "normal",
            }

    macro = await macro_details(session, now)
    event = await session.scalar(
        select(EconomicEvent)
        .where(EconomicEvent.time >= now, EconomicEvent.impact == "high")
        .order_by(EconomicEvent.time)
        .limit(1)
    )
    quote_raw = await _redis_value(f"market:quote:{sym}")
    quote = json.loads(quote_raw) if quote_raw else None
    spread = await _redis_value(f"market:spread:{sym}")
    last_close = frames["H1"]["close"].iloc[-1] if "H1" in frames else None
    return {
        "watch": await _watch_levels(session, sym, now),
        "symbol": sym,
        "market_open": is_market_open(now),
        "session": trading_session(now),
        "last_price": (
            round((quote["bid"] + quote["ask"]) / 2, 2)
            if quote
            else (round(float(last_close), 2) if last_close is not None else None)
        ),
        "last_candle_at": frames["H1"].index[-1].isoformat() if "H1" in frames else None,
        "trend": trend,
        "volatility": volatility,
        "spread": float(spread) if spread else None,
        "next_event": (
            {
                "title": event.title,
                "country": event.country,
                "impact": event.impact,
                "time": as_utc(event.time).isoformat(),
            }
            if event
            else None
        ),
        "sentiment": await sentiment_summary(session, now),  # None until headlines are scored
        "macro_score": macro["score"],
        "macro": {**macro, "applied": get_settings().macro_filter_enabled},
        "data_stale": await _redis_value(DATA_STALE_KEY) is not None,
        # Ticks can be live while hours of candles are still missing (backfill after a sleep):
        # then trends, levels and indicators above are computed on incomplete history.
        "data_gap": await recent_candle_gap(session, sym, now),
        "broker_connected": await _broker_connected(redis),
    }


async def _broker_connected(redis: Redis) -> bool:
    """The execution worker reports a fresh, working connection to the broker."""
    from redis.exceptions import RedisError

    from app.api.v1.execution import broker_status

    try:
        status = await broker_status(redis)
    except (RedisError, OSError):
        return False
    return bool(status["fresh"] and status.get("connected"))
