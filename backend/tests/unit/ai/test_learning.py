"""Weekly learning report: facts, suggestions, storage, Telegram and the admin API."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis

from app.ai.learning import REPORT_KEY, generate_learning_report, suggestions
from app.models.ai import SetupOutcome
from app.models.signals import SystemState
from app.notifications.templates import learning_report_message


def _report(**over: Any) -> dict[str, Any]:
    empty = {"reviews": 0, "resolved": 0, "win_rate": None, "avg_r": None, "profit_factor": None}
    report: dict[str, Any] = {
        "entry_all": {
            "by_decision": {"enter": dict(empty), "skip": dict(empty), "unavailable": dict(empty)},
            "selection_edge_r": None,
        },
        "early_exits": {
            "ai_exit": {"closed": 0, "resolved": 0, "actual_r": 0, "held_r": 0, "saved_r": 0},
            "timeout": {"closed": 0, "resolved": 0, "actual_r": 0, "held_r": 0, "saved_r": 0},
        },
        "groups": {"proposals": 0, "worst": [], "best": [], "by_room": {}},
    }
    report.update(over)
    return report


def test_suggestions_follow_the_numbers_and_never_guess() -> None:
    assert suggestions(_report()) == [
        "لا توجد عينات كافية لاقتراح تغيير بعد. يُعاد التقييم الأسبوع القادم."
    ]
    report = _report()
    report["entry_all"]["by_decision"]["enter"]["resolved"] = 25
    report["entry_all"]["selection_edge_r"] = -0.3
    report["early_exits"]["ai_exit"].update(resolved=12, saved_r=-3.5)
    report["groups"]["worst"] = [
        {
            "setup": "resistance_touch",
            "h1_trend": "sideways",
            "session": "asia",
            "n": 20,
            "avg_r": -0.5,
        }
    ]
    report["groups"]["by_room"] = {"0.8-1": {"n": 18, "avg_r": -0.2}}
    out = suggestions(report)
    assert len(out) == 4
    assert "أسوأ من التخطي" in out[0]
    assert "إغلاق الذكاء الاصطناعي خسر -3.50R" in out[1]
    assert "لمس مقاومة مع H1 جانبي في آسيا" in out[2]
    assert "1 ATR" in out[3]


async def test_report_is_built_stored_and_announced(sessions) -> None:  # type: ignore[no-untyped-def]
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    now = datetime(2026, 10, 11, 6, 0, tzinfo=UTC)
    async with sessions() as s:
        for i in range(16):  # one losing group with enough samples
            s.add(
                SetupOutcome(
                    strategy="ai_scalper",
                    source="review",
                    ref=str(i),
                    time=now - timedelta(days=2),
                    direction="SELL",
                    setup="resistance_touch",
                    h1_trend="sideways",
                    session="asia",
                    room_bucket="<0.5",
                    decision="skip",
                    result_r=-1.0 if i % 4 else 1.0,
                )
            )
        await s.commit()
    pubsub = redis.pubsub()
    await pubsub.subscribe("events:system")
    async with sessions() as s:
        report = await generate_learning_report(s, redis, now)
    assert report["groups"]["worst"][0]["n"] == 16
    assert any("لمس مقاومة مع H1 جانبي في آسيا" in x for x in report["suggestions"])
    assert "اقتراحات (لا يُطبّق شيء تلقائياً)" in report["text"]
    async with sessions() as s:
        stored = await s.get(SystemState, REPORT_KEY)
    assert stored is not None and stored.value["text"] == report["text"]
    message = None
    for _ in range(5):
        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.2)
        if message:
            break
    assert message is not None and json.loads(message["data"])["type"] == "report.learning"
    assert learning_report_message(report).startswith("🧠 <b>تقرير التعلّم الأسبوعي")
