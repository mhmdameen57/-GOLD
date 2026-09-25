"""Sentiment accuracy gate (P6-T02): >= 80 % on 100 hand-labelled headlines.

1. Export recent headlines to label (label = 1 bullish for gold, -1 bearish, 0 neutral):
       uv run --extra mt5 python -m app.ai.sentiment_eval export labels.csv
2. Fill the `label` column by hand (a person, not the model).
3. Score them with the model and compare (needs ANTHROPIC_API_KEY; costs a few cents):
       uv run --extra mt5 python -m app.ai.sentiment_eval score labels.csv

A model score counts as bullish above +0.15, bearish below -0.15, neutral otherwise (the same
thresholds as the market card). Accuracy = share of headlines where that matches the label.
"""

import argparse
import asyncio
import csv
import sys
from pathlib import Path
from typing import Any

from sqlalchemy import select

THRESHOLD = 0.15


def to_class(score: float) -> int:
    return 1 if score > THRESHOLD else -1 if score < -THRESHOLD else 0


def accuracy(labels: list[int], scores: list[float]) -> dict[str, Any]:
    predicted = [to_class(s) for s in scores]
    hits = sum(p == y for p, y in zip(predicted, labels, strict=True))
    confusion: dict[str, int] = {}
    for p, y in zip(predicted, labels, strict=True):
        key = f"{y:+d}->{p:+d}"
        confusion[key] = confusion.get(key, 0) + 1
    return {
        "n": len(labels),
        "accuracy": round(hits / len(labels), 3) if labels else None,
        "passes": bool(labels) and hits / len(labels) >= 0.80,
        "confusion": dict(sorted(confusion.items())),
    }


async def _export(path: Path, n: int) -> int:
    from app.db import dispose_engine, get_sessionmaker
    from app.models.market import NewsItem

    async with get_sessionmaker()() as s:
        rows = (
            await s.scalars(select(NewsItem).order_by(NewsItem.published_at.desc()).limit(n))
        ).all()
    await dispose_engine()
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "published_at", "source", "title", "label"])
        for r in rows:
            w.writerow([r.id, r.published_at.isoformat(), r.source, r.title, ""])
    print(f"{len(rows)} headlines → {path}. Fill 'label' with 1 / 0 / -1, then run `score`.")
    return 0


async def _score(path: Path) -> int:
    from app.ai.client import ClaudeClient
    from app.ai.sentiment import BATCH, score_batch
    from app.db import dispose_engine, get_sessionmaker
    from app.models.market import NewsItem
    from app.redis_client import get_redis

    with path.open(encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r["label"].strip() in ("1", "0", "-1")]
    if not rows:
        print("No labelled rows (label must be 1, 0 or -1).")
        return 1
    client = ClaudeClient.from_settings(get_sessionmaker(), get_redis())
    if not client.available:
        print("ANTHROPIC_API_KEY is not set.")
        return 1
    items = [NewsItem(id=int(r["id"]), title=r["title"]) for r in rows]
    scores: dict[int, float] = {}
    for i in range(0, len(items), BATCH):
        batch = await score_batch(client, items[i : i + BATCH])
        scores |= {k: v["sentiment"] for k, v in batch.items()}
    await dispose_engine()
    labelled = [(int(r["label"]), scores[int(r["id"])]) for r in rows if int(r["id"]) in scores]
    result = accuracy([y for y, _ in labelled], [s for _, s in labelled])
    print(result)
    return 0 if result["passes"] else 2


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.ai.sentiment_eval")
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export")
    exp.add_argument("path", type=Path)
    exp.add_argument("--n", type=int, default=100)
    sc = sub.add_parser("score")
    sc.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "export":
        return asyncio.run(_export(args.path, args.n))
    return asyncio.run(_score(args.path))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
