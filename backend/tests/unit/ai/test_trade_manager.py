"""AI trade manager: the model re-checks open ai_scalper trades and may close them."""

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

import fakeredis
import pandas as pd
from sqlalchemy import select

from app.ai.client import AIClient, Completion
from app.ai.trade_manager import decide, manage_open_trades
from app.execution.worker import COMMANDS_KEY
from app.models.ai import AiTradeCheck
from app.models.execution import Execution
from app.models.signals import Signal
from tests.unit.ai.test_ai_trader import _store
from tests.unit.analysis.helpers import random_walk


class Backend:
    def __init__(self, answer: dict[str, Any] | None) -> None:
        self.answer, self.prompts = answer, []  # None = the API fails

    async def complete(self, **kwargs: Any) -> Completion:
        self.prompts.append(kwargs["prompt"])
        if self.answer is None:
            raise RuntimeError("400 Bad Request: User location is not supported")
        return Completion(json.dumps(self.answer), self.answer, 400, 50)


def test_decide_holds_unless_a_confident_close() -> None:
    assert decide({"decision": "close", "confidence": 0.8, "reasoning": "كسر الدعم"})[0]
    assert not decide({"decision": "close", "confidence": 0.5})[0]  # not sure enough
    assert not decide({"decision": "hold", "confidence": 0.9})[0]
    assert not decide({"decision": "close", "confidence": "high"})[0]  # garbage → hold
    assert not decide({})[0]


async def _open_trade(sessions, m5: pd.DataFrame, *, stage: int = 0, minutes: int = 30) -> str:  # type: ignore[no-untyped-def]
    last = m5.index[-1].to_pydatetime()
    price = float(m5["close"].iloc[-1])
    async with sessions() as s:
        sig = Signal(
            timeframe="M5",
            candle_time=last - timedelta(minutes=minutes + 5),
            direction="BUY",
            entry=Decimal(str(round(price, 2))),
            stop_loss=Decimal(str(round(price - 4, 2))),
            take_profits={"values": [price + 4, price + 10]},
            risk_reward=Decimal("1.75"),
            confidence=Decimal("0.7"),
            strategy="ai_scalper",
            votes={"items": []},
            reasons={
                "items": [
                    {"code": "support_touch", "params": {}},
                    {"code": "ai_review", "params": {"summary": "ارتداد من الدعم"}},
                ]
            },
            status="open",
            valid_until=last,
        )
        s.add(sig)
        await s.flush()
        e = Execution(
            signal_id=sig.id,
            actor="auto",
            broker="fake",
            symbol="XAUUSD",
            side="BUY",
            status="open" if stage == 0 else "partial",
            stage=stage,
            lots=Decimal("0.1"),
            fill_price=Decimal(str(round(price, 2))),
            stop_loss=Decimal(str(round(price - 4, 2))),
            tp1=Decimal(str(round(price + 4, 2))),
            ticket="7",
            opened_at=last - timedelta(minutes=minutes),
        )
        s.add(e)
        await s.commit()
        return str(e.id)


async def test_a_confident_close_sends_the_close_command(sessions) -> None:  # type: ignore[no-untyped-def]
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    m5 = random_walk(288 * 40, seed=11, freq="5min")
    await _store(sessions, m5)
    eid = await _open_trade(sessions, m5)
    bar = m5.index[-1].to_pydatetime()
    backend = Backend({"decision": "close", "confidence": 0.75, "reasoning": "إغلاق تحت الدعم"})

    checks = await manage_open_trades(
        AIClient(sessions, redis, backend), sessions, redis, "XAUUSD", "M5", bar
    )
    assert [c.decision for c in checks] == ["close"] and checks[0].acted
    command = json.loads(await redis.lpop(COMMANDS_KEY))
    assert command == {
        "op": "close",
        "execution_id": eid,
        "actor": "ai:trade_manager",
        "reason": "ai_exit",
        "only_stage": 0,
    }
    # The model saw the position and the market from the price now, not the entry setup.
    facts = json.loads(backend.prompts[0].split("\n", 1)[1])
    assert "setup" not in facts and facts["position"]["direction"] == "BUY"
    assert facts["position"]["minutes_open"] == 35
    assert facts["position"]["entry_review"] == "ارتداد من الدعم"
    assert "room_to_opposing_zone_atr" in facts
    assert "similar_paths" in facts and facts["similar_paths"] is None  # memory not seeded
    async with sessions() as s:
        row = await s.scalar(select(AiTradeCheck))
    assert row.confidence == 0.75 and str(row.execution_id) == eid


async def test_hold_failure_and_ineligible_trades_send_nothing(sessions) -> None:  # type: ignore[no-untyped-def]
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    m5 = random_walk(288 * 40, seed=12, freq="5min")
    await _store(sessions, m5)
    await _open_trade(sessions, m5)
    bar = m5.index[-1].to_pydatetime()

    async def run(answer: dict[str, Any] | None, tf: str = "M5") -> list[AiTradeCheck]:
        client = AIClient(sessions, redis, Backend(answer))
        return await manage_open_trades(client, sessions, redis, "XAUUSD", tf, bar)  # type: ignore[arg-type]

    assert [c.decision for c in await run({"decision": "hold", "confidence": 0.9})] == ["hold"]
    assert [c.decision for c in await run({"decision": "close", "confidence": 0.4})] == ["hold"]
    failed = await run(None)  # no AI = keep the trade, never a blind close
    assert [c.decision for c in failed] == ["unavailable"] and failed[0].detail == "api_error"
    assert await run({"decision": "close", "confidence": 0.9}, tf="M1") == []  # not its bar
    assert await manage_open_trades(None, sessions, redis, "XAUUSD", "M5", bar) == []
    assert await redis.llen(COMMANDS_KEY) == 0


async def test_new_or_partial_trades_are_not_checked(sessions) -> None:  # type: ignore[no-untyped-def]
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    m5 = random_walk(288 * 40, seed=13, freq="5min")
    await _store(sessions, m5)
    bar = m5.index[-1].to_pydatetime()
    await _open_trade(sessions, m5, minutes=-2)  # opened inside the closing bar: too early
    client = AIClient(sessions, redis, Backend({"decision": "close", "confidence": 0.9}))
    assert await manage_open_trades(client, sessions, redis, "XAUUSD", "M5", bar) == []
    async with sessions() as s:  # after TP1 the trailing stop manages it
        e = await s.scalar(select(Execution))
        e.opened_at, e.stage, e.status = e.opened_at - timedelta(hours=1), 1, "partial"
        await s.commit()
    assert await manage_open_trades(client, sessions, redis, "XAUUSD", "M5", bar) == []
