"""AI trade review (the "AI scalper", user request 2026-09-25): the model decides on a setup.

A strategy flagged `needs_ai` proposes a *provisional* setup (direction, entry, stop, targets)
with a confidence below the engine's threshold, so nothing is issued unless the model approves.
The model receives a compact packet of facts known at the bar close — recent candles, ATR,
RSI, EMA distances, the market structure on M5/H1/H4 (trend, nearest zones), session, spread,
the macro parts, news sentiment, the next high-impact event — and answers with JSON:
enter/skip, confidence, stop, two targets and a short Arabic reasoning.

Guardrails (the model cannot switch them off):
  * the direction is the setup's; the model only approves, skips or adjusts levels
  * a stop is always attached, on the losing side, 0.5–3 × ATR from the entry
  * target 1 within 0.8–2 R ("small, fast profit"), target 2 ≥ target 1; the engine takes half
    at target 1 and moves the stop to break-even, so the rest runs with no fixed limit
  * stop ≥ spread / max_cost_r (an M5 stop that costs are eating is skipped)
  * every risk limit, the news/spread/session filters and the kill switch apply afterwards
No AI (no provider, budget, error) = no trade from this strategy, never a blind entry.
"""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import AIClient, AIUnavailableError
from app.analysis.indicators import atr, ema, rsi
from app.analysis.macro import macro_details
from app.analysis.market_structure import TREND_NAMES, snapshot
from app.data.types import TF_DELTA, Timeframe, as_utc
from app.models.market import EconomicEvent
from app.signals.filters import trading_session
from app.strategies.base import Reason, Vote

log = structlog.get_logger()

SYSTEM = (
    "You are a disciplined intraday gold (XAU/USD) trader reviewing one proposed scalp on the "
    "5-minute chart. Judge the setup from the facts given (price action, market structure on "
    "M5/H1/H4, volatility, session, spread, macro, news, upcoming events). Enter only when the "
    "odds are clearly favourable; skipping is free, a bad trade is not. Never trade into a "
    "high-impact event within 30 minutes or against a strong higher-timeframe trend. Keep the "
    "stop behind the structure that invalidates the idea (0.5–3 ATR). The setup's stop and "
    "targets are only placeholders from a rule: judge the ENTRY (location, structure, "
    "momentum, context), then set your own stop and targets — target 1 small (0.8–2 R, it "
    "closes half the position and moves the stop to break-even), target 2 at the next "
    "liquidity or zone. Do not reject a good entry because of the placeholder targets. "
    "Answer with JSON only. `reasoning`: at most 3 short lines in Arabic, facts-based, no "
    "promises."
)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["enter", "skip"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "stop_loss": {"type": "number"},
        "take_profit_1": {"type": "number"},
        "take_profit_2": {"type": "number"},
        "reasoning": {"type": "string"},
    },
    "required": ["decision", "confidence", "reasoning"],
}
STOP_ATR = (0.5, 3.0)
TP1_R = (0.8, 2.0)
MIN_CONFIDENCE = 0.6  # below this the model's "enter" is treated as a skip


async def build_packet(
    session: AsyncSession,
    redis: Redis,
    symbol: str,
    frames: dict[Timeframe, pd.DataFrame],
    timeframe: Timeframe,
    at: datetime,
    vote: Vote,
) -> dict[str, Any]:
    base = frames[timeframe]
    tail = base.iloc[-12:]
    a = atr(base, 14)
    c = base["close"]
    packet: dict[str, Any] = {
        "time_utc": at.isoformat(),
        "session": trading_session(at),
        "timeframe": timeframe,
        "candles": [
            {
                "t": pd.Timestamp(t).strftime("%H:%M"),
                "o": round(float(r.open), 2),
                "h": round(float(r.high), 2),
                "l": round(float(r.low), 2),
                "c": round(float(r.close), 2),
            }
            for t, r in tail.iterrows()
        ],
        "atr14": round(float(a.iloc[-1]), 2),
        "atr_regime": round(float(a.iloc[-1] / atr(base, 100).iloc[-1]), 2),
        "rsi14": round(float(rsi(c, 14).iloc[-1]), 1),
        "ema_distance_atr": {
            str(n): round(float((c.iloc[-1] - ema(c, n).iloc[-1]) / a.iloc[-1]), 2)
            for n in (20, 50, 200)
        },
        "structure": {},
        "setup": {
            "direction": vote.direction,
            "entry": round(vote.entry, 2),
            "stop_loss": round(vote.stop_loss, 2),
            "placeholder_targets": [round(t, 2) for t in vote.take_profits],
            "reasons": [r.code for r in vote.reasons if r.code != "ai_pending"],
        },
    }
    for tf in (timeframe, "H1", "H4"):
        frame = frames.get(tf)
        if frame is None or len(frame) < 60:
            continue
        snap = snapshot(frame.iloc[-600:])
        packet["structure"][tf] = {
            "trend": snap["trend"],
            "last_swings": [
                f"{w['label'] or w['kind']}@{w['price']:.2f}" for w in snap["swings"][-4:]
            ],
            "zones": [f"{z['kind']} {z['centre']:.2f} x{z['touches']}" for z in snap["zones"][:4]],
        }
    try:
        spread = await redis.get(f"market:spread:{symbol}")
        packet["spread"] = float(spread) if spread else None
    except Exception:
        packet["spread"] = None
    macro = await macro_details(session, at)
    packet["macro"] = macro
    event = await session.scalar(
        select(EconomicEvent)
        .where(
            EconomicEvent.time >= at - timedelta(minutes=15),
            EconomicEvent.time <= at + timedelta(hours=2),
            EconomicEvent.impact == "high",
        )
        .order_by(EconomicEvent.time)
        .limit(1)
    )
    packet["next_high_impact_event"] = (
        {
            "title": event.title,
            "country": event.country,
            "minutes_from_now": round((as_utc(event.time) - at).total_seconds() / 60),
        }
        if event
        else None
    )
    return packet


def apply_review(vote: Vote, answer: dict[str, Any], atr_value: float, spread: float,
                 max_cost_r: float = 0.15) -> tuple[Vote | None, str]:  # fmt: skip
    """The reviewed vote (None = skip) and why. Levels are clamped to the guardrails."""
    decision = str(answer.get("decision", "skip")).lower()
    try:
        confidence = float(answer.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    summary = " ".join(str(answer.get("reasoning", "")).split())[:400]
    if decision != "enter":
        return None, f"skip: {summary}"
    if confidence < MIN_CONFIDENCE:
        return None, f"low confidence {confidence:.2f}: {summary}"
    sign = 1 if vote.direction == "BUY" else -1
    e = vote.entry

    def num(key: str, default: float) -> float:
        try:
            v = float(answer.get(key, default))
        except (TypeError, ValueError):
            return default
        return v if v == v else default  # NaN → default

    stop = num("stop_loss", vote.stop_loss)
    dist = sign * (e - stop)
    if dist <= 0:
        stop = vote.stop_loss
        dist = sign * (e - stop)
    lo, hi = STOP_ATR[0] * atr_value, STOP_ATR[1] * atr_value
    dist = min(max(dist, lo), hi)
    if dist < spread / max_cost_r:
        return None, f"stop too tight for the spread ({dist:.2f} vs {spread:.2f})"
    stop = round(e - sign * dist, 3)
    tp1 = num("take_profit_1", e + sign * vote.risk_reward * dist)
    r1 = sign * (tp1 - e) / dist
    r1 = min(max(r1, TP1_R[0]), TP1_R[1])
    tp1 = round(e + sign * r1 * dist, 3)
    tp2 = num("take_profit_2", e + sign * max(2.5, r1 + 1) * dist)
    r2 = sign * (tp2 - e) / dist
    r2 = max(r2, r1 + 0.5)
    tp2 = round(e + sign * r2 * dist, 3)
    reasons = (
        *(r for r in vote.reasons if r.code != "ai_pending"),
        Reason("ai_review", {"confidence": round(confidence, 2), "summary": summary}),
    )
    return (
        replace(
            vote,
            stop_loss=stop,
            take_profits=(tp1, tp2),
            confidence=round(confidence, 3),
            reasons=reasons,
        ),
        f"enter {confidence:.2f}: {summary}",
    )


async def review_vote(
    client: AIClient | None,
    session: AsyncSession,
    redis: Redis,
    symbol: str,
    vote: Vote,
    frames: dict[Timeframe, pd.DataFrame],
    timeframe: Timeframe,
    at: datetime,
    *,
    max_cost_r: float = 0.15,
    assumed_spread: float = 0.35,
) -> Vote | None:
    """Ask the model about a provisional vote. None when it skips or AI is unavailable."""
    if client is None or not client.available:
        log.info("ai_review_unavailable", reason="no_provider", strategy_vote=vote.direction)
        return None
    packet = await build_packet(session, redis, symbol, frames, timeframe, at, vote)
    base = frames[timeframe]
    atr_value = float(atr(base, 14).iloc[-1])
    spread = packet.get("spread") or assumed_spread
    try:
        answer = await client.structured(
            feature="trade_review",
            tier="fast",
            system=SYSTEM,
            prompt="Facts (JSON):\n" + json.dumps(packet, default=str),
            schema=SCHEMA,
            max_tokens=400,
            essential=False,
        )
    except AIUnavailableError as exc:
        log.info("ai_review_unavailable", reason=exc.reason)
        return None
    reviewed, why = apply_review(vote, answer, atr_value, spread, max_cost_r)
    log.info(
        "ai_review",
        direction=vote.direction,
        decision="enter" if reviewed else "skip",
        why=why[:200],
        bar=(at - TF_DELTA[timeframe]).isoformat(),
    )
    return reviewed


__all__ = ["TREND_NAMES", "apply_review", "build_packet", "review_vote"]
