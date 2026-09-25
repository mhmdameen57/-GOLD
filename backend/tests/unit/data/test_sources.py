import json
from datetime import date

import httpx
import pytest

from app.data.http import FetchError, get_with_retries
from app.data.sources.calendar import fetch_week, normalize
from app.data.sources.csv_file import parse_csv
from app.data.sources.dukascopy import POINT, DukascopySource, day_url, month_url
from app.data.sources.fred import FredClient
from app.data.sources.news import parse_feed
from tests.unit.data.helpers import FIXTURES, utc


def _transport(handler):  # type: ignore[no-untyped-def]
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- HTTP retries ---------------------------------------------------------------


async def test_retries_transport_errors_then_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ConnectError("reset", request=request)
        return httpx.Response(200, text="ok")

    async with _transport(handler) as client:
        res = await get_with_retries(client, "https://x.test/a", base_delay=0)
    assert res is not None and res.text == "ok"
    assert calls == 3


async def test_gives_up_and_handles_404() -> None:
    async with _transport(lambda r: httpx.Response(503)) as client:
        with pytest.raises(FetchError, match="after 2 attempts"):
            await get_with_retries(client, "https://x.test/a", attempts=2, base_delay=0)
    async with _transport(lambda r: httpx.Response(404)) as client:
        assert await get_with_retries(client, "https://x.test/a", allow_404=True) is None
        with pytest.raises(FetchError, match="404"):
            await get_with_retries(client, "https://x.test/a")


# --- Dukascopy ------------------------------------------------------------------


async def test_dukascopy_fetch_history_skips_saturday_and_filters_range() -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        for d in ("2024-00-05", "2024-00-07"):
            if d.replace("-", "/") in str(request.url):
                return httpx.Response(
                    200, content=(FIXTURES / "dukascopy" / f"XAUUSD-{d}.bi5").read_bytes()
                )
        return httpx.Response(404)

    async with _transport(handler) as client:
        source = DukascopySource(client, retry_base_delay=0)
        candles = await source.fetch_history(
            "XAUUSD", "M1", utc(2024, 1, 5, 21), utc(2024, 1, 7, 23, 30)
        )

    assert day_url("XAUUSD", date(2024, 1, 6)) not in requested  # Saturday never fetched
    assert len(requested) == 2
    assert candles[0].time == utc(2024, 1, 5, 21, 0)
    assert candles[59].time == utc(2024, 1, 5, 21, 59)  # Friday close
    assert candles[60].time == utc(2024, 1, 7, 23, 0)  # Sunday open
    assert candles[-1].time == utc(2024, 1, 7, 23, 29)  # end is exclusive
    assert [c.time for c in candles] == sorted(c.time for c in candles)


async def test_dukascopy_rejects_unknown_symbol_and_timeframe() -> None:
    source = DukascopySource(_transport(lambda r: httpx.Response(404)))
    with pytest.raises(ValueError, match="M1 and H1 only"):
        await source.fetch_history("XAUUSD", "H4", utc(2024, 1, 3), utc(2024, 1, 4))
    with pytest.raises(ValueError, match="Unsupported symbol"):
        await source.fetch_day("BTCUSD", date(2024, 1, 3))


async def test_dukascopy_h1_reads_monthly_files_and_skips_closed_hours() -> None:
    import lzma
    import struct

    record = struct.Struct(">IIIIIf")

    def month_file(price: int) -> bytes:
        rows = [
            (
                h * 3600,
                price + h,
                price + h + 5,
                price + h - 3,
                price + h + 9,
                0.0 if h in (1, 2) else 0.4,
            )
            for h in range(48)
        ]
        return lzma.compress(b"".join(record.pack(*r) for r in rows))

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        price = 1_220_000 if "/2010/05/" in request.url.path else 1_240_000
        return httpx.Response(200, content=month_file(price))

    source = DukascopySource(_transport(handler))
    candles = await source.fetch_history("XAUUSD", "H1", utc(2010, 6, 1), utc(2010, 7, 1, 12))
    assert sorted(seen) == [
        "/datafeed/XAUUSD/2010/05/BID_candles_hour_1.bi5",  # June: the month is 0-based
        "/datafeed/XAUUSD/2010/06/BID_candles_hour_1.bi5",  # July
    ]
    june = [c for c in candles if c.time.month == 6]
    assert len(june) == 46 and june[0].time == utc(2010, 6, 1)  # hours 1-2 had no volume
    assert june[0].open == 1_220_000 / POINT["XAUUSD"] and june[0].high == 1_220.009
    assert max(c.time for c in candles) < utc(2010, 7, 1, 12)  # range end respected
    assert month_url("XAUUSD", 2010, 12).endswith("/2010/11/BID_candles_hour_1.bi5")


def test_day_url_month_is_zero_based() -> None:
    assert day_url("XAUUSD", date(2024, 1, 3)).endswith("/XAUUSD/2024/00/03/BID_candles_min_1.bi5")
    assert "/2024/11/31/" in day_url("XAUUSD", date(2024, 12, 31))


# --- CSV ------------------------------------------------------------------------

MT5_CSV = (
    "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"
    "2024.01.03\t12:00:00\t2050.10\t2051.00\t2049.50\t2050.80\t350\t0\t25\n"
    "2024.07.03\t12:00:00\t2330.10\t2331.00\t2329.50\t2330.80\t410\t0\t20\n"
)


def test_mt5_csv_server_time_is_dst_aware() -> None:
    a, b = parse_csv(MT5_CSV, tz="server")
    assert a.time == utc(2024, 1, 3, 10)  # UTC+2 in winter
    assert b.time == utc(2024, 7, 3, 9)  # UTC+3 in summer
    assert (a.open, a.high, a.low, a.close, a.volume) == (2050.10, 2051.00, 2049.50, 2050.80, 350)


def test_mt5_csv_fixed_offset_and_utc() -> None:
    assert parse_csv(MT5_CSV, tz="+3")[0].time == utc(2024, 1, 3, 9)
    assert parse_csv(MT5_CSV, tz="UTC")[0].time == utc(2024, 1, 3, 12)


def test_generic_csv_iso_and_unix() -> None:
    text = "time,open,high,low,close,volume\n2024-01-03T12:00:00Z,1,2,0.5,1.5,10\n1704286800,1,2,0.5,1.5,\n"
    a, b = parse_csv(text)  # sorted by time
    assert a.time == utc(2024, 1, 3, 12) and a.volume == 10
    assert b.time == utc(2024, 1, 3, 13) and b.volume == 0


# --- FRED -----------------------------------------------------------------------


async def test_fred_skips_missing_values_and_sends_params() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "observations": [
                    {"date": "2024-01-02", "value": "1.73"},
                    {"date": "2024-01-03", "value": "."},
                    {"date": "2024-01-04", "value": "1.80"},
                ]
            },
        )

    async with _transport(handler) as client:
        obs = await FredClient("KEY", client).observations("DFII10", date(2024, 1, 1))
    assert obs == [(date(2024, 1, 2), 1.73), (date(2024, 1, 4), 1.80)]
    assert seen == {
        "series_id": "DFII10",
        "api_key": "KEY",
        "file_type": "json",
        "observation_start": "2024-01-01",
    }


def test_fred_requires_key() -> None:
    with pytest.raises(ValueError, match="FRED_API_KEY"):
        FredClient("")


# --- Calendar -------------------------------------------------------------------


async def test_calendar_real_feed_sample() -> None:
    payload = json.loads((FIXTURES / "ff_calendar.json").read_text())
    async with _transport(lambda r: httpx.Response(200, json=payload)) as client:
        events = await fetch_week(client)
    assert len(events) == len(payload)
    assert {e.impact for e in events} <= {"low", "medium", "high", "holiday"}
    assert all(e.time.tzinfo is not None for e in events)
    assert len({e.external_id for e in events}) == len(events)


def test_calendar_normalize() -> None:
    e = normalize(
        {
            "title": " CPI m/m ",
            "country": "usd",
            "date": "2024-01-11T08:30:00-05:00",
            "impact": "High",
            "forecast": "0.2%",
            "previous": "",
        }
    )
    assert e.time == utc(2024, 1, 11, 13, 30)
    assert (e.country, e.title, e.impact, e.forecast, e.previous) == (
        "USD",
        "CPI m/m",
        "high",
        "0.2%",
        None,
    )
    # Same event, same id — even written with another UTC offset or a changed impact.
    same = normalize(
        {"title": "CPI m/m", "country": "USD", "date": "2024-01-11T13:30:00+00:00", "impact": "Low"}
    )
    assert same.external_id == e.external_id


# --- News -----------------------------------------------------------------------


def test_news_real_feed_sample_is_parsed_filtered_and_deduped() -> None:
    items = parse_feed((FIXTURES / "news_rss.xml").read_bytes())
    assert items, "fixture should contain gold headlines"
    assert all(
        any(k in i.title.lower() for k in ("gold", "xau", "bullion", "precious metal"))
        for i in items
    )
    assert all(i.published_at.tzinfo is not None and i.url.startswith("http") for i in items)


def test_news_dedupes_same_story_from_two_publishers() -> None:
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
    <item><title>Gold hits record high - Reuters</title><link>https://a</link><pubDate>Wed, 23 Sep 2026 17:21:48 GMT</pubDate></item>
    <item><title>Gold hits record high - Kitco</title><link>https://b</link><pubDate>Wed, 23 Sep 2026 17:25:00 GMT</pubDate></item>
    <item><title>Oil falls on supply</title><link>https://c</link><pubDate>Wed, 23 Sep 2026 17:25:00 GMT</pubDate></item>
    </channel></rss>"""
    items = parse_feed(rss)
    assert len(items) == 2  # oil filtered out
    assert items[0].hash == items[1].hash
