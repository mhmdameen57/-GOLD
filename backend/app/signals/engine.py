"""Signal engine (P3): turns a closed candle into an approved or rejected signal.

    candle closed (tf, time)
      → enabled strategies whose entry timeframe is tf evaluate that bar (same code as backtests)
      → aggregate weighted votes (confidence threshold, macro score)
      → filters: stale data, trading hours, news window, spread
      → risk: kill switch, loss limits, open positions, min R:R, position size
      → coordination: never against another open idea on the symbol, risk per side capped
        (app.risk.exposure)
      → store (active | rejected + reason), audit, publish `signal.created`

Idempotent per bar: the unique (symbol, timeframe, candle_time) key means re-processing a candle
returns the existing signal instead of creating a second one.
"""

import asyncio
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analysis.macro import macro_score
from app.backtest.costs import CostModel
from app.config import get_settings
from app.core.audit import audit
from app.core.events import DATA_STALE_KEY, publish
from app.data.repository import latest_candles
from app.data.resample import candles_to_frame
from app.data.types import TF_DELTA, Timeframe, as_utc
from app.models.market import EconomicEvent
from app.models.signals import Signal
from app.risk.exposure import check as check_exposure
from app.risk.exposure import describe as describe_conflict
from app.risk.exposure import paper_book
from app.risk.kill_switch import is_active as kill_switch_active
from app.risk.limits import check_signal, trading_day_start
from app.signals.account import PAPER_STATUSES, paper_snapshot
from app.signals.aggregator import Decision, WeightedVote, aggregate
from app.signals.config import load_configs, load_settings, risk_settings
from app.signals.filters import NewsEvent, news_filter, session_filter, spread_filter
from app.signals.lifecycle import check_transition
from app.signals.serialize import signal_to_dict
from app.strategies import REGISTRY
from app.strategies.base import BarContext, FeatureView, Strategy
from app.strategies.rules import live_rules

log = structlog.get_logger()

LIVE_LOOKBACK = 1500  # candles per timeframe: covers EMA200 on H4, ATR on D1, a day of M15
CANCEL_WAIT = 5.0  # s the engine waits for the execution lease before keeping the other signal
SPREAD_KEY = "market:spread:{symbol}"
_COSTS = CostModel()


@dataclass
class EngineResult:
    signal: dict[str, Any] | None
    evaluated: list[str]  # strategies that ran on this bar
    elapsed_ms: float


async def _frames(
    session: AsyncSession, symbol: str, timeframes: set[Timeframe], upto: datetime
) -> dict[Timeframe, pd.DataFrame]:
    out: dict[Timeframe, pd.DataFrame] = {}
    for tf in timeframes:
        candles = await latest_candles(session, symbol, tf, to=upto, limit=LIVE_LOOKBACK)
        if candles:
            out[tf] = candles_to_frame(candles)
    return out


def _vote_on_bar(
    strategy: Strategy, frames: dict[Timeframe, pd.DataFrame], bar: pd.Timestamp
) -> Any:
    if any(tf not in frames for tf in strategy.required_timeframes):
        return None
    features = strategy.prepare(frames)
    if len(features) <= strategy.warmup or features.index[-1] != bar:
        return None
    return strategy.evaluate(BarContext(FeatureView(features), len(features) - 1))


async def _news(session: AsyncSession, at: datetime, minutes: int) -> list[NewsEvent]:
    window = timedelta(minutes=minutes)
    rows = await session.scalars(
        select(EconomicEvent).where(
            EconomicEvent.time >= at - window,
            EconomicEvent.time <= at + window,
            EconomicEvent.impact == "high",
        )
    )
    return [NewsEvent(as_utc(r.time), r.country, r.title, r.impact) for r in rows]


class SignalEngine:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], redis: Redis, symbol: str = "XAUUSD"
    ) -> None:
        self.sessions = sessions
        self.redis = redis
        self.symbol = symbol
        self.ai: Any = None  # AIClient, set by the worker; reviews `needs_ai` strategies
        # Agents committee (app.ai.agents), set by the worker: gate = reviewed before the signal
        # is issued and may veto it; shadow = reviewed after, recorded only.
        self.committee: Any = None
        self._tasks: set[asyncio.Task[Any]] = set()

    async def on_candle_closed(
        self, timeframe: Timeframe, candle_time: datetime, *, late: bool = False
    ) -> EngineResult:
        """`late`: the candle closed long ago (the engine was down, M1-T03). It is analysed and
        recorded like any other, but a signal from it is rejected (LATE_CANDLE): its entry,
        validity and filters were meant for a market that has moved on."""
        t0 = time.perf_counter()
        candle_time = as_utc(candle_time)
        close_time = candle_time + TF_DELTA[timeframe]
        bar = pd.Timestamp(candle_time)

        async with self.sessions() as session:
            settings = await load_settings(session)
            configs = await load_configs(session)
            # Each strategy's live rules as the settings page left them (app.strategies.rules).
            rules = {name: live_rules(REGISTRY[name], cfg.rules) for name, cfg in configs.items()}
            strategies: list[tuple[Strategy, float]] = []
            for name, cfg in configs.items():
                cls = REGISTRY[name]
                if cfg.enabled and cls.timeframe == timeframe and cfg.weight > 0:
                    strategies.append((cls(cfg.params or {}), cfg.weight))
            if not strategies:
                return EngineResult(None, [], (time.perf_counter() - t0) * 1000)

            needed: set[Timeframe] = {tf for s, _ in strategies for tf in s.required_timeframes}
            frames = await _frames(session, self.symbol, needed, candle_time)
            if any(s.needs_events for s, _ in strategies):
                from app.data.events import EVENTS_KEY, load_event_frame

                frames[EVENTS_KEY] = await load_event_frame(
                    session, candle_time - timedelta(days=30), close_time + timedelta(days=1)
                )
            votes = [
                WeightedVote(s.name, w, v)
                for s, w in strategies
                if (v := _vote_on_bar(s, frames, bar)) is not None
            ]
            evaluated = [s.name for s, _ in strategies]
            votes = [
                wv
                for wv in votes
                if not await self._held_back(
                    session, wv.strategy, close_time, rules.get(wv.strategy)
                )
            ]
            if late:  # never pay a model to review a setup that can no longer be traded
                votes = [wv for wv in votes if not REGISTRY[wv.strategy].needs_ai]
            else:
                votes = await self._ai_review(
                    session,
                    votes,
                    frames,
                    timeframe,
                    close_time,
                    {s.name: s for s, _ in strategies},
                )
            # Always recorded on the signal; it moves confidence only when enabled (P6-T05).
            macro = await macro_score(session, close_time)
            applied = macro if get_settings().macro_filter_enabled else 0.0
            decision = aggregate(votes, settings.min_confidence, applied)
            if decision is None:
                return EngineResult(None, evaluated, (time.perf_counter() - t0) * 1000)

            # Actionable for `ttl` entry bars from the close: with ttl - 1, a 1-bar strategy's
            # signal expired on the M1 close that created it, before it could be executed.
            ttl = max(REGISTRY[v.strategy].ttl_bars for v in decision.votes)
            signal = self._new_signal(
                decision,
                timeframe,
                candle_time,
                close_time + TF_DELTA[timeframe] * ttl,
                rules.get(decision.primary.strategy),
            )
            signal.macro_score = round(macro, 3)

            reason: str | None
            detail: dict[str, Any] | None
            if late:
                reason, detail = "LATE_CANDLE", {"close": close_time.isoformat()}
            else:
                reason, detail = await self._filters(session, settings, close_time)
            if reason is None:
                paper = await paper_snapshot(session, settings, close_time)
                risk = check_signal(
                    paper,
                    risk_settings(settings, signal.strategy, rules.get(signal.strategy)),
                    entry=signal.entry,
                    stop=signal.stop_loss,
                    risk_reward=signal.risk_reward,
                    kill_switch=await kill_switch_active(self.redis, session),
                )
                if risk.approved:
                    signal.lots, signal.risk_amount = risk.lots, risk.risk_amount
                reason = risk.reason
                if reason is None:  # C3: never against another open idea, risk per side capped
                    reason, detail = await self._coordinate(
                        session, signal, close_time, risk.risk_amount, paper.balance
                    )
                    if reason is not None:
                        signal.lots = signal.risk_amount = None
            if reason is None and self.committee is not None and self.committee.mode == "gate":
                signal.id = signal.id or uuid.uuid4()  # the verdict refers to it
                verdict = await self.committee.review(session, signal, settings)
                if self.committee.vetoes(verdict):
                    reason = "AGENT_VETO"
                    detail = {
                        "decision": verdict.decision,
                        "confidence": verdict.confidence,
                        "summary": verdict.summary,
                        "review_id": verdict.review_id,
                    }
            signal.status = "active" if reason is None else "rejected"
            signal.reject_reason = reason
            signal.outcome = "pending" if reason is None else "none"

            session.add(signal)
            try:
                await session.flush()
            except IntegrityError:
                await session.rollback()
                existing = await session.scalar(
                    select(Signal).where(
                        Signal.symbol == self.symbol,
                        Signal.timeframe == timeframe,
                        Signal.candle_time == candle_time,
                    )
                )
                data = signal_to_dict(existing) if existing else None
                return EngineResult(data, evaluated, (time.perf_counter() - t0) * 1000)

            elapsed = (time.perf_counter() - t0) * 1000
            await audit(
                session,
                actor="system:signal_engine",
                action="signal.created" if reason is None else "signal.rejected",
                entity="signal",
                entity_id=str(signal.id),
                reason=reason,
                payload={
                    "candle_time": candle_time.isoformat(),
                    "confidence": decision.confidence,
                    "votes": [
                        {
                            "strategy": v.strategy,
                            "direction": v.vote.direction,
                            "confidence": v.vote.confidence,
                        }
                        for v in decision.votes
                    ],
                    "detail": detail,
                    "elapsed_ms": round(elapsed, 1),
                },
            )
            await session.commit()
            await session.refresh(signal)
            data = signal_to_dict(signal)

        await publish(self.redis, "signals", "signal.created", data)
        if reason is None and self.committee is not None and self.committee.mode == "shadow":
            # After the signal is out: the committee never delays it in shadow mode.
            task = asyncio.create_task(self._shadow_review(data["id"]))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        if reason in ("RISK_DAILY_LIMIT", "RISK_WEEKLY_LIMIT"):
            await publish(
                self.redis,
                "system",
                "risk.limit_reached",
                {"reason": reason, "signal_id": data["id"]},
            )
        log.info(
            "signal", id=data["id"], status=data["status"], reason=reason, ms=round(elapsed, 1)
        )
        return EngineResult(data, evaluated, elapsed)

    async def _shadow_review(self, signal_id: str) -> None:
        try:
            async with self.sessions() as session:
                signal = await session.get(Signal, uuid.UUID(str(signal_id)))
                if signal is not None:
                    await self.committee.review(session, signal, await load_settings(session))
        except Exception:  # the review is a record; it never touches the signal
            log.exception("agents_shadow_failed", signal=signal_id)

    async def drain(self) -> None:
        """Wait for the shadow reviews still running (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _held_back(
        self,
        session: AsyncSession,
        name: str,
        at: datetime,
        rules: dict[str, Any] | None = None,
    ) -> str | None:
        """Why the strategy may not add a signal now (its live guards, under its live `rules`:
        None = as written in its code), or None."""
        cls = REGISTRY[name]
        r = rules or live_rules(cls)
        per_day = r["max_trades_per_day"]
        streak = r["max_consecutive_losses"]
        if (
            cls.max_open_signals is None
            and not cls.loss_cooldown_bars
            and per_day is None
            and not streak
        ):
            return None
        mine = (
            Signal.symbol == self.symbol,
            Signal.strategy == name,
            Signal.status.in_(PAPER_STATUSES),
        )
        reason = None
        if cls.max_open_signals is not None:
            running = await session.scalar(
                select(func.count()).where(*mine, Signal.outcome == "pending")
            )
            if (running or 0) >= cls.max_open_signals:
                reason = "STRATEGY_OPEN"
        if reason is None and cls.loss_cooldown_bars:
            last_stop = await session.scalar(
                select(func.max(Signal.outcome_at)).where(*mine, Signal.outcome == "sl")
            )
            pause = TF_DELTA[cls.timeframe] * cls.loss_cooldown_bars
            if last_stop is not None and at - as_utc(last_stop) < pause:
                reason = "STRATEGY_COOLDOWN"
        if reason is None and per_day is not None:
            today = await session.scalar(
                select(func.count()).where(*mine, Signal.candle_time >= trading_day_start(at))
            )
            if (today or 0) >= per_day:
                reason = "STRATEGY_DAILY_CAP"
        if reason is None and streak:
            # As the backtest's daily guard: after `streak` losing trades in a row in this
            # trading day (17:00 New York), no new entry until the next one.
            last = (
                await session.scalars(
                    select(Signal.result_r)
                    .where(
                        *mine,
                        Signal.candle_time >= trading_day_start(at),
                        Signal.outcome.not_in(("pending", "none")),
                        Signal.result_r.is_not(None),
                    )
                    .order_by(Signal.outcome_at.desc())
                    .limit(int(streak))
                )
            ).all()
            if len(last) >= int(streak) and all(r is not None and r < 0 for r in last):
                reason = "STRATEGY_LOSS_STREAK"
        if reason:
            log.info("strategy_held_back", strategy=name, reason=reason)
        return reason

    async def _coordinate(
        self,
        session: AsyncSession,
        signal: Signal,
        close_time: datetime,
        risk_amount: Decimal,
        balance: Decimal,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """C3 (app.risk.exposure): the paper book of everything open on the symbol decides.
        Against signals of a bar closing at this same instant that no order was sent for yet,
        the two disagree: both are dropped (CONFLICT_SIMULTANEOUS)."""
        settings = await load_settings(session)
        book = await paper_book(
            session, self.redis, self.symbol, paper=settings.execution_mode == "signals_only"
        )
        conflict = check_exposure(
            book,
            signal.direction,
            risk_amount,
            balance=balance,
            max_direction_percent=get_settings().max_direction_risk_percent,
            close_time=close_time,
        )
        if conflict is None:
            return None, None
        detail = {**conflict.detail, "message": describe_conflict(conflict)}
        if conflict.simultaneous and await self._cancel_simultaneous(
            [x.ref for x in conflict.against]
        ):
            return "CONFLICT_SIMULTANEOUS", detail
        return conflict.code, detail

    async def _cancel_simultaneous(self, signal_ids: list[str]) -> bool:
        """Cancel the opposite signals, all or none, under the execution lease so no order for
        them is half sent; False when one was sent meanwhile or the lease stayed busy."""
        from app.execution.service import ExecutionRefusedError, execution_lease
        from app.models.execution import Execution

        cancelled: list[Signal] = []
        try:
            async with execution_lease(self.redis, wait=CANCEL_WAIT), self.sessions() as own:
                rows = [await own.get(Signal, uuid.UUID(i)) for i in signal_ids]
                sent = await own.scalar(
                    select(func.count()).where(
                        Execution.signal_id.in_([uuid.UUID(i) for i in signal_ids])
                    )
                )
                if sent or any(r is None or r.status != "active" for r in rows):
                    return False
                for r in rows:
                    assert r is not None  # noqa: S101
                    check_transition(r.status, "cancelled")
                    r.status, r.reject_reason, r.outcome = (
                        "cancelled",
                        "CONFLICT_SIMULTANEOUS",
                        "none",
                    )
                    await audit(
                        own,
                        actor="system:signal_engine",
                        action="signal.cancelled",
                        entity="signal",
                        entity_id=str(r.id),
                        reason="CONFLICT_SIMULTANEOUS",
                    )
                    cancelled.append(r)
                await own.commit()
                for r in cancelled:
                    await own.refresh(r)
                    await publish(self.redis, "signals", "signal.updated", signal_to_dict(r))
        except ExecutionRefusedError:  # an order is being sent right now: it may be one of them
            return False
        log.info("signals_cancelled", reason="CONFLICT_SIMULTANEOUS", ids=signal_ids)
        return True

    async def _ai_review(
        self,
        session: AsyncSession,
        votes: list[WeightedVote],
        frames: dict[Timeframe, pd.DataFrame],
        timeframe: Timeframe,
        at: datetime,
        instances: dict[str, Strategy],
    ) -> list[WeightedVote]:
        """Proposals from `needs_ai` strategies become votes only when the model approves."""
        out: list[WeightedVote] = []
        for wv in votes:
            cls = REGISTRY[wv.strategy]
            if not cls.needs_ai:
                out.append(wv)
                continue
            from app.ai.trader import review_vote

            p = instances[wv.strategy].params  # the configured params, not the defaults
            reviewed = await review_vote(
                self.ai,
                session,
                self.redis,
                self.symbol,
                wv.vote,
                frames,
                timeframe,
                at,
                max_cost_r=getattr(p, "max_cost_r", 0.15),
                assumed_spread=getattr(p, "assumed_spread", 0.35),
                strategy=wv.strategy,
            )
            if reviewed is not None:
                out.append(WeightedVote(wv.strategy, wv.weight, reviewed))
        return out

    def _new_signal(
        self,
        d: Decision,
        timeframe: str,
        candle_time: datetime,
        valid_until: datetime,
        rules: dict[str, Any] | None = None,
    ) -> Signal:
        v = d.vote
        rr = REGISTRY[d.primary.strategy].signal_risk_reward(v, rules)
        return Signal(
            symbol=self.symbol,
            timeframe=timeframe,
            candle_time=candle_time,
            direction=d.direction,
            entry_type=v.entry_type,
            entry=Decimal(str(round(v.entry, 3))),
            stop_loss=Decimal(str(round(v.stop_loss, 3))),
            take_profits={"values": [round(t, 3) for t in v.take_profits]},
            risk_reward=Decimal(str(round(rr, 2))),
            confidence=Decimal(str(d.confidence)),
            strategy=d.primary.strategy,
            votes={
                "items": [
                    {
                        "strategy": w.strategy,
                        "weight": w.weight,
                        "confidence": w.vote.confidence,
                        "direction": w.vote.direction,
                    }
                    for w in d.votes
                ]
            },
            reasons={"items": [{"code": r.code, "params": r.params} for r in d.reasons]},
            macro_score=d.macro_score,
            valid_until=valid_until,
        )

    async def _filters(
        self, session: AsyncSession, settings: Any, at: datetime
    ) -> tuple[str | None, dict[str, Any] | None]:
        if await self.redis.exists(DATA_STALE_KEY):
            return "DATA_STALE", None
        session_code = session_filter(at, settings.allowed_sessions.split(","))
        if session_code:
            return session_code, {"at": at.isoformat()}
        hit = news_filter(
            await _news(session, at, settings.news_filter_minutes),
            at,
            settings.news_filter_minutes,
            [c.strip() for c in settings.news_countries.split(",") if c.strip()],
        )
        if hit:
            code, event = hit
            return code, {
                "event": event.title,
                "country": event.country,
                "time": event.time.isoformat(),
            }
        raw = await self.redis.get(SPREAD_KEY.format(symbol=self.symbol))
        typical = float(_COSTS.spreads(pd.DatetimeIndex([pd.Timestamp(at)]))[0])
        spread_code = spread_filter(
            float(raw) if raw else None, typical, settings.max_spread_multiple
        )
        if spread_code:
            return spread_code, {"spread": float(raw) if raw else None, "typical": typical}
        return None, None
