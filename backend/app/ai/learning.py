"""Weekly learning report (user request 2026-10-07): what the AI strategy's results teach.

    python -m app.ai.learning          build it now, store it and announce it

Every Sunday (Celery beat) the facts are gathered from the records the platform keeps:
  entry       the model's selection: R of the proposals it entered vs those it skipped (the rule
              counterfactual, app.ai.reviews), this week and since the start
  early exits the trades closed early (AI exit, time stop) against the same trades held
              (app.ai.memory.follow_early_closes)
  trades      the week's live trades of the strategy (realized R)
  groups      the last 30 days of proposals by setup, H1 trend and session, and by room to the
              opposing zone: the best and worst groups with enough samples
  checks      how often the trade manager held, closed or could not answer
Then plain rules turn the numbers into suggestions. Nothing is changed automatically: every
suggestion needs a person to apply it. The text is a template (no AI), stored in system_state
(`learning_report:latest`) and announced as `report.learning` (Telegram + the admin page).
"""

import asyncio
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.memory import EARLY_CLOSES, stats
from app.ai.reviews import selection_report
from app.core.events import publish
from app.models.ai import AiTradeCheck, SetupOutcome
from app.models.execution import Execution
from app.models.signals import Signal, SystemState

log = structlog.get_logger()

REPORT_KEY = "learning_report:latest"
WEEK = timedelta(days=7)
GROUP_DAYS = 30
MIN_GROUP = 15  # a group needs this many resolved proposals to be named
MIN_EDGE = 20  # entered proposals before the selection edge is judged
MIN_EARLY = 10  # early exits before their value is judged

SETUP_AR = {
    "support_touch": "لمس دعم",
    "resistance_touch": "لمس مقاومة",
    "ltf_sweep": "كسح قمة/قاع",
}
TREND_AR = {"up": "H1 صاعد", "down": "H1 هابط", "sideways": "H1 جانبي"}
SESSION_AR = {"asia": "آسيا", "london": "لندن", "new_york": "نيويورك"}
EXIT_AR = {"ai_exit": "إغلاق الذكاء الاصطناعي", "timeout": "المهلة الزمنية"}


async def _early_exits(session: AsyncSession, strategy: str) -> dict[str, Any]:
    rows = (
        await session.execute(
            select(Execution)
            .join(Signal, Signal.id == Execution.signal_id)
            .where(Signal.strategy == strategy, Execution.close_reason.in_(EARLY_CLOSES))
        )
    ).scalars()
    out: dict[str, Any] = {}
    for reason in EARLY_CLOSES:
        out[reason] = {"closed": 0, "resolved": 0, "actual_r": 0.0, "held_r": 0.0, "saved_r": 0.0}
    for e in rows:
        g = out[e.close_reason or ""]
        g["closed"] += 1
        held = (e.details or {}).get("if_held") or {}
        if held.get("outcome") and held.get("saved_r") is not None:
            g["resolved"] += 1
            g["actual_r"] += held["actual_r"]
            g["held_r"] += held["r"]
            g["saved_r"] += held["saved_r"]
    for g in out.values():
        for k in ("actual_r", "held_r", "saved_r"):
            g[k] = round(g[k], 2)
    return out


async def _groups(session: AsyncSession, strategy: str, now: datetime) -> dict[str, Any]:
    rows = (
        await session.execute(
            select(
                SetupOutcome.setup,
                SetupOutcome.h1_trend,
                SetupOutcome.session,
                SetupOutcome.room_bucket,
                SetupOutcome.result_r,
            ).where(
                SetupOutcome.strategy == strategy,
                SetupOutcome.source == "review",
                SetupOutcome.time >= now - timedelta(days=GROUP_DAYS),
            )
        )
    ).all()
    by_kind: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    by_room: dict[str, list[float]] = defaultdict(list)
    for setup, trend, sess, room, r in rows:
        by_kind[(setup, trend, sess)].append(float(r))
        by_room[room].append(float(r))
    kinds = [
        {"setup": k[0], "h1_trend": k[1], "session": k[2], **stats(v)}
        for k, v in by_kind.items()
        if len(v) >= MIN_GROUP
    ]
    kinds.sort(key=lambda g: g["avg_r"])
    return {
        "proposals": len(rows),
        "worst": [g for g in kinds if g["avg_r"] < 0][:3],
        "best": [g for g in reversed(kinds) if g["avg_r"] > 0][:3],
        "by_room": {k: stats(v) for k, v in sorted(by_room.items())},
    }


def suggestions(report: dict[str, Any]) -> list[str]:
    out: list[str] = []
    entry = report["entry_all"]["by_decision"]
    entered, edge = entry["enter"], report["entry_all"]["selection_edge_r"]
    if (entered.get("resolved") or 0) >= MIN_EDGE and edge is not None:
        if edge < 0:
            out.append(
                f"اختيار النموذج أسوأ من التخطي بفارق {edge:+.2f}R لكل إعداد: راجع تعليمات "
                "الدخول أو ارفع حد الثقة."
            )
        elif edge >= 0.2:
            out.append(f"اختيار النموذج يضيف {edge:+.2f}R لكل إعداد مقارنة بالتخطي: أبقه.")
    for reason, g in report["early_exits"].items():
        if g["resolved"] >= MIN_EARLY:
            name = EXIT_AR[reason]
            if g["saved_r"] < 0:
                out.append(
                    f"{name} خسر {g['saved_r']:+.2f}R مقارنة بإبقاء الصفقات ({g['resolved']} "
                    "صفقة): فكّر بإيقافه أو تخفيفه."
                )
            else:
                out.append(f"{name} وفّر {g['saved_r']:+.2f}R على {g['resolved']} صفقة: أبقه.")
    for g in report["groups"]["worst"]:
        if g["avg_r"] <= -0.3:
            out.append(
                f"فئة {_group_name(g)} خاسرة ({g['avg_r']:+.2f}R على {g['n']} إعداداً في "
                f"{GROUP_DAYS} يوماً): فكّر بتخطيها."
            )
    room = report["groups"]["by_room"].get("0.8-1") or {}
    if (room.get("n") or 0) >= MIN_GROUP and (room.get("avg_r") or 0) < 0:
        out.append(
            f"الإعدادات بمسافة 0.8–1 ATR خسرت ({room['avg_r']:+.2f}R على {room['n']}): فكّر "
            "بإعادة شرط المسافة إلى 1 ATR."
        )
    if not out:
        out.append("لا توجد عينات كافية لاقتراح تغيير بعد. يُعاد التقييم الأسبوع القادم.")
    return out


def _group_name(g: dict[str, Any]) -> str:
    return (
        f"{SETUP_AR.get(g['setup'], g['setup'])} مع {TREND_AR.get(g['h1_trend'], g['h1_trend'])}"
        f" في {SESSION_AR.get(g['session'], g['session'])}"
    )


def _fmt(s: dict[str, Any]) -> str:
    if not s.get("n") and not s.get("resolved"):
        return "لا يوجد"
    n = s.get("resolved", s.get("n"))
    win = f"{s['win_rate'] * 100:.0f}%" if s.get("win_rate") is not None else "–"
    avg = f"{s['avg_r']:+.2f}R" if s.get("avg_r") is not None else "–"
    return f"{n} · ربح {win} · متوسط {avg}"


def render(report: dict[str, Any]) -> str:
    week, alltime = report["entry_week"]["by_decision"], report["entry_all"]["by_decision"]
    lines = [
        f"الفترة: آخر 7 أيام حتى {report['generated_at'][:10]}",
        "",
        "قرار الدخول (نتيجة الإعداد بقواعده):",
        f"• دخل هذا الأسبوع: {_fmt(week['enter'])}",
        f"• تخطّى هذا الأسبوع: {_fmt(week['skip'])}",
        f"• منذ البداية: دخل {_fmt(alltime['enter'])} | تخطّى {_fmt(alltime['skip'])}",
        "",
        f"الصفقات الحقيقية هذا الأسبوع: {_fmt(report['trades_week'])}",
        "",
        "الإغلاق المبكر مقارنة بإبقاء الصفقة:",
    ]
    for reason, g in report["early_exits"].items():
        lines.append(
            f"• {EXIT_AR[reason]}: {g['closed']} صفقة، حُسم منها {g['resolved']}، "
            f"الفرق {g['saved_r']:+.2f}R"
        )
    checks = report["checks_week"]
    lines += [
        f"• فحوص الصفقات المفتوحة هذا الأسبوع: إبقاء {checks.get('hold', 0)}، "
        f"إغلاق {checks.get('close', 0)}، تعذّر {checks.get('unavailable', 0)}",
        "",
        f"الفئات في آخر {GROUP_DAYS} يوماً ({report['groups']['proposals']} إعداداً):",
    ]
    for label, key in (("الأسوأ", "worst"), ("الأفضل", "best")):
        for g in report["groups"][key]:
            lines.append(f"• {label}: {_group_name(g)} — {_fmt(g)}")
    lines += ["", "اقتراحات (لا يُطبّق شيء تلقائياً):"]
    lines += [f"• {s}" for s in report["suggestions"]]
    return "\n".join(lines)


async def build_learning_report(
    session: AsyncSession, now: datetime, strategy: str = "ai_scalper"
) -> dict[str, Any]:
    since = now - WEEK
    trades = (
        await session.scalars(
            select(SetupOutcome.result_r).where(
                SetupOutcome.strategy == strategy,
                SetupOutcome.source == "trade",
                SetupOutcome.time >= since,
            )
        )
    ).all()
    rows = (
        await session.execute(
            select(AiTradeCheck.decision, func.count())
            .where(AiTradeCheck.strategy == strategy, AiTradeCheck.created_at >= since)
            .group_by(AiTradeCheck.decision)
        )
    ).all()
    checks: dict[str, int] = {str(d): int(n) for d, n in rows}
    report: dict[str, Any] = {
        "strategy": strategy,
        "generated_at": now.isoformat(),
        "entry_week": await selection_report(session, strategy, since),
        "entry_all": await selection_report(session, strategy),
        "trades_week": stats([float(r) for r in trades]),
        "early_exits": await _early_exits(session, strategy),
        "checks_week": checks,
        "groups": await _groups(session, strategy, now),
    }
    report["suggestions"] = suggestions(report)
    report["text"] = render(report)
    return report


async def generate_learning_report(
    session: AsyncSession, redis: Redis, now: datetime
) -> dict[str, Any]:
    report = await build_learning_report(session, now)
    row = await session.get(SystemState, REPORT_KEY)
    if row is None:
        session.add(SystemState(key=REPORT_KEY, value=report))
    else:
        row.value = report
    await session.commit()
    await publish(redis, "system", "report.learning", report)
    log.info("learning_report", suggestions=len(report["suggestions"]))
    return report


async def latest_report(session: AsyncSession) -> dict[str, Any] | None:
    row = await session.get(SystemState, REPORT_KEY)
    return dict(row.value) if row else None


async def _main() -> int:
    from app.db import dispose_engine, get_sessionmaker
    from app.redis_client import close_redis, get_redis

    async with get_sessionmaker()() as s:
        report = await generate_learning_report(s, get_redis(), datetime.now(UTC))
    await dispose_engine()
    await close_redis()
    print(report["text"])
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
