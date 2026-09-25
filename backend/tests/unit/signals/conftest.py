import json
from collections.abc import AsyncIterator

import fakeredis
import pytest

from app.models.signals import StrategyConfig
from app.signals.config import ensure_defaults


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
async def events(redis):  # type: ignore[no-untyped-def]
    """Collect everything published on events:* — call `await events()` to drain."""
    pubsub = redis.pubsub()
    await pubsub.psubscribe("events:*")
    await pubsub.get_message(timeout=0.1)

    async def drain() -> list[dict]:  # type: ignore[type-arg]
        out = []
        while (
            m := await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)
        ) is not None:
            out.append(json.loads(m["data"]))
        return out

    yield drain
    await pubsub.aclose()


async def configure(sessions, **enabled: bool) -> None:  # type: ignore[no-untyped-def]
    """Enable exactly the given strategies (with default params unless already set)."""
    async with sessions() as s:
        await ensure_defaults(s)
        for name, on in enabled.items():
            cfg = await s.get(StrategyConfig, name)
            cfg.enabled = on  # type: ignore[union-attr]
        await s.commit()
