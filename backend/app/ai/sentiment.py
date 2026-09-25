"""News sentiment for gold (P6-T02): Claude Haiku scores headlines in batches of 20.

For each headline: sentiment in [-1, 1] — the likely effect on the gold price (positive =
bullish for gold, e.g. a weaker dollar or falling real yields), relevance in [0, 1] to gold,
impact low/medium/high. Stored on `news`. Unscored headlines older than MAX_AGE are left alone
(no value in scoring stale news). The 24 h summary feeds the market card and the macro score.
"""

from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIClient, AIUnavailableError
from app.data.types import as_utc
from app.models.market import NewsItem

log = structlog.get_logger()

BATCH = 20
MAX_AGE = timedelta(days=3)
IMPACTS = ("low", "medium", "high")

SYSTEM = (
    "You are a gold (XAU/USD) market analyst. For each news headline, judge its likely effect "
    "on the gold price in the next day. sentiment: -1 (clearly bearish for gold) to 1 (clearly "
    "bullish), 0 if neutral or unclear. Typical drivers: US dollar strength (bearish), rising "
    "real yields (bearish), Fed hawkishness (bearish), safe-haven demand, geopolitical risk and "
    "central-bank buying (bullish). relevance: 0 (unrelated to gold, e.g. a mining company's "
    "local news) to 1 (directly about the gold price or its main drivers). impact: how much it "
    "could move gold. Judge only from the headline; do not invent facts."
)
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "sentiment": {"type": "number", "minimum": -1, "maximum": 1},
                    "relevance": {"type": "number", "minimum": 0, "maximum": 1},
                    "impact": {"type": "string", "enum": list(IMPACTS)},
                },
                "required": ["id", "sentiment", "relevance", "impact"],
            },
        }
    },
    "required": ["items"],
}


def _clip(v: Any, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


async def score_batch(client: AIClient, items: list[NewsItem]) -> dict[int, dict[str, Any]]:
    lines = "\n".join(f"{n.id}: {n.title}" for n in items)
    result = await client.structured(
        feature="sentiment",
        tier="fast",
        system=SYSTEM,
        prompt=f"Score every headline (answer once per id):\n{lines}",
        schema=SCHEMA,
        max_tokens=150 * len(items) + 200,
    )
    wanted = {n.id for n in items}
    out: dict[int, dict[str, Any]] = {}
    for row in result.get("items", []):
        try:
            nid = int(row["id"])
            if nid not in wanted:
                continue
            out[nid] = {
                "sentiment": round(_clip(row["sentiment"], -1, 1), 3),
                "relevance": round(_clip(row["relevance"], 0, 1), 3),
                "impact": row["impact"] if row["impact"] in IMPACTS else "low",
            }
        except (KeyError, TypeError, ValueError):
            continue
    return out


async def score_pending(
    sessions: async_sessionmaker[AsyncSession],
    client: AIClient,
    now: datetime,
    limit: int = 200,
) -> int:
    """Score unscored recent headlines. Returns how many were scored (0 when AI is unavailable)."""
    async with sessions() as s:
        pending = (
            await s.scalars(
                select(NewsItem)
                .where(NewsItem.sentiment.is_(None), NewsItem.published_at >= now - MAX_AGE)
                .order_by(NewsItem.published_at.desc())
                .limit(limit)
            )
        ).all()
        scored = 0
        for i in range(0, len(pending), BATCH):
            batch = list(pending[i : i + BATCH])
            try:
                scores = await score_batch(client, batch)
            except AIUnavailableError as exc:
                log.info("sentiment_skipped", reason=exc.reason)
                break
            for n in batch:
                if n.id in scores:
                    n.sentiment = scores[n.id]["sentiment"]
                    n.relevance = scores[n.id]["relevance"]
                    n.impact = scores[n.id]["impact"]
                    scored += 1
            await s.commit()
    return scored


async def sentiment_summary(
    session: AsyncSession, now: datetime, hours: int = 24
) -> dict[str, Any] | None:
    """Relevance-weighted mean sentiment of the last `hours` (None when nothing is scored)."""
    rows = (
        await session.scalars(
            select(NewsItem)
            .where(
                NewsItem.sentiment.is_not(None),
                NewsItem.published_at >= now - timedelta(hours=hours),
                NewsItem.published_at <= now,
            )
            .order_by(NewsItem.published_at.desc())
        )
    ).all()
    weights = [(n.relevance or 0.0) for n in rows]
    if not rows or sum(weights) <= 0:
        return None
    score = sum((n.sentiment or 0.0) * w for n, w in zip(rows, weights, strict=True)) / sum(weights)
    top = sorted(rows, key=lambda n: -(n.relevance or 0) * abs(n.sentiment or 0))[:3]
    return {
        "score": round(score, 3),
        "count": len(rows),
        "label": "bullish" if score > 0.15 else "bearish" if score < -0.15 else "neutral",
        "headlines": [
            {
                "title": n.title,
                "source": n.source,
                "sentiment": n.sentiment,
                "published_at": as_utc(n.published_at).isoformat(),
            }
            for n in top
        ],
    }
