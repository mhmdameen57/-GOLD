"""Agents committee: answer cleaning, per-stage keys, the engine in gate and shadow mode, the
fail-open rule, and the counterfactual report."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from sqlalchemy import select

from app.ai.agents.committee import Committee, stage_settings
from app.ai.agents.report import committee_report
from app.ai.agents.stages import ANALYSTS, STAGES, SYSTEMS, clean
from app.ai.client import AIClient, Completion
from app.models.ai import AgentReview, AiUsage
from app.models.signals import Signal
from app.signals.engine import SignalEngine
from tests.unit.signals.test_engine import BREAK_BAR, setup_london

ANALYST_ANSWER = {
    "analysis": ["checked"],
    "score": 0.3,
    "summary_ar": "مقبول",
    "regime": "trending_up",
    "style_fit": "good",
    "event_risk": "low",
    "gold_bias": "neutral",
    "quality": "acceptable",
    "risk_level": "low",
    "size": "full",
}


@pytest.fixture
async def redis():  # type: ignore[no-untyped-def]
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


class StageBackend:
    """Answers like each agent, recognised by its system prompt; records the facts it got."""

    def __init__(self, judge: dict[str, Any] | Exception, analyst: dict[str, Any] | None = None):
        self.judge, self.analyst = judge, analyst or ANALYST_ANSWER
        self.prompts: dict[str, str] = {}

    async def complete(self, **kw: Any) -> Completion:
        stage = next(s for s in STAGES if SYSTEMS[s] == kw["system"])
        self.prompts[stage] = kw["prompt"]
        if stage == "judge":
            if isinstance(self.judge, Exception):
                raise self.judge
            answer = self.judge
        else:
            answer = self.analyst
        return Completion(json.dumps(answer), answer, 300, 80)


def committee(sessions, redis, backend: StageBackend, mode: str, **kw: Any) -> Committee:  # type: ignore[no-untyped-def]
    clients = {
        stage: AIClient(sessions, redis, backend, models={"fast": f"m-{stage}", "smart": "x"})
        for stage in STAGES
    }
    return Committee(sessions, redis, clients, mode=mode, deadline=5, **kw)


# --- pure parts --------------------------------------------------------------------------------


def test_clean_clamps_scores_and_drops_unknown_values() -> None:
    out = clean(
        "regime",
        {
            "analysis": ["a", 2],
            "regime": "moon",  # not in the enum: dropped
            "style_fit": "good",
            "score": 3,  # clamped to 1
            "summary_ar": "x" * 900,
            "extra": "ignored",
        },
    )
    assert out == {
        "analysis": ["a", "2"],
        "style_fit": "good",
        "score": 1.0,
        "summary_ar": "x" * 600,
    }
    assert clean("judge", {"decision": "maybe", "confidence": "0.7"}) == {"confidence": 0.7}


def test_each_stage_has_its_own_key_and_model_with_shared_defaults() -> None:
    s = SimpleNamespace(
        agents_api_key="shared",
        agents_model="flash-lite",
        agent_news_api_key="news-key",
        agent_news_model="",
        agent_judge_api_key="",
        agent_judge_model="flash",
    )
    assert stage_settings(s, "news") == ("news-key", "flash-lite")
    assert stage_settings(s, "judge") == ("shared", "flash")


def test_from_settings_needs_a_judge_and_a_mode(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("AGENTS_MODE", "shadow")
    monkeypatch.setenv("AGENTS_API_KEY", "")
    monkeypatch.setenv("AGENT_JUDGE_API_KEY", "")
    monkeypatch.setenv("AGENT_NEWS_API_KEY", "k")
    try:
        assert Committee.from_settings(None, None) is None  # type: ignore[arg-type]  # no judge
        monkeypatch.setenv("AGENT_JUDGE_API_KEY", "j")
        get_settings.cache_clear()
        c = Committee.from_settings(None, None)  # type: ignore[arg-type]
        assert c is not None and sorted(c.clients) == ["judge", "news"]
        monkeypatch.setenv("AGENTS_MODE", "off")
        get_settings.cache_clear()
        assert Committee.from_settings(None, None) is None  # type: ignore[arg-type]
    finally:
        get_settings.cache_clear()


# --- the engine --------------------------------------------------------------------------------


async def test_gate_mode_vetoes_the_signal_and_records_every_agent(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    backend = StageBackend({"case_against": ["CPI"], "case_for": [], "decision": "skip",
                            "confidence": 0.3, "summary_ar": "خبر قريب"})  # fmt: skip
    engine = SignalEngine(sessions, redis)
    engine.committee = committee(sessions, redis, backend, "gate")
    sig = (await engine.on_candle_closed("M15", BREAK_BAR)).signal
    assert sig is not None and sig["status"] == "rejected" and sig["reject_reason"] == "AGENT_VETO"

    async with sessions() as s:
        review = (await s.scalars(select(AgentReview))).one()
        usage = (await s.scalars(select(AiUsage.feature))).all()
    assert str(review.signal_id) == sig["id"] and review.mode == "gate"
    assert review.decision == "skip" and review.summary == "خبر قريب"
    assert all(review.stages[st]["ok"] for st in STAGES), review.stages
    assert review.stages["judge"]["model"] == "m-judge"
    assert review.setup["entry"] == sig["entry"] and review.outcome == "pending"
    assert sorted(usage) == sorted(f"agent_{st}" for st in STAGES)  # one logged call each
    # Each analyst saw its own facts, and the judge saw their four reports.
    assert '"strategy_style"' in backend.prompts["regime"]
    assert '"headlines"' in backend.prompts["news"]
    assert '"room_to_opposing_zone_atr"' in backend.prompts["setup"]
    assert '"daily_loss_used_percent"' in backend.prompts["risk"]
    reports = json.loads(backend.prompts["judge"].split("\n", 1)[1])["reports"]
    assert sorted(reports) == sorted(ANALYSTS)


async def test_gate_mode_keeps_an_approved_signal(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    backend = StageBackend({"case_against": [], "case_for": ["trend"], "decision": "enter",
                            "confidence": 0.62, "summary_ar": "مقبولة"})  # fmt: skip
    engine = SignalEngine(sessions, redis)
    engine.committee = committee(sessions, redis, backend, "gate")
    sig = (await engine.on_candle_closed("M15", BREAK_BAR)).signal
    assert sig is not None and sig["status"] == "active"


@pytest.mark.parametrize(("fail_open", "status"), [(True, "active"), (False, "rejected")])
async def test_no_verdict_follows_fail_open(sessions, redis, fail_open, status) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    engine = SignalEngine(sessions, redis)
    backend = StageBackend(RuntimeError("503"))
    engine.committee = committee(sessions, redis, backend, "gate", fail_open=fail_open)
    sig = (await engine.on_candle_closed("M15", BREAK_BAR)).signal
    assert sig is not None and sig["status"] == status
    async with sessions() as s:
        review = (await s.scalars(select(AgentReview))).one()
    assert review.decision == "unavailable" and review.stages["judge"]["ok"] is False


async def test_shadow_mode_issues_first_and_reviews_afterwards(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await setup_london(sessions)
    backend = StageBackend({"case_against": ["x"], "case_for": [], "decision": "skip",
                            "confidence": 0.2, "summary_ar": "ضعيفة"})  # fmt: skip
    engine = SignalEngine(sessions, redis)
    engine.committee = committee(sessions, redis, backend, "shadow")
    sig = (await engine.on_candle_closed("M15", BREAK_BAR)).signal
    assert sig is not None and sig["status"] == "active"  # a skip changes nothing in shadow
    await engine.drain()
    async with sessions() as s:
        review = (await s.scalars(select(AgentReview))).one()
        stored = await s.get(Signal, review.signal_id)
    assert review.mode == "shadow" and review.decision == "skip"
    assert stored is not None and stored.status == "active"


# --- the report --------------------------------------------------------------------------------


async def test_report_compares_enter_and_skip_on_the_same_levels(sessions) -> None:  # type: ignore[no-untyped-def]
    t = datetime(2026, 12, 1, 8, tzinfo=UTC)
    rows = [
        ("enter", 0.4, 1.5),
        ("enter", 0.2, -1.0),
        ("skip", -0.5, -1.0),
        ("skip", 0.1, -1.0),
        ("unavailable", None, 2.0),
    ]
    async with sessions() as s:
        for i, (decision, score, r) in enumerate(rows):
            stage = {"ok": score is not None, "ms": 900, "answer": {"score": score}}
            s.add(
                AgentReview(
                    symbol="XAUUSD",
                    strategy="london_breakout",
                    timeframe="M15",
                    candle_time=t + timedelta(hours=i),
                    direction="BUY",
                    mode="shadow",
                    setup={"entry": 2000, "stop_loss": 1996, "take_profits": [2006, 2012]},
                    decision=decision,
                    stages={"setup": stage, "judge": {"ok": decision != "unavailable", "ms": 1500}},
                    outcome="tp1" if r > 0 else "sl",
                    result_r=r,
                )
            )
        await s.commit()
        report = await committee_report(s)
    assert report["reviews"] == 5
    assert report["by_decision"]["enter"]["avg_r"] == 0.25
    assert report["by_decision"]["skip"]["avg_r"] == -1.0
    assert report["selection_edge_r"] == 1.25
    setup = report["analysts"]["setup"]
    assert setup["supported"]["reviews"] == 3 and setup["not_supported"]["reviews"] == 1
    assert report["stages"]["judge"]["availability"] == 0.8
    assert report["stages"]["regime"]["answered"] == 0
