import os
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

os.environ.setdefault("APP_ENV", "test")
# Tests never call a real AI provider, whatever backend/.env configures.
os.environ["AI_PROVIDER"] = "none"

import uuid

from app.api.deps import current_user, ws_user
from app.main import create_app
from app.models import Base, User

TEST_ADMIN = User(
    id=uuid.UUID("00000000-0000-4000-8000-000000000001"),
    email="admin@test.local",
    password_hash="x",
    role="admin",
    is_active=True,
    two_factor_enabled=False,
    disclaimer_accepted=True,
)


@pytest.fixture(autouse=True)
def _isolated_redis(monkeypatch):  # type: ignore[no-untyped-def]
    """Code that calls get_redis() gets an in-memory Redis, never one running on the machine."""
    import fakeredis

    import app.redis_client as redis_client

    monkeypatch.setattr(redis_client, "_redis", fakeredis.FakeAsyncRedis(decode_responses=True))


@pytest.fixture
def app(request):  # type: ignore[no-untyped-def]
    """The API with a signed-in admin, unless the test is marked `real_auth`."""
    application = create_app()
    if "real_auth" not in request.keywords:
        application.dependency_overrides[current_user] = lambda: TEST_ADMIN
        application.dependency_overrides[ws_user] = lambda: TEST_ADMIN
    return application


@pytest.fixture
async def client(app) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Session factory over one shared in-memory SQLite database (StaticPool = one connection)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def session(sessions) -> AsyncIterator[AsyncSession]:  # type: ignore[no-untyped-def]
    """In-memory SQLite session for unit tests that need persistence."""
    async with sessions() as s:
        yield s
