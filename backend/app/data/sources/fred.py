"""FRED macro series (P1-T07). Free API key: https://fred.stlouisfed.org/docs/api/api_key.html"""

from datetime import date

import httpx

from app.data.http import get

API_URL = "https://api.stlouisfed.org/fred/series/observations"

# Series that drive gold: the dollar and real yields (plus nominal for context).
SERIES: dict[str, str] = {
    "DTWEXBGS": "Nominal Broad U.S. Dollar Index",
    "DFII10": "10-Year TIPS yield (real yield)",
    "DGS10": "10-Year Treasury yield",
}


class FredClient:
    def __init__(self, api_key: str, client: httpx.AsyncClient | None = None) -> None:
        if not api_key:
            raise ValueError("FRED_API_KEY is not set")
        self._key = api_key
        self._client = client or httpx.AsyncClient(timeout=30)

    async def observations(self, series_id: str, start: date) -> list[tuple[date, float]]:
        res = await get(
            self._client,
            API_URL,
            params={
                "series_id": series_id,
                "api_key": self._key,
                "file_type": "json",
                "observation_start": start.isoformat(),
            },
        )
        out = []
        for obs in res.json().get("observations", []):
            if obs["value"] in (".", ""):  # FRED marks missing days with "."
                continue
            out.append((date.fromisoformat(obs["date"]), float(obs["value"])))
        return out
