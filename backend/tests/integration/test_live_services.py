"""Runs against real PostgreSQL + Redis (CI services or `make up`). Enable with INTEGRATION=1."""

import os
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.audit import audit
from app.db import dispose_engine, get_sessionmaker
from app.redis_client import close_redis

pytestmark = pytest.mark.skipif(os.getenv("INTEGRATION") != "1", reason="INTEGRATION=1 not set")


@pytest.fixture(autouse=True)
async def _cleanup():  # type: ignore[no-untyped-def]
    yield
    await dispose_engine()
    await close_redis()


async def test_health_is_ok_with_real_services(client):
    res = await client.get("/api/v1/health")
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ok"


async def test_timescaledb_extension_installed():
    async with get_sessionmaker()() as s:
        ext = await s.scalar(text("SELECT extname FROM pg_extension WHERE extname = 'timescaledb'"))
    assert ext == "timescaledb"


async def test_audit_roundtrip_on_postgres():
    async with get_sessionmaker()() as s:
        entry = await audit(s, actor="system:test", action="test.ping", payload={"x": 1})
        await s.commit()
        row = await s.execute(
            text("SELECT action, payload FROM audit_log WHERE id = :id"), {"id": entry.id}
        )
        action, payload = row.one()
    assert action == "test.ping"
    assert payload == {"x": 1}


async def test_risk_cap_enforced_by_postgres():
    async with get_sessionmaker()() as s:
        user_id = await s.scalar(
            text("INSERT INTO users (email, password_hash) VALUES (:e, 'x') RETURNING id"),
            {"e": f"cap-{os.getpid()}@example.com"},
        )
        with pytest.raises(IntegrityError):
            await s.execute(
                text("INSERT INTO user_settings (user_id, risk_percent) VALUES (:u, :r)"),
                {"u": user_id, "r": Decimal("2.5")},
            )
        await s.rollback()
