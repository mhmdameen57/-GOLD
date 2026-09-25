"""Daily report API (P6-T04) and the P6 fields of the market card."""

from tests.unit.api.conftest import csrf


async def test_generate_and_list_daily_reports(api) -> None:  # type: ignore[no-untyped-def]
    assert (await api.get("/api/v1/reports/daily")).json() == {"items": []}
    r = await api.post("/api/v1/reports/daily", headers=csrf(api))
    assert r.status_code == 201
    report = r.json()
    assert report["source"] == "template"  # no ANTHROPIC_API_KEY in tests
    assert "تقرير الذهب الصباحي" in report["text"]
    assert set(report["data"]) >= {"frames", "events", "macro", "signals", "sentiment"}
    again = await api.post("/api/v1/reports/daily", headers=csrf(api))  # replaces today's
    assert again.json()["day"] == report["day"]
    items = (await api.get("/api/v1/reports/daily")).json()["items"]
    assert len(items) == 1


async def test_market_status_has_macro_parts_and_sentiment(api) -> None:  # type: ignore[no-untyped-def]
    status = (await api.get("/api/v1/market/status")).json()
    assert status["sentiment"] is None  # no scored headlines
    assert status["macro"]["applied"] is False  # the filter is off until proven (P6-T05)
    assert status["macro_score"] == status["macro"]["score"] == 0.0
