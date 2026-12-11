"""Agents committee: five model calls review every approved signal (user request 2026-12-11).

    regime ┐
    news   ├─ in parallel, each with its own facts, model and API key ─→ judge ─→ enter | skip
    setup  │
    risk   ┘

Each stage is its own `AIClient` on an OpenAI-compatible server (default: Gemini's), with its
own key (AGENT_<STAGE>_API_KEY, else AGENTS_API_KEY) and model. Separate keys keep each agent's
usage, quota and failures apart and let one be swapped without touching the others. Every call
is logged in `ai_usage` as feature `agent_<stage>`, under the same monthly budget and daily cap
as the other AI features.

Modes (AGENTS_MODE):
  off     nothing runs
  shadow  the signal is issued as usual; the committee runs afterwards and only records
  gate    the committee runs before the signal is issued; a judge "skip" rejects it
          (AGENT_VETO). No verdict (no key, error, timeout) follows AGENTS_FAIL_OPEN.

Every verdict is stored in `agent_reviews` with each agent's answer, and the signal's own levels
are followed afterwards whatever the verdict (app.ai.agents.report), so enter vs skip is measured
on the same trades. Shadow first: gate only once that report shows the skips were the losers.
"""

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx
import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.agents import facts as agent_facts
from app.ai.agents.stages import ANALYSTS, MAX_TOKENS, SCHEMAS, STAGES, SYSTEMS, clean
from app.ai.client import AIClient, AIUnavailableError, OpenAICompatibleBackend
from app.data.types import TF_DELTA, Timeframe, as_utc
from app.models.ai import AgentReview
from app.models.signals import Signal

log = structlog.get_logger()


@dataclass(frozen=True)
class Verdict:
    decision: str  # enter | skip | unavailable
    confidence: float | None
    summary: str | None
    review_id: int | None


def stage_settings(s: Any, stage: str) -> tuple[str, str]:
    """(api key, model) of one stage: its own, else the committee's defaults."""
    key = getattr(s, f"agent_{stage}_api_key", "") or s.agents_api_key
    model = getattr(s, f"agent_{stage}_model", "") or s.agents_model
    return key, model


class Committee:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        clients: dict[str, AIClient],
        *,
        mode: str = "shadow",
        deadline: float = 15.0,
        fail_open: bool = True,
    ) -> None:
        self.sessions, self.redis, self.clients = sessions, redis, clients
        self.mode, self.deadline, self.fail_open = mode, deadline, fail_open

    @classmethod
    def from_settings(
        cls, sessions: async_sessionmaker[AsyncSession], redis: Redis
    ) -> "Committee | None":
        """None when the mode is off or no stage has a key (nothing to run)."""
        from app.config import get_settings

        s = get_settings()
        if s.agents_mode == "off":
            return None
        clients: dict[str, AIClient] = {}
        http = httpx.AsyncClient(timeout=s.ai_timeout_seconds)
        for stage in STAGES:
            key, model = stage_settings(s, stage)
            if not key:
                continue
            backend = OpenAICompatibleBackend(http, s.agents_base_url, key)
            clients[stage] = AIClient(
                sessions,
                redis,
                backend,
                s.ai_monthly_budget_usd,
                {"fast": model, "smart": model},
                (Decimal(str(s.ai_price_in_usd)), Decimal(str(s.ai_price_out_usd))),
                s.ai_max_calls_per_day,
                "openai",
            )
        if "judge" not in clients:
            log.warning("agents_disabled", reason="no key for the judge")
            return None
        log.info("agents_ready", mode=s.agents_mode, stages=sorted(clients))
        return cls(
            sessions,
            redis,
            clients,
            mode=s.agents_mode,
            deadline=s.agents_deadline_seconds,
            fail_open=s.agents_fail_open,
        )

    # --- one stage ----------------------------------------------------------------------------

    async def _ask(self, stage: str, facts: dict[str, Any]) -> dict[str, Any]:
        client = self.clients.get(stage)
        if client is None:
            return {"ok": False, "error": "no_key", "ms": 0}
        t0 = time.perf_counter()
        try:
            answer, model = await client.structured_with_model(
                feature=f"agent_{stage}",
                system=SYSTEMS[stage],
                prompt="Facts (JSON):\n" + json.dumps(facts, default=str, ensure_ascii=False),
                schema=SCHEMAS[stage],
                max_tokens=MAX_TOKENS[stage],
                deadline=self.deadline,
            )
        except AIUnavailableError as exc:
            return {"ok": False, "error": exc.reason, "ms": _ms(t0)}
        except Exception as exc:  # a facts or parsing bug must not stop the others
            log.exception("agent_failed", stage=stage)
            return {"ok": False, "error": type(exc).__name__, "ms": _ms(t0)}
        return {"ok": True, "model": model, "answer": clean(stage, answer), "ms": _ms(t0)}

    # --- the committee ------------------------------------------------------------------------

    async def review(self, session: AsyncSession, signal: Signal, settings: Any) -> Verdict:
        """Run the committee on one signal (its levels are final) and store the verdict.
        The record is committed in a session of its own: the engine's pending work is not."""
        t0 = time.perf_counter()
        tf: Timeframe = signal.timeframe  # type: ignore[assignment]
        at = as_utc(signal.candle_time) + TF_DELTA[tf]
        try:
            per_stage = await self._facts(session, signal, tf, at, settings)
        except Exception:
            log.exception("agents_facts_failed", signal=str(signal.id))
            per_stage = {}
        analysts = await asyncio.gather(
            *(
                self._ask(stage, per_stage[stage]) if stage in per_stage else _missing("no_facts")
                for stage in ANALYSTS
            )
        )
        stages: dict[str, Any] = dict(zip(ANALYSTS, analysts, strict=True))
        reports = {
            stage: r["answer"] if r["ok"] else {"unavailable": r["error"]}
            for stage, r in stages.items()
        }
        trade = per_stage.get("trade", _trade(signal))
        stages["judge"] = await self._ask("judge", {"trade": trade, "reports": reports})

        judge = stages["judge"]
        decision, confidence, summary = "unavailable", None, None
        if judge["ok"] and judge["answer"].get("decision") in ("enter", "skip"):
            decision = judge["answer"]["decision"]
            confidence = judge["answer"].get("confidence")
            summary = judge["answer"].get("summary_ar")
        record = AgentReview(
            signal_id=signal.id,
            symbol=signal.symbol,
            strategy=signal.strategy,
            timeframe=signal.timeframe,
            candle_time=signal.candle_time,
            direction=signal.direction,
            mode=self.mode,
            setup=_trade(signal),
            decision=decision,
            confidence=confidence,
            summary=summary,
            stages=json.loads(json.dumps(stages, default=str)),
            elapsed_ms=_ms(t0),
        )
        async with AsyncSession(session.bind, expire_on_commit=False) as own:
            own.add(record)
            await own.commit()
        log.info(
            "agents_verdict",
            signal=str(signal.id),
            strategy=signal.strategy,
            decision=decision,
            ok=[s for s, r in stages.items() if r["ok"]],
            ms=record.elapsed_ms,
        )
        return Verdict(decision, confidence, summary, record.id)

    def vetoes(self, verdict: Verdict) -> bool:
        """Gate mode: does this verdict reject the signal?"""
        if verdict.decision == "skip":
            return True
        return verdict.decision == "unavailable" and not self.fail_open

    async def _facts(
        self, session: AsyncSession, signal: Signal, tf: Timeframe, at: datetime, settings: Any
    ) -> dict[str, dict[str, Any]]:
        from app.ai.trader import build_packet
        from app.analysis.macro import macro_details
        from app.signals.account import paper_snapshot

        frames = await agent_facts.load_frames(
            session,
            signal.symbol,
            {tf, "H1", "H4", *agent_facts.REGIME_TFS},
            as_utc(signal.candle_time),
        )
        out: dict[str, dict[str, Any]] = {"trade": _trade(signal)}
        out["regime"] = agent_facts.regime_facts(frames, signal, at)
        try:
            macro: dict[str, Any] | None = await macro_details(session, at)
        except Exception:
            macro = None
        out["news"] = await agent_facts.news_facts(session, signal, at, macro)
        if tf in frames:
            packet = await build_packet(
                session, self.redis, signal.symbol, frames, tf, at, agent_facts.vote_of(signal)
            )
            packet["setup"]["take_profits"] = packet["setup"].pop("placeholder_targets")
            packet["setup"]["risk_reward"] = float(signal.risk_reward)
            packet["setup"]["strategy"] = signal.strategy
            out["setup"] = packet
        try:
            account = await paper_snapshot(session, settings, at)
        except Exception:
            account = None
        out["risk"] = await agent_facts.risk_facts(
            session, self.redis, signal, at, settings, account
        )
        return out


def _trade(signal: Signal) -> dict[str, Any]:
    return {
        "strategy": signal.strategy,
        "timeframe": signal.timeframe,
        "direction": signal.direction,
        "entry": round(float(signal.entry), 2),
        "stop_loss": round(float(signal.stop_loss), 2),
        "take_profits": [round(float(t), 2) for t in (signal.take_profits or {}).get("values", [])],
        "risk_reward": float(signal.risk_reward),
    }


async def _missing(reason: str) -> dict[str, Any]:
    return {"ok": False, "error": reason, "ms": 0}


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)


__all__ = ["Committee", "Verdict", "stage_settings"]
