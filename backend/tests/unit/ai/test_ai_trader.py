"""AI scalper: the deterministic setups, the reviewer's guardrails, the engine wiring, the
OpenAI-compatible backend and the forward-test gate."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import fakeredis
import httpx
import pytest
from sqlalchemy import select

from app.ai.client import AIClient, OpenAICompatibleBackend
from app.ai.trader import apply_review
from app.data.resample import resample
from app.execution.modes import strategy_eligibility, track_record
from app.models.backtest import BacktestRun
from app.models.signals import Signal, StrategyConfig
from app.signals.config import ensure_defaults
from app.signals.engine import SignalEngine
from app.strategies import AIScalper
from app.strategies.base import Reason, Vote
from tests.unit.analysis.helpers import random_walk
from tests.unit.backtest.test_round3_strategies import _check_causal_and_prefilter
from tests.unit.signals.conftest import configure


def vote(direction: str = "BUY") -> Vote:
    sign = 1 if direction == "BUY" else -1
    return Vote(
        direction=direction,  # type: ignore[arg-type]
        entry=2000.0,
        stop_loss=2000.0 - sign * 4.0,
        take_profits=(2000.0 + sign * 4.0, 2000.0 + sign * 10.0),
        confidence=0.5,
        reasons=(Reason("support_touch", {"touches": 2}), Reason("ai_pending", {})),
    )


# --- guardrails --------------------------------------------------------------------------------


def test_review_enter_adjusts_levels_within_guardrails() -> None:
    v, why = apply_review(
        vote(),
        {
            "decision": "enter",
            "confidence": 0.8,
            "stop_loss": 1990.0,  # 10 away = 2.5 ATR: allowed
            "take_profit_1": 2030.0,  # 3 R: clamped to 2 R
            "take_profit_2": 2001.0,  # below TP1: pushed to TP1 + 0.5 R
            "reasoning": "دعم قوي مع ترند صاعد على H1",
        },
        atr_value=4.0,
        spread=0.3,
    )
    assert v is not None and why.startswith("enter 0.80")
    assert v.stop_loss == 1990.0 and v.take_profits == (2020.0, 2025.0)
    assert v.confidence == 0.8
    assert [r.code for r in v.reasons] == ["support_touch", "ai_review"]
    assert "دعم قوي" in v.reasons[-1].params["summary"]


def test_review_never_removes_the_stop_or_flips_direction() -> None:
    # A stop on the wrong side falls back to the setup's stop; a stop too wide is clamped to 3 ATR.
    v, _ = apply_review(vote("SELL"), {"decision": "enter", "confidence": 0.9, "stop_loss": 1900.0},
                        atr_value=4.0, spread=0.3)  # fmt: skip
    assert v is not None and v.direction == "SELL" and v.stop_loss == 2004.0
    v, _ = apply_review(vote(), {"decision": "enter", "confidence": 0.9, "stop_loss": 1900.0},
                        atr_value=4.0, spread=0.3)  # fmt: skip
    assert v is not None and v.stop_loss == 1988.0  # 3 x ATR
    # A stop too tight for the spread: skipped rather than traded at a loss to costs.
    v, why = apply_review(vote(), {"decision": "enter", "confidence": 0.9, "stop_loss": 1999.0},
                          atr_value=0.5, spread=0.4)  # fmt: skip
    assert v is None and "spread" in why


def test_review_skip_low_confidence_and_garbage() -> None:
    assert apply_review(vote(), {"decision": "skip", "confidence": 0.9}, 4.0, 0.3)[0] is None
    assert apply_review(vote(), {"decision": "enter", "confidence": 0.4}, 4.0, 0.3)[0] is None
    v, _ = apply_review(
        vote(), {"decision": "enter", "confidence": "high", "stop_loss": "x"}, 4.0, 0.3
    )
    assert v is None  # unparsable confidence → 0 → skip
    v, _ = apply_review(vote(), {"decision": "enter", "confidence": 0.7}, 4.0, 0.3)
    assert v is not None and v.stop_loss == 1996.0 and v.take_profits[0] == 2004.0  # defaults


# --- strategy ----------------------------------------------------------------------------------


def test_ai_scalper_setups_are_causal_and_provisional() -> None:
    m5 = random_walk(288 * 100, seed=41, freq="5min")
    frames = {"M5": m5, "H1": resample(m5, "H1"), "H4": resample(m5, "H4")}
    s = AIScalper({"max_cost_r": 5.0})
    _check_causal_and_prefilter(s, frames, 288 * 70, "M5")
    feats = s.prepare(frames)
    from app.strategies.base import BarContext, FeatureView

    view = FeatureView(feats)
    votes = [
        v
        for i in range(s.warmup, len(feats))
        if s.candidates(feats)[i] and (v := s.evaluate(BarContext(view, i)))
    ]
    assert votes and all(v.confidence == 0.5 for v in votes)  # below the 0.6 threshold
    assert all(v.reasons[-1].code == "ai_pending" for v in votes)
    assert all(abs(v.take_profits[0] - v.entry) == pytest.approx(v.risk, abs=2e-3) for v in votes)


# --- engine wiring -----------------------------------------------------------------------------


class ScriptedBackend:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer, self.calls = answer, 0

    async def complete(self, **kwargs: Any) -> Any:
        from app.ai.client import Completion

        self.calls += 1
        assert kwargs["schema"] is not None and "setup" in kwargs["prompt"]
        if '"setup"' in kwargs["prompt"]:  # a real trade packet
            assert "placeholder_targets" in kwargs["prompt"]
            assert "risk_reward" not in kwargs["prompt"]
        return Completion(json.dumps(self.answer), self.answer, 500, 60)


async def _store(sessions, m5) -> None:  # type: ignore[no-untyped-def]
    from app.data.repository import upsert_candles
    from app.data.types import Candle

    async with sessions() as s:
        for tf, df in (("M5", m5), ("H1", resample(m5, "H1")), ("H4", resample(m5, "H4"))):
            await upsert_candles(
                s,
                "XAUUSD",
                tf,
                [
                    Candle(t.to_pydatetime(), r.open, r.high, r.low, r.close, r.volume)
                    for t, r in df.iterrows()
                ],
            )
        await s.commit()


async def test_engine_issues_ai_signals_only_when_the_model_approves(sessions) -> None:  # type: ignore[no-untyped-def]
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    m5 = random_walk(288 * 60, seed=43, freq="5min")
    await _store(sessions, m5)
    await configure(sessions, ai_scalper=True)
    s = AIScalper()
    frames = {"M5": m5, "H1": resample(m5, "H1"), "H4": resample(m5, "H4")}
    feats = s.prepare(frames)
    mask = s.candidates(feats)
    bar = feats.index[[i for i in range(len(feats)) if mask[i]][-1]]  # the last setup bar
    engine = SignalEngine(sessions, redis, "XAUUSD")

    # No AI provider: the proposal is dropped, nothing is recorded.
    await engine.on_candle_closed("M5", bar.to_pydatetime())
    async with sessions() as db:
        assert (await db.scalar(select(Signal))) is None

    # The model skips: still nothing.
    engine.ai = AIClient(sessions, redis, ScriptedBackend({"decision": "skip", "confidence": 0.9}))
    await engine.on_candle_closed("M5", bar.to_pydatetime())
    async with sessions() as db:
        assert (await db.scalar(select(Signal))) is None

    # The model approves: a signal with its confidence and reasoning.
    engine.ai = AIClient(
        sessions,
        redis,
        ScriptedBackend({"decision": "enter", "confidence": 0.82, "reasoning": "ارتداد من الدعم"}),
    )
    result = await engine.on_candle_closed("M5", bar.to_pydatetime())
    assert result.signal is not None and result.signal["strategy"] == "ai_scalper"
    assert result.signal["confidence"] == 0.82
    assert result.signal["reasons"][-1]["code"] == "ai_review"
    assert result.signal["stop_loss"] != result.signal["entry"]  # a stop is always attached


async def test_engine_reviews_with_the_configured_params(sessions, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.ai.trader as trader

    seen: dict[str, Any] = {}

    async def spy(*args: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(trader, "review_vote", spy)
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    m5 = random_walk(288 * 60, seed=43, freq="5min")
    await _store(sessions, m5)
    await configure(sessions, ai_scalper=True)
    async with sessions() as db:
        cfg = await db.get(StrategyConfig, "ai_scalper")
        cfg.params = {"max_cost_r": 0.3, "assumed_spread": 0.3}
        await db.commit()
    s = AIScalper({"max_cost_r": 0.3, "assumed_spread": 0.3})
    frames = {"M5": m5, "H1": resample(m5, "H1"), "H4": resample(m5, "H4")}
    feats = s.prepare(frames)
    mask = s.candidates(feats)
    bar = feats.index[[i for i in range(len(feats)) if mask[i]][-1]]
    await SignalEngine(sessions, redis, "XAUUSD").on_candle_closed("M5", bar.to_pydatetime())
    assert seen["max_cost_r"] == 0.3 and seen["assumed_spread"] == 0.3


# --- OpenAI-compatible backend -------------------------------------------------------------------


async def test_openai_compatible_backend_parses_json_and_reports_usage() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append({"url": str(request.url), "auth": request.headers.get("authorization"), **body})
        content = 'Sure:\n```json\n{"decision": "enter", "confidence": 0.7}\n```'
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 15},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = OpenAICompatibleBackend(http, "https://api.groq.com/openai/v1/", api_key="k")
    out = await backend.complete(
        model="llama-3.1-8b-instant",
        system="s",
        prompt="p",
        max_tokens=50,
        schema={"type": "object"},
    )
    assert out.data == {"decision": "enter", "confidence": 0.7}
    assert (out.input_tokens, out.output_tokens) == (120, 15)
    assert seen[0]["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert seen[0]["auth"] == "Bearer k" and seen[0]["response_format"] == {"type": "json_object"}
    assert "JSON schema" in seen[0]["messages"][0]["content"]


async def test_client_uses_configured_models_and_free_prices(sessions) -> None:  # type: ignore[no-untyped-def]
    from app.models.ai import AiUsage

    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    backend = ScriptedBackend({"ok": True})
    client = AIClient(
        sessions, redis, backend, models={"fast": "gemma", "smart": "llama-70b"}, provider="openai"
    )
    await client.structured(feature="x", system="s", prompt="setup", schema={"type": "object"})
    async with sessions() as s:
        row = await s.scalar(select(AiUsage))
    assert row.model == "gemma" and row.cost_usd == Decimal(0) and row.ok
    client.prices = (Decimal("0.5"), Decimal("1.5"))
    await client.structured(feature="x", system="s", prompt="setup", schema={"type": "object"})
    async with sessions() as s:
        rows = (await s.scalars(select(AiUsage).order_by(AiUsage.id))).all()
    assert float(rows[-1].cost_usd) == pytest.approx((0.5 * 500 + 1.5 * 60) / 1e6)
    client.max_calls_per_day = 2
    from app.ai.client import AIUnavailableError

    with pytest.raises(AIUnavailableError) as info:
        await client.text(feature="x", system="s", prompt="p")
    assert info.value.reason == "daily_cap"


# --- forward-test gate -------------------------------------------------------------------------


async def test_track_record_needs_100_trades_with_pf_1_3(sessions) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    async with sessions() as s:
        for i in range(120):
            s.add(
                Signal(
                    timeframe="M5",
                    candle_time=now - timedelta(minutes=5 * (i + 1)),
                    direction="BUY",
                    entry=Decimal("2000"),
                    stop_loss=Decimal("1995"),
                    take_profits={"values": [2005.0]},
                    risk_reward=Decimal("1"),
                    confidence=Decimal("0.7"),
                    strategy="ai_scalper",
                    votes={"items": []},
                    reasons={"items": []},
                    status="closed",
                    valid_until=now,
                    outcome="tp1" if i % 5 else "sl",
                    result_r=1.0 if i % 5 else -1.0,  # 4 wins : 1 loss → PF 4
                    outcome_at=now - timedelta(minutes=5 * i),
                )
            )
        await s.commit()
    async with sessions() as s:
        r = await track_record(s, "ai_scalper")
        assert r["trades"] == 100 and r["profit_factor"] == 4.0 and r["passed"] is True
        assert (await track_record(s, "london_breakout"))["passed"] is False


async def _add_results(sessions, results: list[float], strategy: str = "ai_scalper") -> None:  # type: ignore[no-untyped-def]
    """Closed paper signals in chronological order (the first result is the oldest)."""
    now = datetime.now(UTC)
    n = len(results)
    async with sessions() as s:
        for i, r in enumerate(results):
            age = timedelta(minutes=5 * (n - i))
            s.add(
                Signal(
                    timeframe="M5",
                    candle_time=now - age - timedelta(minutes=5),
                    direction="BUY",
                    entry=Decimal("2000"),
                    stop_loss=Decimal("1995"),
                    take_profits={"values": [2005.0]},
                    risk_reward=Decimal("1"),
                    confidence=Decimal("0.7"),
                    strategy=strategy,
                    votes={"items": []},
                    reasons={"items": []},
                    status="closed",
                    valid_until=now,
                    outcome="tp1" if r > 0 else "sl",
                    result_r=r,
                    outcome_at=now - age,
                )
            )
        await s.commit()


async def test_track_record_fails_on_a_deep_drawdown_despite_the_pf(sessions) -> None:  # type: ignore[no-untyped-def]
    # 20 losses in a row, then 80 wins: PF 4, but -18.2 % at 1 % risk per trade.
    await _add_results(sessions, [-1.0] * 20 + [1.0] * 80)
    async with sessions() as s:
        r = await track_record(s, "ai_scalper", risk_percent=1.0)
        assert r["profit_factor"] == 4.0 and r["max_drawdown_pct"] == 18.21
        assert r["passed"] is False
        # The same record at 0.5 % risk stays under the 15 % gate.
        assert (await track_record(s, "ai_scalper", risk_percent=0.5))["passed"] is True


async def test_ai_strategy_is_not_proven_by_its_rules_only_backtest(sessions) -> None:  # type: ignore[no-untyped-def]
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    now = datetime.now(UTC)
    passing = {"trades": 200, "profit_factor": 1.8, "max_drawdown_pct": 8.0}
    async with sessions() as s:
        await ensure_defaults(s)
        for name in ("ai_scalper", "london_breakout"):
            s.add(
                BacktestRun(
                    strategy=name,
                    status="done",
                    start=now,
                    end=now,
                    params={},
                    costs={},
                    config={},
                    metrics=passing,
                    finished_at=now,
                )
            )
        await s.commit()
    async with sessions() as s:
        ai = await strategy_eligibility(s, redis, await s.get(StrategyConfig, "ai_scalper"))
        lb = await strategy_eligibility(s, redis, await s.get(StrategyConfig, "london_breakout"))
    assert ai["demo_only"] is True  # still only its demo forward test
    assert lb["demo_only"] is False
    assert next(c for c in lb["criteria"] if c["key"] == "proven")["ok"] is True


async def test_openai_backend_retries_when_a_thinking_model_returns_no_text() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body["max_tokens"])
        if len(calls) == 1:  # the whole budget went to reasoning
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 60},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "الذهب معدن نفيس"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 30},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = OpenAICompatibleBackend(
        http, "http://localhost:11434/v1", extra={"reasoning_effort": "low"}
    )
    out = await backend.complete(model="m", system="s", prompt="p", max_tokens=60, schema=None)
    assert out.text == "الذهب معدن نفيس" and calls == [60, 240]
    assert (out.input_tokens, out.output_tokens) == (20, 90)  # both attempts are paid for


async def test_openai_backend_retries_503_then_succeeds(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import app.ai.client as client_module

    monkeypatch.setattr(client_module, "RETRY_DELAY", 0.0)
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) < 3:
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    backend = OpenAICompatibleBackend(http, "https://x/v1")
    out = await backend.complete(model="m", system="s", prompt="p", max_tokens=10, schema=None)
    assert out.text == "ok" and len(attempts) == 3


# --- scalper R:R and provider fallback ---------------------------------------------------------


def test_partial_exit_strategies_are_judged_on_both_targets() -> None:
    from app.strategies import LondonBreakout

    v = Vote(
        direction="BUY",
        entry=2000.0,
        stop_loss=1996.0,
        take_profits=(2004.0, 2010.0),  # 1 R and 2.5 R
        confidence=0.7,
        reasons=(),
    )
    assert AIScalper.signal_risk_reward(v) == pytest.approx(1.75)  # half at 1 R, half at 2.5 R
    assert LondonBreakout.signal_risk_reward(v) == pytest.approx(1.0)  # no partial override: TP1


async def test_a_failing_model_falls_back_to_the_next_one(sessions) -> None:  # type: ignore[no-untyped-def]
    from app.ai.client import AIUnavailableError, Completion
    from app.models.ai import AiUsage

    class Overloaded:
        def __init__(self, down: set[str]) -> None:
            self.down, self.seen = down, []

        async def complete(self, *, model: str, **_: Any) -> Any:
            self.seen.append(model)
            if model in self.down:
                raise httpx.HTTPStatusError("503", request=None, response=None)  # type: ignore[arg-type]
            return Completion("{}", {"ok": True}, 10, 5)

    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    backend = Overloaded({"lite-latest"})
    client = AIClient(
        sessions, redis, backend, models={"fast": "lite-latest"}, fallbacks=("lite-3.5", "flash")
    )
    assert await client.structured(feature="x", system="s", prompt="p", schema={}) == {"ok": True}
    assert backend.seen == ["lite-latest", "lite-3.5"]
    async with sessions() as s:
        rows = (await s.scalars(select(AiUsage).order_by(AiUsage.id))).all()
    assert [(r.model, r.ok) for r in rows] == [("lite-latest", False), ("lite-3.5", True)]

    backend.down = {"lite-latest", "lite-3.5", "flash"}
    with pytest.raises(AIUnavailableError):
        await client.structured(feature="x", system="s", prompt="p", schema={})
