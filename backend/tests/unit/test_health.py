import asyncio

from app.api.v1.health import get_probes


async def _ok() -> None:
    return None


async def _fail() -> None:
    raise ConnectionRefusedError("postgres://user:secret@host")  # message must not leak


async def _hang() -> None:
    await asyncio.sleep(10)


async def test_all_up_returns_200(app, client):
    app.dependency_overrides[get_probes] = lambda: {"database": _ok, "redis": _ok}
    res = await client.get("/api/v1/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["checks"]["database"]["status"] == "up"
    assert body["checks"]["redis"]["status"] == "up"
    # Live state is never cached by a proxy in front of the platform.
    assert res.headers["cache-control"] == "no-store"
    assert res.headers["cache-control"] == "no-store"


async def test_dependency_down_returns_503_without_leaking_details(app, client):
    app.dependency_overrides[get_probes] = lambda: {"database": _fail, "redis": _ok}
    res = await client.get("/api/v1/health")
    assert res.status_code == 503
    body = res.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"] == {
        "status": "down",
        "latency_ms": body["checks"]["database"]["latency_ms"],
        "error": "ConnectionRefusedError",
    }
    assert "secret" not in res.text


async def test_hanging_dependency_times_out(app, client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "health_timeout_seconds", 0.05)
    app.dependency_overrides[get_probes] = lambda: {"database": _ok, "redis": _hang}
    res = await client.get("/api/v1/health")
    assert res.status_code == 503
    assert res.json()["checks"]["redis"]["error"] == "TimeoutError"
