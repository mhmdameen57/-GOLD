from pydantic import BaseModel

from app.core.errors import AppError


class _Body(BaseModel):
    risk_percent: float


def _add_test_routes(app):  # type: ignore[no-untyped-def]
    @app.get("/_test/app-error")
    async def app_error() -> None:
        raise AppError("RISK_DAILY_LIMIT", "تم بلوغ حد الخسارة اليومي", 409, {"limit": 3})

    @app.post("/_test/validate")
    async def validate(body: _Body) -> _Body:
        return body

    @app.get("/_test/crash")
    async def crash() -> None:
        raise RuntimeError("boom")


async def test_not_found_uses_unified_format(client):
    res = await client.get("/api/v1/does-not-exist")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"


async def test_app_error(app, client):
    _add_test_routes(app)
    res = await client.get("/_test/app-error")
    assert res.status_code == 409
    assert res.json() == {
        "error": {
            "code": "RISK_DAILY_LIMIT",
            "message": "تم بلوغ حد الخسارة اليومي",
            "details": {"limit": 3},
        }
    }


async def test_validation_error(app, client):
    _add_test_routes(app)
    res = await client.post("/_test/validate", json={"risk_percent": "abc"})
    assert res.status_code == 422
    err = res.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert err["details"]["fields"][0]["loc"] == ["body", "risk_percent"]


async def test_unhandled_error_hides_internals(app):
    from httpx import ASGITransport, AsyncClient

    _add_test_routes(app)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        res = await c.get("/_test/crash")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "boom" not in res.text


async def test_request_id_is_echoed_or_generated(client):
    res = await client.get("/api/v1/nope", headers={"X-Request-ID": "abc123"})
    assert res.headers["x-request-id"] == "abc123"
    res = await client.get("/api/v1/nope")
    assert len(res.headers["x-request-id"]) == 32
