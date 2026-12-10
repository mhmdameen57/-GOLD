"""Price feed watchdog (P1-T10).

The live feed (P1-T05) writes the last tick time to `market:last_tick:<SYMBOL>`. Every 30 s this
job checks it: during market hours, no tick for > 120 s ⇒ set `system:data_stale` (the signal
engine refuses to trade on stale data) and publish one `data.stale` alert; the first fresh tick
publishes `data.recovered`. Market closures are never reported as stale. Alerts go on the
standard bus (`events:system`), which the Telegram dispatcher and the WebSocket consume.

Ticks alone miss one failure: after the machine sleeps, ticks resume at once while the hours
missed are only backfilled a few minutes later (app.data.live guard). `candle_gap` finds such a
hole in the stored M1 history, so the analysis can say its candles are incomplete.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import pandas as pd
import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import DATA_STALE_KEY, publish
from app.data.market_hours import is_market_open, market_open_mask

log = structlog.get_logger()

STALE_AFTER = timedelta(seconds=120)
STALE_FLAG = DATA_STALE_KEY

GAP_WINDOW = timedelta(hours=24)  # how far back the M1 history is checked
GAP_SETTLE = timedelta(minutes=3)  # the newest minutes may not be stored yet
GAP_MIN_MINUTES = 5  # shorter holes are quiet minutes without a tick, not an outage


def last_tick_key(symbol: str) -> str:
    return f"market:last_tick:{symbol}"


@dataclass(frozen=True)
class Decision:
    stale: bool
    transition: Literal["stale", "recovered"] | None


def evaluate(last_tick: datetime | None, now: datetime, currently_stale: bool) -> Decision:
    # Closed, or opened less than STALE_AFTER ago (first ticks can lag): never stale.
    if not is_market_open(now) or not is_market_open(now - STALE_AFTER):
        stale = False
    else:
        stale = last_tick is None or now - last_tick > STALE_AFTER
    if stale and not currently_stale:
        return Decision(True, "stale")
    if not stale and currently_stale:
        return Decision(False, "recovered")
    return Decision(stale, None)


async def run_watchdog(
    redis: Redis, symbol: str = "XAUUSD", now: datetime | None = None
) -> Decision:
    now = now or datetime.now(UTC)
    raw = await redis.get(last_tick_key(symbol))
    last_tick = datetime.fromtimestamp(float(raw), UTC) if raw else None
    currently_stale = bool(await redis.exists(STALE_FLAG))

    decision = evaluate(last_tick, now, currently_stale)
    if decision.transition == "stale":
        await redis.set(STALE_FLAG, now.isoformat())
    elif decision.transition == "recovered":
        await redis.delete(STALE_FLAG)
    if decision.transition:
        event_type = f"data.{decision.transition}"
        payload = {
            "symbol": symbol,
            "last_tick": last_tick.isoformat() if last_tick else None,
            "at": now.isoformat(),
        }
        await publish(redis, "system", event_type, payload)
        log.warning("data_watchdog", alert=event_type, **payload)
    return decision


def candle_gap(stored: Sequence[datetime], start: datetime, end: datetime) -> dict[str, Any] | None:
    """The longest run of market-open minutes in [start, end) without a stored M1 candle, when
    it reaches GAP_MIN_MINUTES: {"from", "to", "minutes"}; else None. Closed minutes (daily
    break, weekend) are skipped, so a hole across the break still counts as one."""
    minutes = pd.date_range(
        start.replace(second=0, microsecond=0), end, freq="min", inclusive="left"
    )
    have = minutes.isin(pd.DatetimeIndex(stored)) if stored else [False] * len(minutes)
    best: tuple[datetime, datetime, int] | None = None
    run_start: datetime | None = None
    count = 0
    for t, is_open, ok in zip(minutes, market_open_mask(minutes), have, strict=True):
        if not is_open:
            continue
        if ok:
            run_start = None
            continue
        if run_start is None:
            run_start, count = t.to_pydatetime(), 0
        count += 1
        if best is None or count > best[2]:
            best = (run_start, t.to_pydatetime() + timedelta(minutes=1), count)
    if best is None or best[2] < GAP_MIN_MINUTES:
        return None
    return {"from": best[0].isoformat(), "to": best[1].isoformat(), "minutes": best[2]}


async def recent_candle_gap(
    session: AsyncSession, symbol: str, now: datetime | None = None
) -> dict[str, Any] | None:
    """candle_gap over the last GAP_WINDOW of stored M1 (every timeframe is built from M1)."""
    from app.data.repository import load_candles

    now = now or datetime.now(UTC)
    start, end = now - GAP_WINDOW, now - GAP_SETTLE
    stored = await load_candles(session, symbol, "M1", start, end)
    return candle_gap([c.time for c in stored], start, end)
