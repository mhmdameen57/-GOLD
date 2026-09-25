from collections.abc import AsyncIterator

import fakeredis
import pytest
from httpx import ASGITransport, AsyncClient

from app.api.deps import redis_dep
from app.db import get_session


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.FakeAsyncRedis]:
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
async def api(app, sessions, redis) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
    """HTTPS client (session cookies are Secure) over the in-memory database and fake Redis."""

    async def session_override():  # type: ignore[no-untyped-def]
        async with sessions() as s:
            yield s

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[redis_dep] = lambda: redis
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c:
        yield c


def csrf(client: AsyncClient) -> dict[str, str]:
    """The double-submit header a browser page would send."""
    return {"X-CSRF-Token": client.cookies.get("csrf_token") or ""}
