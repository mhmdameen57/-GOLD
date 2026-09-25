"""Arabic explanation of a signal (P6-T03).

Runs *after* the signal is published (the engine never waits for it), then stores the text on
`signals.explanation` and publishes `signal.updated`. With AI: Claude Sonnet writes <= 5 lines
from the signal's own facts (reasons, levels, votes, macro). Without AI (no key, budget, error,
feature off): a template paragraph built from the same reasons — never an empty explanation.
"""

import uuid
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIClient, AIUnavailableError
from app.core.events import publish
from app.models.signals import Signal
from app.notifications.templates import STRATEGY, reason_text
from app.signals.serialize import signal_to_dict

log = structlog.get_logger()

SYSTEM = (
    "أنت محلل لسوق الذهب تكتب بالعربية الفصحى المبسطة لمتداول. اشرح إشارة التداول في فقرة "
    "واحدة من 5 أسطر على الأكثر: لماذا ظهرت (من الأسباب المعطاة فقط)، أين الدخول والوقف "
    "والهدف، وما الذي يُبطلها. لا تضف معلومات أو أخباراً غير موجودة في البيانات، ولا تَعِد "
    "بربح، ولا تستخدم تنسيق Markdown."
)


def _price(v: Any) -> str:
    return f"{float(v):,.2f}"


def fallback_explanation(s: dict[str, Any]) -> str:
    """Deterministic Arabic paragraph from the signal's reasons (no AI)."""
    buy = s["direction"] == "BUY"
    reasons = "، ".join(reason_text(r["code"], r.get("params")) for r in s.get("reasons") or [])
    name = STRATEGY.get(s.get("strategy", ""), s.get("strategy", ""))
    tps = s.get("take_profits") or []
    target = f" والهدف الأول {_price(tps[0])}" if tps else ""
    parts = [
        f"إشارة {'شراء' if buy else 'بيع'} من استراتيجية {name} على إطار {s['timeframe']}.",
        f"الأسباب: {reasons}." if reasons else "",
        f"الدخول قرب {_price(s['entry'])} مع وقف خسارة عند {_price(s['stop_loss'])}{target}.",
        f"تبطل الإشارة إذا {'هبط' if buy else 'صعد'} السعر إلى الوقف قبل الهدف.",
    ]
    return " ".join(p for p in parts if p)


def _facts(s: dict[str, Any]) -> str:
    reasons = "\n".join(
        f"- {reason_text(r['code'], r.get('params'))}" for r in s.get("reasons") or []
    )
    votes = ", ".join(
        f"{STRATEGY.get(v['name'], v['name'])} ({v.get('direction')})"
        for v in s.get("strategies") or []
    )
    return (
        f"الاتجاه: {'شراء' if s['direction'] == 'BUY' else 'بيع'}\n"
        f"الإطار: {s['timeframe']}\n"
        f"الاستراتيجية: {STRATEGY.get(s.get('strategy', ''), s.get('strategy', ''))}\n"
        f"الدخول: {_price(s['entry'])} · الوقف: {_price(s['stop_loss'])} · الأهداف: "
        f"{', '.join(_price(t) for t in s.get('take_profits') or [])}\n"
        f"العائد/المخاطرة: {s.get('risk_reward')} · الثقة: {round(float(s['confidence']) * 100)}%\n"
        f"مؤشر الاقتصاد الكلي (-1..1، موجب داعم للذهب): {s.get('macro_score')}\n"
        f"الاستراتيجيات المصوّتة: {votes or '—'}\n"
        f"الأسباب:\n{reasons or '—'}"
    )


async def write_explanation(client: AIClient | None, s: dict[str, Any]) -> tuple[str, str]:
    """(text, source) where source is "ai" or "template"."""
    review = next((r for r in s.get("reasons") or [] if r.get("code") == "ai_review"), None)
    if review and (review.get("params") or {}).get("summary"):
        return f"{review['params']['summary']}\n\n{fallback_explanation(s)}", "ai"
    if client is not None:
        try:
            text = await client.text(
                feature="explain",
                tier="smart",
                system=SYSTEM,
                prompt=f"بيانات الإشارة:\n{_facts(s)}\n\nاكتب الشرح.",
                max_tokens=400,
            )
            lines = [ln for ln in text.splitlines() if ln.strip()]
            return "\n".join(lines[:5]), "ai"
        except AIUnavailableError as exc:
            log.info("explain_fallback", reason=exc.reason, signal=s.get("id"))
    return fallback_explanation(s), "template"


async def explain_signal(
    sessions: async_sessionmaker[AsyncSession],
    redis: Redis,
    client: AIClient | None,
    signal: dict[str, Any],
) -> str | None:
    """Write, store and announce the explanation of an approved signal. Never raises."""
    try:
        text, source = await write_explanation(client, signal)
        async with sessions() as s:
            row = await s.get(Signal, uuid.UUID(signal["id"]))
            if row is None:
                return None
            row.explanation = text
            await s.commit()
            await s.refresh(row)
            data = signal_to_dict(row)
        await publish(redis, "signals", "signal.updated", data)
        log.info("signal_explained", signal=signal["id"], source=source)
        return text
    except Exception:  # an explanation must never take the engine down
        log.exception("explain_failed", signal=signal.get("id"))
        return None
