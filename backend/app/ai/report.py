"""Daily market report (P6-T04), once a day at REPORT_HOUR in REPORT_TIMEZONE.

Facts first (always, no AI): price, trend and nearest support/resistance per timeframe (the
market-structure algorithm), today's high-impact events, 24 h news sentiment, the macro score and
its parts, and the last 24 h of signals with their results. Then the text: Claude Sonnet writes
it from those facts only; without AI a template renders the same facts. Stored in
`daily_reports` (one per local day) and announced as `report.daily` (Telegram + dashboard).
"""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIClient, AIUnavailableError
from app.ai.sentiment import sentiment_summary
from app.analysis.macro import macro_details
from app.analysis.market_structure import snapshot
from app.core.events import publish
from app.data.repository import latest_candles
from app.data.resample import candles_to_frame
from app.data.types import as_utc
from app.models.ai import DailyReport
from app.models.market import EconomicEvent
from app.models.signals import Signal
from app.notifications.templates import REJECT, STRATEGY

log = structlog.get_logger()

TREND_AR = {"up": "صاعد", "down": "هابط", "sideways": "عرضي", None: "غير متاح"}
SYSTEM = (
    "أنت محلل لسوق الذهب. اكتب تقريراً صباحياً بالعربية لمتداول، من البيانات المعطاة فقط، "
    "في 12 سطراً على الأكثر: الصورة العامة (الترند على الأطر)، المستويات المهمة، أحداث اليوم "
    "وتأثيرها المحتمل، المشاعر والاقتصاد الكلي، وملخص إشارات الأمس. لا تضف أخباراً أو أرقاماً "
    "غير موجودة، ولا تعطِ توصية شراء أو بيع، ولا تستخدم Markdown."
)


def local_day(now: datetime, tz: str) -> date:
    return now.astimezone(ZoneInfo(tz)).date()


async def build_facts(session: AsyncSession, symbol: str, now: datetime, tz: str) -> dict[str, Any]:
    zone = ZoneInfo(tz)
    facts: dict[str, Any] = {"generated_at": now.isoformat(), "timezone": tz, "frames": {}}
    last = await latest_candles(session, symbol, "M1", limit=1)
    facts["price"] = round(last[-1].close, 2) if last else None
    for tf in ("H1", "H4", "D1"):
        candles = await latest_candles(session, symbol, tf, limit=600)
        if len(candles) < 50:
            facts["frames"][tf] = {"trend": None, "support": None, "resistance": None}
            continue
        snap = snapshot(candles_to_frame(candles))
        sup = next((z for z in snap["zones"] if z["kind"] == "support"), None)
        res = next((z for z in snap["zones"] if z["kind"] == "resistance"), None)
        facts["frames"][tf] = {
            "trend": snap["trend"],
            "support": {"price": sup["centre"], "touches": sup["touches"]} if sup else None,
            "resistance": {"price": res["centre"], "touches": res["touches"]} if res else None,
        }
    day_start = datetime.combine(now.astimezone(zone).date(), datetime.min.time(), zone)
    events = (
        await session.scalars(
            select(EconomicEvent)
            .where(
                EconomicEvent.time >= day_start.astimezone(UTC),
                EconomicEvent.time < (day_start + timedelta(days=1)).astimezone(UTC),
                EconomicEvent.impact == "high",
            )
            .order_by(EconomicEvent.time)
        )
    ).all()
    facts["events"] = [
        {
            "time": as_utc(e.time).astimezone(zone).strftime("%H:%M"),
            "country": e.country,
            "title": e.title,
            "forecast": e.forecast,
            "previous": e.previous,
        }
        for e in events
    ]
    facts["sentiment"] = await sentiment_summary(session, now)
    facts["macro"] = await macro_details(session, now)
    signals = (
        await session.scalars(select(Signal).where(Signal.created_at >= now - timedelta(hours=24)))
    ).all()
    facts["signals"] = {
        "total": len(signals),
        "approved": sum(s.status != "rejected" for s in signals),
        "rejected": sum(s.status == "rejected" for s in signals),
        "reject_reasons": sorted({s.reject_reason for s in signals if s.reject_reason}),
        "results_r": [
            {
                "strategy": s.strategy,
                "direction": s.direction,
                "result_r": s.result_r,
            }
            for s in signals
            if s.result_r is not None
        ],
    }
    return facts


def _level(v: dict[str, Any] | None) -> str:
    return f"{v['price']:,.2f} ({v['touches']} لمسات)" if v else "—"


def render_template(f: dict[str, Any]) -> str:
    """The same facts as plain Arabic text (no AI)."""
    lines = [
        f"تقرير الذهب الصباحي — السعر {f['price']:,.2f}"
        if f.get("price")
        else "تقرير الذهب الصباحي"
    ]
    for tf, fr in f["frames"].items():
        lines.append(
            f"{tf}: ترند {TREND_AR.get(fr['trend'], fr['trend'])} · دعم {_level(fr['support'])} · "
            f"مقاومة {_level(fr['resistance'])}"
        )
    if f["events"]:
        lines.append(
            "أحداث اليوم المهمة: "
            + "، ".join(f"{e['time']} {e['country']} {e['title']}" for e in f["events"])
        )
    else:
        lines.append("لا توجد أحداث اقتصادية عالية التأثير اليوم.")
    m = f.get("macro") or {}
    lines.append(
        f"الاقتصاد الكلي: {m.get('score', 0):+.2f} (الدولار {m.get('dollar') or 0:+.2f}، "
        f"العائد الحقيقي {m.get('real_yield') or 0:+.2f}) — موجب يعني داعماً للذهب."
    )
    s = f.get("sentiment")
    lines.append(
        f"مشاعر الأخبار (24 ساعة): {s['score']:+.2f} من {s['count']} خبراً."
        if s
        else "مشاعر الأخبار: غير متاحة."
    )
    sig = f["signals"]
    line = (
        f"إشارات آخر 24 ساعة: {sig['total']} (معتمدة {sig['approved']}، مرفوضة {sig['rejected']})"
    )
    if sig["reject_reasons"]:
        line += " · أسباب الرفض: " + "، ".join(REJECT.get(r, r) for r in sig["reject_reasons"])
    lines.append(line + ".")
    for r in sig["results_r"]:
        lines.append(
            f"• {STRATEGY.get(r['strategy'], r['strategy'])} "
            f"{'شراء' if r['direction'] == 'BUY' else 'بيع'}: {r['result_r']:+.2f}R"
        )
    lines.append("للمساعدة في القرار فقط — ليست نصيحة مالية.")
    return "\n".join(lines)


async def write_report(client: AIClient | None, facts: dict[str, Any]) -> tuple[str, str]:
    if client is not None:
        try:
            text = await client.text(
                feature="report",
                tier="smart",
                system=SYSTEM,
                prompt="البيانات (JSON):\n" + json.dumps(facts, ensure_ascii=False, default=str),
                max_tokens=1200,
            )
            return text + "\n\nللمساعدة في القرار فقط — ليست نصيحة مالية.", "ai"
        except AIUnavailableError as exc:
            log.info("report_fallback", reason=exc.reason)
    return render_template(facts), "template"


async def generate_daily_report(
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    client: AIClient | None,
    now: datetime,
    *,
    symbol: str = "XAUUSD",
    tz: str = "Asia/Kuwait",
    force: bool = False,
) -> DailyReport | None:
    """Create today's report (local day) unless it exists; announce it. Returns the new row."""
    day = local_day(now, tz)
    async with sessions() as s:
        existing = await s.get(DailyReport, day)
        if existing is not None and not force:
            return None
        facts = await build_facts(s, symbol, now, tz)
    text, source = await write_report(client, facts)
    async with sessions() as s:
        row = await s.get(DailyReport, day)
        if row is None:
            row = DailyReport(day=day, text=text, source=source, data=facts)
            s.add(row)
        else:
            row.text, row.source, row.data = text, source, facts
        await s.commit()
        await s.refresh(row)
    await publish(redis, "system", "report.daily", report_to_dict(row))
    log.info("daily_report", day=day.isoformat(), source=source)
    return row


def report_to_dict(r: DailyReport) -> dict[str, Any]:
    return {
        "day": r.day.isoformat(),
        "created_at": as_utc(r.created_at).isoformat() if r.created_at else None,
        "text": r.text,
        "source": r.source,
        "data": r.data,
    }


def due(now: datetime, tz: str, hour: int) -> bool:
    return now.astimezone(ZoneInfo(tz)).hour >= hour
