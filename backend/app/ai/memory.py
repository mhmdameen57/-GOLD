"""Setup memory (user request 2026-10-07): the AI strategy learns from how its setups ended.

    python -m app.ai.memory seed [--strategy ai_scalper] [--from 2021-10-01]

Every setup is reduced to a few keys: the setup type (support/resistance touch or sweep), the H1
trend, the session, the direction and the room to the opposing zone (bucketed, measured exactly
like the live review: app.ai.trader.structure_and_room). `setup_outcomes` holds:
  backtest  the rule setups of the historical backtest (seeded by the command above)
  review    every live proposal the model reviewed, with its rule counterfactual R (synced)
  trade     every live execution of the strategy, realized R (synced)

Used by
  * the entry review: the stats of similar setups (history and the last 30 days) are part of
    the facts (similar_setups); the narrowest key with at least MIN_HISTORY rows is used
  * the trade manager: how trades that stood at the same R after the same time ended
    (similar_paths, seeded from the backtest into system_state)
  * the weekly learning report (app.ai.learning)

Early closes (ai_exit, timeout) are followed afterwards as if the trade had been held, on the
same M1 candles and rules as every paper outcome (follow_early_closes): the difference says
whether closing early helped. It is in R before commission; the realized R includes it.
"""

import argparse
import asyncio
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd
import structlog
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.types import TF_DELTA, Timeframe, as_utc
from app.models.ai import AiReview, SetupOutcome
from app.models.execution import Execution
from app.models.signals import Signal, SystemState
from app.signals.filters import trading_session
from app.signals.outcomes import OutcomeState
from app.strategies import REGISTRY

log = structlog.get_logger()

SETUPS = ("support_touch", "resistance_touch", "ltf_sweep")
TRENDS = {"trend_up": "up", "trend_down": "down", "trend_sideways": "sideways"}
# Narrowest first; the first level with MIN_HISTORY backtest rows is shown.
LEVELS: tuple[tuple[str, ...], ...] = (
    ("setup", "h1_trend", "session", "direction", "room_bucket"),
    ("setup", "h1_trend", "direction", "room_bucket"),
    ("setup", "h1_trend", "session", "direction"),
    ("setup", "h1_trend", "direction"),
    ("setup", "direction"),
)
MIN_HISTORY = 30
LIVE_DAYS = 30
EARLY_CLOSES = ("ai_exit", "timeout")
PATHS_KEY = "memory:paths:{strategy}"
MIN_PATHS = 30


# --- keys --------------------------------------------------------------------------------------


def room_bucket(room: float | None, known: bool = True) -> str:
    if not known:
        return "unknown"
    if room is None:
        return "none"  # no opposing zone in view
    for edge, label in ((0.5, "<0.5"), (0.8, "0.5-0.8"), (1.0, "0.8-1"), (1.5, "1-1.5")):
        if room < edge:
            return label
    return ">=1.5"


def setup_key(
    direction: str, codes: list[str], close_time: datetime, room: float | None, known: bool = True
) -> dict[str, str] | None:
    """The memory keys of one setup (None when it is not a setup this memory knows)."""
    setup = next((c for c in codes if c in SETUPS), None)
    if setup is None:
        return None
    trend = next((TRENDS[c] for c in codes if c in TRENDS), "sideways")
    return {
        "setup": setup,
        "h1_trend": trend,
        "session": trading_session(close_time),
        "direction": direction,
        "room_bucket": room_bucket(room, known),
    }


def stats(results: list[float]) -> dict[str, Any]:
    n = len(results)
    if not n:
        return {"n": 0}
    gains = sum(r for r in results if r > 0)
    losses = -sum(r for r in results if r < 0)
    return {
        "n": n,
        "win_rate": round(sum(r > 0 for r in results) / n, 2),
        "avg_r": round(sum(results) / n, 2),
        "profit_factor": round(gains / losses, 2) if losses else None,
    }


async def _results(
    session: AsyncSession,
    strategy: str,
    sources: tuple[str, ...],
    key: dict[str, str],
    fields: tuple[str, ...],
    since: datetime | None = None,
    before: datetime | None = None,
) -> list[float]:
    q = select(SetupOutcome.result_r).where(
        SetupOutcome.strategy == strategy, SetupOutcome.source.in_(sources)
    )
    for f in fields:
        q = q.where(getattr(SetupOutcome, f) == key[f])
    if since is not None:
        q = q.where(SetupOutcome.time >= since)
    if before is not None:
        q = q.where(SetupOutcome.time < before)
    return [float(r) for r in (await session.scalars(q)).all()]


async def similar_setups(
    session: AsyncSession, strategy: str, key: dict[str, str], now: datetime
) -> dict[str, Any] | None:
    """How setups like this one ended: history (backtest), the last 30 days of live proposals
    (rule counterfactual, whatever the model decided) and the live trades. None = no level has
    enough history."""
    for fields in LEVELS:
        if key.get("room_bucket") == "unknown" and "room_bucket" in fields:
            continue
        history = await _results(session, strategy, ("backtest",), key, fields, before=now)
        if len(history) < MIN_HISTORY:
            continue
        since = now - timedelta(days=LIVE_DAYS)
        live = await _results(session, strategy, ("review",), key, fields, since, now)
        traded = await _results(session, strategy, ("trade",), key, fields, before=now)
        return {
            "matched_on": list(fields),
            "history_5y": stats(history),
            "live_last_30d": stats(live),
            "live_trades": stats(traded),
        }
    return None


# --- live sync ---------------------------------------------------------------------------------


def _codes(items: list[Any]) -> list[str]:
    return [str(i.get("code")) if isinstance(i, dict) else str(i) for i in items]


async def sync_memory(session: AsyncSession) -> int:
    """Add resolved live reviews and closed live trades of AI strategies; returns rows added."""
    known = {
        (s, r)
        for s, r in (
            await session.execute(
                select(SetupOutcome.source, SetupOutcome.ref).where(
                    SetupOutcome.source.in_(("review", "trade"))
                )
            )
        ).all()
    }
    added = 0
    reviews = (
        await session.scalars(
            select(AiReview).where(
                AiReview.outcome.not_in(("pending", "none")), AiReview.result_r.is_not(None)
            )
        )
    ).all()
    for r in reviews:
        if ("review", str(r.id)) in known:
            continue
        close = as_utc(r.candle_time) + TF_DELTA[r.timeframe]  # type: ignore[index]
        facts = (r.setup or {}).get("facts")
        room = (facts or {}).get("room_to_opposing_zone_atr")
        key = setup_key(r.direction, _codes(r.setup.get("reasons", [])), close, room, bool(facts))
        if key is None:
            continue
        session.add(
            SetupOutcome(
                strategy=r.strategy,
                source="review",
                ref=str(r.id),
                time=close,
                room=room,
                decision=r.decision,
                result_r=float(r.result_r or 0),
                exit=r.outcome,
                **key,
            )
        )
        added += 1
    ai_strategies = [n for n, c in REGISTRY.items() if c.needs_ai]
    trades = (
        await session.execute(
            select(Execution, Signal)
            .join(Signal, Signal.id == Execution.signal_id)
            .where(Execution.status == "closed", Signal.strategy.in_(ai_strategies))
        )
    ).all()
    for e, sig in trades:
        if ("trade", str(e.id)) in known or e.pnl is None or not e.risk_amount:
            continue
        close = as_utc(sig.candle_time) + TF_DELTA[sig.timeframe]
        review = await session.scalar(
            select(AiReview).where(
                AiReview.strategy == sig.strategy, AiReview.candle_time == sig.candle_time
            )
        )
        facts = (review.setup or {}).get("facts") if review else None
        room = (facts or {}).get("room_to_opposing_zone_atr")
        codes = _codes((sig.reasons or {}).get("items", []))
        key = setup_key(sig.direction, codes, close, room, bool(facts))
        if key is None:
            continue
        session.add(
            SetupOutcome(
                strategy=sig.strategy,
                source="trade",
                ref=str(e.id),
                time=close,
                room=room,
                decision="enter",
                result_r=round(float(e.pnl) / float(e.risk_amount), 4),
                exit=e.close_reason,
                **key,
            )
        )
        added += 1
    if added:
        await session.commit()
    return added


async def follow_early_closes(session: AsyncSession, symbol: str, now: datetime) -> int:
    """Follow every trade closed early (AI exit, time stop) as if it had been held; the result
    goes to executions.details["if_held"]. Returns how many were resolved."""
    from app.signals.tracking import advance

    rows = (
        await session.execute(
            select(Execution, Signal)
            .join(Signal, Signal.id == Execution.signal_id)
            .where(Execution.status == "closed", Execution.close_reason.in_(EARLY_CLOSES))
        )
    ).all()
    resolved = 0
    for e, sig in rows:
        details = dict(e.details or {})
        held = details.get("if_held") or {}
        if held.get("outcome") or e.closed_at is None or e.fill_price is None or e.tp1 is None:
            continue
        entry = float(e.fill_price)
        if held.get("state"):
            state = OutcomeState.from_dict(held["state"])
        else:  # the position as it stood when it was closed (stage 0: nothing taken yet)
            state = OutcomeState(
                entry=entry, risk=abs(entry - float(sig.stop_loss)), stop=float(e.stop_loss)
            )
        if not state.risk:
            continue
        targets = [float(e.tp1)] + ([float(e.take_profit)] if e.take_profit is not None else [])
        fed, resolution = await advance(
            session,
            symbol,
            state,
            direction=e.side,
            stop_loss=float(sig.stop_loss),
            take_profits=targets,
            signal_close=as_utc(e.closed_at),
            now=now,
        )
        if not fed:
            continue
        if resolution is None:
            details["if_held"] = {"state": state.to_dict()}
        else:
            actual = (
                round(float(e.pnl) / float(e.risk_amount), 4)
                if e.pnl is not None and e.risk_amount
                else None
            )
            details["if_held"] = {
                "outcome": resolution.outcome,
                "r": resolution.result_r,
                "actual_r": actual,
                "saved_r": round(actual - resolution.result_r, 4) if actual is not None else None,
                "at": state.last_time,
            }
            resolved += 1
        e.details = details
    await session.commit()
    return resolved


# --- in-trade paths (trade manager) ------------------------------------------------------------

MINUTE_EDGES = ((15, "0-15"), (30, "15-30"), (60, "30-60"), (120, "60-120"))
R_EDGES = (
    (-0.6, "<-0.6"),
    (-0.3, "-0.6..-0.3"),
    (0.0, "-0.3..0"),
    (0.3, "0..0.3"),
    (0.6, "0.3..0.6"),
)


def path_bucket(minutes: float, open_r: float) -> str:
    m = next((label for edge, label in MINUTE_EDGES if minutes < edge), "120+")
    r = next((label for edge, label in R_EDGES if open_r < edge), ">0.6")
    return f"{m}|{r}"


async def similar_paths(
    session: AsyncSession, strategy: str, minutes: float, open_r: float
) -> dict[str, Any] | None:
    """Of the historical trades that stood at this R after this long (before TP1), how many
    went on to TP1 and their average final R. None = not seeded or too few."""
    row = await session.get(SystemState, PATHS_KEY.format(strategy=strategy))
    if row is None:
        return None
    bucket = path_bucket(minutes, open_r)
    n, reached, sum_r = (row.value.get("buckets") or {}).get(bucket, (0, 0, 0.0))
    if n < MIN_PATHS:
        return None
    return {
        "bucket": bucket,
        "n": n,
        "reached_target_1": round(reached / n, 2),
        "avg_final_r": round(sum_r / n, 2),
    }


# --- seed from the backtest --------------------------------------------------------------------


def _gross_r(trade: Any) -> float:
    sign = 1 if trade.direction == "BUY" else -1
    risk = abs(trade.entry_price - trade.stop_loss)
    if risk <= 0:
        return 0.0
    return float(
        sum(
            sign * (x.price - trade.entry_price) / risk * (x.lots / trade.lots) for x in trade.exits
        )
    )


def seed_rows(
    strategy: str, trades: list[Any], frames: dict[Timeframe, pd.DataFrame]
) -> tuple[list[dict[str, Any]], dict[str, list[float]]]:
    """Memory rows and path buckets for the backtest's trades (no look-ahead: the room is
    measured on the bars closed at the signal, H1/H4 included)."""
    from app.ai.trader import structure_and_room
    from app.analysis.indicators import atr

    tf: Timeframe = REGISTRY[strategy].timeframe
    bar = TF_DELTA[tf]
    base = frames[tf]
    base_atr = atr(base, 14)
    closes = base["close"]
    higher = {h: frames[h] for h in ("H1", "H4") if h in frames}
    rows: list[dict[str, Any]] = []
    paths: dict[str, list[float]] = defaultdict(lambda: [0, 0, 0.0])
    for t in trades:
        if not t.exits:
            continue
        signal_time = pd.Timestamp(t.signal_time)
        close_time = (signal_time + bar).to_pydatetime()
        i = base.index.get_loc(signal_time)
        view: dict[Timeframe, pd.DataFrame] = {tf: base.iloc[max(0, i - 700) : i + 1]}
        for h, frame in higher.items():
            # Bars already closed at the signal bar's close (open + length <= close).
            n = int(frame.index.searchsorted(signal_time + bar - TF_DELTA[h], side="right"))
            view[h] = frame.iloc[max(0, n - 700) : n]
        entry = float(closes.iloc[i])
        _, room = structure_and_room(view, tf, t.direction, entry, float(base_atr.iloc[i]))
        codes = _codes(t.reasons)
        key = setup_key(t.direction, codes, close_time, room)
        if key is None:
            continue
        result = round(_gross_r(t), 4)
        rows.append(
            {
                "strategy": strategy,
                "source": "backtest",
                "ref": signal_time.isoformat(),
                "time": close_time,
                "room": room,
                "result_r": result,
                "exit": t.exits[-1].reason,
                **key,
            }
        )
        # The path before the first exit: (minutes open, open R) at every bar close.
        risk = abs(t.entry_price - t.stop_loss)
        if risk <= 0:
            continue
        sign = 1 if t.direction == "BUY" else -1
        first = t.exits[0]
        reached = first.reason in ("tp1", "tp2")
        entry_time = pd.Timestamp(t.entry_time)
        during = closes[(closes.index >= entry_time) & (closes.index + bar <= first.time)]
        for when, price in during.items():
            minutes = (pd.Timestamp(when) + bar - entry_time).total_seconds() / 60
            b = paths[path_bucket(minutes, sign * (float(price) - t.entry_price) / risk)]
            b[0] += 1
            b[1] += 1 if reached else 0
            b[2] += result
    return rows, dict(paths)


async def seed(strategy: str, start: datetime, end: datetime) -> dict[str, Any]:
    from app.backtest.costs import CostModel
    from app.backtest.engine import EngineConfig
    from app.backtest.runner import execute, load_frames, warmup_margin
    from app.db import get_sessionmaker
    from app.signals.config import load_configs

    cls = REGISTRY[strategy]
    sessions = get_sessionmaker()
    async with sessions() as s:
        cfg = (await load_configs(s)).get(strategy)
        params = dict(cfg.params or {}) if cfg else {}
        frames = await load_frames(
            s,
            "XAUUSD",
            (cls.timeframe, *cls.higher_timeframes),
            start,
            end,
            warmup=warmup_margin(cls),
        )
    config = EngineConfig(risk_percent=0.5, **cls.engine_overrides)
    result = await asyncio.to_thread(
        execute, strategy, params, frames, start, end, CostModel(), config
    )
    rows, paths = await asyncio.to_thread(seed_rows, strategy, result.trades, frames)  # type: ignore[union-attr]
    async with sessions() as s:
        await s.execute(
            delete(SetupOutcome).where(
                SetupOutcome.strategy == strategy, SetupOutcome.source == "backtest"
            )
        )
        s.add_all(SetupOutcome(**r) for r in rows)
        key = PATHS_KEY.format(strategy=strategy)
        value = {
            "seeded_at": datetime.now(UTC).isoformat(),
            "from": start.date().isoformat(),
            "to": end.date().isoformat(),
            "buckets": paths,
        }
        state = await s.get(SystemState, key)
        if state is None:
            s.add(SystemState(key=key, value=value))
        else:
            state.value = value
        await s.commit()
        total = await s.scalar(
            select(func.count()).where(
                SetupOutcome.strategy == strategy, SetupOutcome.source == "backtest"
            )
        )
    summary = {"strategy": strategy, "rows": int(total or 0), "path_buckets": len(paths)}
    log.info("memory_seeded", **summary, params=params)
    return summary


async def _main(argv: list[str] | None = None) -> int:
    from app.db import dispose_engine

    parser = argparse.ArgumentParser(description="Setup memory")
    parser.add_argument("command", choices=["seed"])
    parser.add_argument("--strategy", default="ai_scalper")
    parser.add_argument("--from", dest="start", default="2021-10-01")
    args = parser.parse_args(argv)
    start = datetime.fromisoformat(args.start).replace(tzinfo=UTC)
    summary = await seed(args.strategy, start, datetime.now(UTC))
    await dispose_engine()
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
