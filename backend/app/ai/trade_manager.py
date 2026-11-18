"""AI trade manager (user request 2026-10-07): the model re-checks open trades and may close them.

On every close of the strategy's entry timeframe, each open trade of an `ai_manage` strategy
that has not reached target 1 (stage 0) is sent to the model with the same market facts the
entry review sees (app.ai.trader.build_packet, measured from the current price) plus the
position: entry, initial and current stop, target 1, the price now, the open and best profit in
R, minutes open and why it was entered. The model answers hold or close.

A close with confidence >= MIN_CLOSE_CONFIDENCE is sent to the execution worker as a close
command (reason "ai_exit", only while still before TP1). Everything else holds:
  * HOLD is the default; the stop and target are already at the broker
  * no AI (no provider, budget, VPN or API error) = hold, never a blind close
  * a trade is first checked one full bar after it opened
  * after TP1 the trailing stop manages the rest; the manager no longer asks
Every check (hold, close, unavailable) is stored in `ai_trade_checks`.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pandas as pd
import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIClient, AIUnavailableError
from app.ai.trader import build_packet
from app.data.types import TF_DELTA, Timeframe, as_utc
from app.models.ai import AiTradeCheck
from app.models.execution import Execution
from app.models.signals import Signal
from app.strategies import REGISTRY
from app.strategies.base import Reason, Vote

log = structlog.get_logger()

SYSTEM = (
    "You manage one OPEN intraday trade on gold (XAU/USD), 5-minute chart, before its first "
    "target. Its stop and target are already at the broker. HOLD is the default: the stop "
    "already caps the loss, and closing early turns many future winners into small losses. "
    "Answer close only when the reason for the trade is clearly gone:\n"
    "1. invalidation: a 5-minute candle CLOSED beyond the zone or swept extreme the entry relied "
    "on (BUY: closed below that support or swept low; SELL: above that resistance or swept "
    "high), or the M5 structure broke against the trade (a lower low after a BUY, a higher high "
    "after a SELL). A wick that closes back is not a break.\n"
    "2. higher timeframe: the H1 structure turned clearly against the trade.\n"
    "3. events: `next_high_impact_event` within 15 minutes while the trade is below +0.5 R.\n"
    "4. stalling: open for 90+ minutes, still between -0.3 R and +0.3 R, momentum against it.\n"
    "Normal pullbacks inside the stop are not a reason. Never close a trade only because it is "
    "in profit: half is taken at target 1 and the rest trails.\n"
    "Memory: `similar_paths` is how past trades of this strategy that stood at the same R "
    "after the same time ended (`reached_target_1`, `avg_final_r`; null = too few). A high "
    "reached_target_1 argues for holding; a low one with a negative avg_final_r supports a "
    "close only together with checks 1-4.\n"
    "confidence: your probability that closing now beats holding (below 0.6 means hold).\n"
    "Answer with JSON only, keys in this order: analysis (English, the four checks, one short "
    "line each), decision, confidence, reasoning (Arabic, at most 2 short lines for the user, "
    "facts only)."
)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "analysis": {"type": "string"},
        "decision": {"type": "string", "enum": ["hold", "close"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reasoning": {"type": "string"},
    },
    "required": ["analysis", "decision", "confidence", "reasoning"],
}
MIN_CLOSE_CONFIDENCE = 0.6
MAX_TOKENS = 700
ACTOR = "ai:trade_manager"


@dataclass(frozen=True)
class Position:
    direction: str
    entry: float
    initial_stop: float
    stop: float
    tp1: float | None
    opened_at: datetime

    @property
    def sign(self) -> int:
        return 1 if self.direction == "BUY" else -1

    @property
    def risk(self) -> float:
        return abs(self.entry - self.initial_stop)

    def r_at(self, price: float) -> float:
        return self.sign * (price - self.entry) / self.risk


def decide(answer: dict[str, Any]) -> tuple[bool, float, str]:
    """(close?, confidence, summary). Anything but a confident "close" holds."""
    try:
        confidence = max(0.0, min(1.0, float(answer.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0.0
    summary = " ".join(str(answer.get("reasoning", "")).split())[:400]
    close = str(answer.get("decision", "hold")).lower() == "close"
    return close and confidence >= MIN_CLOSE_CONFIDENCE, confidence, summary


def position_facts(
    pos: Position, signal: Signal, frame: pd.DataFrame, price: float, now: datetime, bar: Any
) -> dict[str, Any]:
    since = frame[frame.index >= pd.Timestamp(pos.opened_at).floor(bar)]
    best = since["high"].max() if pos.sign > 0 else since["low"].min()
    items = (signal.reasons or {}).get("items", [])
    review = next((r for r in items if r.get("code") == "ai_review"), None)
    return {
        "direction": pos.direction,
        "entry": round(pos.entry, 2),
        "initial_stop": round(pos.initial_stop, 2),
        "current_stop": round(pos.stop, 2),
        "target_1": round(pos.tp1, 2) if pos.tp1 is not None else None,
        "price_now": round(price, 2),
        "open_r": round(pos.r_at(price), 2),
        "best_r_since_entry": round(pos.r_at(float(best)), 2) if len(since) else None,
        "minutes_open": round((now - pos.opened_at).total_seconds() / 60),
        "entry_reasons": [r.get("code") for r in items if r.get("code") != "ai_review"],
        "entry_review": (review or {}).get("params", {}).get("summary"),
    }


async def _paths(
    session: AsyncSession, strategy: str, position: dict[str, Any]
) -> dict[str, Any] | None:
    """How historical trades at the same R after the same time ended (app.ai.memory)."""
    from app.config import get_settings

    if not get_settings().ai_memory_enabled:
        return None
    from app.ai.memory import similar_paths

    try:
        return await similar_paths(
            session, strategy, float(position["minutes_open"]), float(position["open_r"])
        )
    except Exception:
        log.exception("memory_paths_failed", strategy=strategy)
        return None


async def check_trade(
    client: AIClient,
    session: AsyncSession,
    redis: Redis,
    symbol: str,
    e: Execution,
    signal: Signal,
    frames: dict[Timeframe, pd.DataFrame],
    timeframe: Timeframe,
    candle_time: datetime,
) -> AiTradeCheck | None:
    close_time = candle_time + TF_DELTA[timeframe]
    pos = Position(
        e.side,
        float(e.fill_price or 0),
        float(signal.stop_loss),
        float(e.stop_loss),
        float(e.tp1) if e.tp1 is not None else None,
        as_utc(e.opened_at or close_time),
    )
    if pos.risk <= 0 or timeframe not in frames:
        return None
    price = float(frames[timeframe]["close"].iloc[-1])
    # Market facts measured from the price now (room to the next zone from here, not the entry).
    probe = Vote(
        direction=pos.direction,  # type: ignore[arg-type]
        entry=price,
        stop_loss=pos.stop,
        take_profits=(pos.tp1 or price,),
        confidence=0.5,
        reasons=(Reason("open_trade", {}),),
    )
    facts = await build_packet(session, redis, symbol, frames, timeframe, close_time, probe)
    facts.pop("setup", None)
    facts["position"] = position_facts(
        pos, signal, frames[timeframe], price, close_time, TF_DELTA[timeframe]
    )
    facts["similar_paths"] = await _paths(session, signal.strategy, facts["position"])
    record = AiTradeCheck(
        execution_id=e.id,
        signal_id=signal.id,
        strategy=signal.strategy,
        candle_time=candle_time,
        price=price,
        unrealized_r=round(pos.r_at(price), 4),
        decision="unavailable",
        facts=json.loads(json.dumps(facts, default=str)),
        acted=False,
    )
    from app.config import get_settings

    try:
        answer, model = await client.structured_with_model(
            feature="trade_manage",
            tier="fast",
            system=SYSTEM,
            prompt="Facts (JSON):\n" + json.dumps(facts, default=str),
            schema=SCHEMA,
            max_tokens=MAX_TOKENS,
            essential=False,
            deadline=get_settings().ai_decision_deadline_seconds,  # late = hold
        )
    except AIUnavailableError as exc:
        record.detail = exc.reason
        log.info("ai_trade_check_unavailable", execution=str(e.id), reason=exc.reason)
        return record
    close, confidence, summary = decide(answer)
    record.decision = "close" if close else "hold"
    record.confidence, record.model = confidence, model
    record.detail = summary
    record.answer = json.loads(json.dumps(answer, default=str))
    if close:
        from app.execution.worker import COMMANDS_KEY

        command = {
            "op": "close",
            "execution_id": str(e.id),
            "actor": ACTOR,
            "reason": "ai_exit",
            "only_stage": 0,
        }
        await redis.rpush(COMMANDS_KEY, json.dumps(command))  # type: ignore[misc]
        record.acted = True
    log.info(
        "ai_trade_check",
        execution=str(e.id),
        decision=record.decision,
        confidence=round(confidence, 2),
        open_r=record.unrealized_r,
        why=summary[:200],
    )
    return record


async def manage_open_trades(
    client: AIClient | None,
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    symbol: str,
    timeframe: Timeframe,
    candle_time: datetime,
) -> list[AiTradeCheck]:
    """Check every eligible open trade on this bar close; returns the stored checks."""
    if client is None or not client.available:
        return []
    if not any(c.ai_manage and c.timeframe == timeframe for c in REGISTRY.values()):
        return []  # e.g. every M1 close: nothing to manage on this timeframe
    from app.signals.engine import _frames

    close_time = candle_time + TF_DELTA[timeframe]
    async with sessions() as s:
        rows = (
            await s.execute(
                select(Execution, Signal)
                .join(Signal, Signal.id == Execution.signal_id)
                .where(Execution.status == "open", Execution.stage == 0)
            )
        ).all()
        due = []
        for e, signal in rows:
            cls = REGISTRY.get(signal.strategy)
            if (
                cls is None
                or not cls.ai_manage
                or cls.timeframe != timeframe
                or e.close_reason is not None  # a close is already on its way
                or e.fill_price is None
                or e.opened_at is None
                or as_utc(e.opened_at) > close_time - TF_DELTA[timeframe]  # one full bar first
            ):
                continue
            due.append((e, signal, cls))
        if not due:
            return []
        needed: set[Timeframe] = {timeframe, "H1", "H4"}
        for _, _, cls in due:
            needed |= set(cls.higher_timeframes)
        frames = await _frames(s, symbol, needed, candle_time)
        out = []
        for e, signal, _ in due:
            record = await check_trade(
                client, s, redis, symbol, e, signal, frames, timeframe, candle_time
            )
            if record is not None:
                s.add(record)
                out.append(record)
        await s.commit()
    return out


__all__ = ["SYSTEM", "decide", "manage_open_trades"]
