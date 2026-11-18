"""The in-memory broker and an execution service in semi_auto mode, shared by the execution
tests (test_execution.py keeps its own copies)."""

from collections.abc import AsyncIterator

import fakeredis
import pytest

from app.execution.fake import FakeBroker
from app.execution.service import ExecutionService
from app.signals.config import load_settings


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
def broker() -> FakeBroker:
    return FakeBroker(bid=2000.0, spread=0.3)


@pytest.fixture
async def service(sessions, redis, broker) -> ExecutionService:  # type: ignore[no-untyped-def]
    async with sessions() as s:
        (await load_settings(s)).execution_mode = "semi_auto"
        await s.commit()
    return ExecutionService(sessions, redis, broker)
