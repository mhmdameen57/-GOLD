"""P6 AI layer with a fake model API: budget cap, cost log, sentiment, explanation fallback,
daily report, macro score causality."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import fakeredis
import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from app.ai.client import (
    HAIKU,
    SONNET,
    AIUnavailableError,
    ClaudeClient,
    cost_of,
    structured_schema,
    usage_summary,
)
from app.ai.explain import explain_signal, fallback_explanation
from app.ai.report import generate_daily_report, render_template
from app.ai.sentiment import score_pending, sentiment_summary
from app.analysis.macro import combine, component_series, score_at
from app.models.ai import AiUsage, DailyReport
from app.models.market import NewsItem
from app.models.signals import Signal

NOW = datetime(2026, 9, 25, 8, 0, tzinfo=UTC)


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass
class Block:
    type: str
    text: str = ""
    input: dict[str, Any] = field(default_factory=dict)


@dataclass
class Response:
    content: list[Block]
    usage: Usage
    stop_reason: str = "end_turn"


class FakeMessages:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply: Any = None
        self.fail = False

    async def create(self, **kwargs: Any) -> Response:
        self.calls.append(kwargs)
        if self.fail:
            raise TimeoutError("timed out")
        reply = self.reply(kwargs) if callable(self.reply) else self.reply
        return reply


class FakeAPI:
    def __init__(self) -> None:
        self.messages = FakeMessages()


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


def text_reply(text: str, tokens: tuple[int, int] = (1000, 200)) -> Response:
    return Response([Block("text", text=text)], Usage(*tokens))


# --- client ------------------------------------------------------------------------------------


async def test_cost_is_logged_and_budget_stops_calls(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    api = FakeAPI()
    api.messages.reply = text_reply("مرحبا", (1_000_000, 100_000))  # $2 + $1 on Sonnet 5
    client = ClaudeClient(sessions, redis, api, monthly_budget_usd=5.0)
    assert cost_of(SONNET, 1_000_000, 100_000) == Decimal("3")
    assert cost_of(HAIKU, 1_000_000, 0) == Decimal("1")
    assert cost_of("claude-haiku-5-5", 1_000_000, 1_000_000) == Decimal("0.6")

    pubsub = redis.pubsub()
    await pubsub.subscribe("events:system")
    await pubsub.get_message(timeout=0.1)

    assert await client.text(feature="explain", tier="smart", system="s", prompt="p") == "مرحبا"
    assert await client.text(feature="explain", tier="smart", system="s", prompt="p")  # $3 < 5
    with pytest.raises(AIUnavailableError) as info:  # $6 >= $5
        await client.text(feature="explain", tier="smart", system="s", prompt="p")
    assert info.value.reason == "budget"
    assert len(api.messages.calls) == 2
    with pytest.raises(AIUnavailableError):
        await client.text(feature="report", tier="smart", system="s", prompt="p")
    alerts = []
    while (m := await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)) is not None:
        alerts.append(json.loads(m["data"])["type"])
    assert alerts == ["ai.budget_exceeded"]  # once per month, not per refused call

    async with sessions() as s:
        summary = await usage_summary(s, datetime.now(UTC), 5.0)
    assert summary["monthly_cost"] == 6.0 and summary["by_feature"]["explain"]["calls"] == 2


async def test_no_key_and_api_errors_raise_unavailable(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(AIUnavailableError) as info:
        await ClaudeClient(sessions, redis, None).text(
            feature="x", tier="fast", system="s", prompt="p"
        )
    assert info.value.reason == "no_key"
    api = FakeAPI()
    api.messages.fail = True
    with pytest.raises(AIUnavailableError) as info:
        await ClaudeClient(sessions, redis, api).text(
            feature="x", tier="fast", system="s", prompt="p"
        )
    assert info.value.reason == "api_error"
    async with sessions() as s:
        row = await s.scalar(select(AiUsage))
    assert row.ok is False and "TimeoutError" in row.error  # failures are logged too


# --- sentiment ---------------------------------------------------------------------------------


async def test_sentiment_scores_batches_and_summarises(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        for i in range(25):
            s.add(
                NewsItem(
                    hash=f"h{i}",
                    source="Test",
                    title=f"Gold headline {i}",
                    url="https://x",
                    published_at=NOW - timedelta(hours=1, minutes=i),
                )
            )
        s.add(
            NewsItem(
                hash="old",
                source="Test",
                title="old",
                url="https://x",
                published_at=NOW - timedelta(days=5),
            )
        )
        await s.commit()

    def reply(kwargs: dict[str, Any]) -> Response:
        ids = [
            int(line.split(":")[0]) for line in kwargs["messages"][0]["content"].splitlines()[1:]
        ]
        items = [
            {"id": i, "sentiment": 0.8 if i % 2 else -0.2, "relevance": 1.0, "impact": "high"}
            for i in ids
        ]
        items.append({"id": 99999, "sentiment": 1, "relevance": 1, "impact": "high"})  # unknown id
        return text_reply(json.dumps({"items": items}), (2000, 500))

    api = FakeAPI()
    api.messages.reply = reply
    n = await score_pending(sessions, ClaudeClient(sessions, redis, api), NOW)
    assert n == 25 and len(api.messages.calls) == 2  # 20 + 5; the 5-day-old one is skipped
    # JSON outputs, not a forced tool call (a 400 on Opus 5.5, Sonnet 5.5 and Fable 5.x).
    call = api.messages.calls[0]
    assert "tool_choice" not in call and "tools" not in call
    assert call["output_config"]["format"]["type"] == "json_schema"
    async with sessions() as s:
        summary = await sentiment_summary(s, NOW)
    assert summary is not None and summary["count"] == 25
    assert summary["score"] == pytest.approx((13 * 0.8 - 12 * 0.2) / 25, abs=1e-3)
    assert summary["label"] == "bullish" and len(summary["headlines"]) == 3


def test_structured_schema_drops_what_json_outputs_refuse() -> None:
    from app.ai.trader import SCHEMA

    out = structured_schema(SCHEMA)
    assert out["additionalProperties"] is False
    assert out["properties"]["confidence"] == {"type": "number"}  # minimum/maximum removed
    assert SCHEMA["properties"]["confidence"]["maximum"] == 1  # the original is untouched
    nested = structured_schema(
        {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object"}}}}
    )
    assert nested["properties"]["items"]["items"]["additionalProperties"] is False


async def test_thinking_model_out_of_tokens_is_asked_again_with_room(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    api = FakeAPI()
    replies = iter(
        [
            Response([Block("thinking")], Usage(800, 900), stop_reason="max_tokens"),
            text_reply('{"decision": "skip"}', (800, 300)),
        ]
    )
    api.messages.reply = lambda _kwargs: next(replies)
    client = ClaudeClient(sessions, redis, api)
    answer = await client.structured(
        feature="trade_review", system="s", prompt="p", schema={"type": "object"}, max_tokens=900
    )
    assert answer == {"decision": "skip"}
    assert [c["max_tokens"] for c in api.messages.calls] == [900, 3600]
    async with sessions() as s:
        row = await s.scalar(select(AiUsage))
    assert (row.input_tokens, row.output_tokens) == (1600, 1200)  # both attempts are paid for


async def test_decision_deadline_gives_up_and_logs_it(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    class SlowMessages(FakeMessages):
        async def create(self, **kwargs: Any) -> Response:
            await asyncio.sleep(5)
            return text_reply("{}")

    api = FakeAPI()
    api.messages = SlowMessages()
    client = ClaudeClient(sessions, redis, api)
    with pytest.raises(AIUnavailableError) as info:
        await client.structured_with_model(
            feature="trade_review", system="s", prompt="p", schema={"type": "object"},
            deadline=0.05,
        )  # fmt: skip
    assert info.value.reason == "timeout"
    async with sessions() as s:
        row = await s.scalar(select(AiUsage))
    assert row.ok is False and row.error == "deadline: 0.05s"


# --- explanation -------------------------------------------------------------------------------


async def _signal(sessions) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    from app.signals.serialize import signal_to_dict

    async with sessions() as s:
        sig = Signal(
            timeframe="M15",
            candle_time=NOW,
            direction="BUY",
            entry=Decimal("2000"),
            stop_loss=Decimal("1995"),
            take_profits={"values": [2007.5, 2015.0]},
            risk_reward=Decimal("1.5"),
            confidence=Decimal("0.65"),
            strategy="london_breakout",
            votes={"items": []},
            reasons={"items": [{"code": "asian_range_break", "params": {"side": "high"}}]},
            status="active",
            valid_until=NOW + timedelta(hours=1),
        )
        s.add(sig)
        await s.commit()
        await s.refresh(sig)
        return signal_to_dict(sig)


async def test_explanation_uses_ai_or_falls_back(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    signal = await _signal(sessions)
    text = fallback_explanation(signal)
    assert "شراء" in text and "كسر النطاق الآسيوي" in text and "2,000.00" in text

    # No AI: the template is stored and announced.
    assert await explain_signal(sessions, redis, None, signal) == text
    api = FakeAPI()
    api.messages.reply = text_reply("\n".join(f"سطر {i}" for i in range(8)))
    stored = await explain_signal(sessions, redis, ClaudeClient(sessions, redis, api), signal)
    assert stored == "\n".join(f"سطر {i}" for i in range(5))  # at most 5 lines
    async with sessions() as s:
        assert (await s.scalar(select(Signal))).explanation == stored
    api.messages.fail = True  # an API failure falls back, never raises
    assert await explain_signal(sessions, redis, ClaudeClient(sessions, redis, api), signal) == text


# --- daily report ------------------------------------------------------------------------------


async def test_daily_report_once_per_local_day(sessions, redis) -> None:  # type: ignore[no-untyped-def]
    await _signal(sessions)
    row = await generate_daily_report(sessions, redis, None, NOW, tz="Asia/Kuwait")
    assert row is not None and row.source == "template" and row.day == date(2026, 9, 25)
    assert "تقرير الذهب الصباحي" in row.text and "ليست نصيحة مالية" in row.text
    assert await generate_daily_report(sessions, redis, None, NOW + timedelta(hours=3)) is None
    api = FakeAPI()
    api.messages.reply = text_reply("تقرير مكتوب")
    forced = await generate_daily_report(
        sessions, redis, ClaudeClient(sessions, redis, api), NOW, force=True
    )
    assert forced is not None and forced.source == "ai" and forced.text.startswith("تقرير مكتوب")
    async with sessions() as s:
        assert len((await s.scalars(select(DailyReport))).all()) == 1
    facts = forced.data
    assert facts["signals"]["total"] == 1 and set(facts["frames"]) == {"H1", "H4", "D1"}
    assert "لا توجد أحداث" in render_template(facts)


# --- macro score -------------------------------------------------------------------------------


def test_macro_components_signs_and_publication_lag() -> None:
    days = pd.bdate_range("2024-01-01", periods=60)
    dollar = pd.Series(np.linspace(100, 104, 60), index=days.date)  # dollar up 4 % → bearish
    real = pd.Series(np.linspace(2.0, 1.5, 60), index=days.date)  # real yields down → bullish
    comps = component_series(dollar, real)
    assert (comps["dollar"].dropna() < 0).all() and (comps["real_yield"].dropna() > 0).all()
    # The dollar observation of day d is usable only 10 days later.
    first_dollar = comps["dollar"].first_valid_index()
    assert first_dollar == pd.Timestamp(days[20], tz="UTC") + pd.Timedelta(days=10)
    times = pd.DatetimeIndex([pd.Timestamp(days[25], tz="UTC"), pd.Timestamp(days[59], tz="UTC")])
    scores = score_at(comps, times)
    assert scores.iloc[0] == pytest.approx(comps["real_yield"].asof(times[0]))  # dollar unknown
    assert -1 <= scores.iloc[1] <= 1
    assert combine(None, None, None) == 0.0
    assert combine(-1.0, 1.0, 1.0) == pytest.approx(0.2)
