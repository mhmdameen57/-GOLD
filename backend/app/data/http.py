"""HTTP GET with retries for flaky public data feeds (observed: Dukascopy drops connections)."""

import asyncio
import random

import httpx
import structlog

log = structlog.get_logger()

RETRY_STATUSES = {429, 500, 502, 503, 504}


class FetchError(Exception):
    pass


async def get_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str] | None = None,
    attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    allow_404: bool = False,
) -> httpx.Response | None:
    """GET `url`, retrying transport errors and 429/5xx with exponential backoff + jitter.

    Returns None for 404 when `allow_404` (e.g. a day with no data); raises FetchError otherwise.
    """
    last_error = ""
    for attempt in range(attempts):
        try:
            res = await client.get(url, params=params)
        except httpx.TransportError as exc:
            last_error = f"{type(exc).__name__}"
        else:
            if res.status_code == 404 and allow_404:
                return None
            if res.status_code not in RETRY_STATUSES:
                if res.is_error:
                    raise FetchError(f"GET {url} → HTTP {res.status_code}")
                return res
            last_error = f"HTTP {res.status_code}"
        if attempt < attempts - 1:
            backoff = min(max_delay, base_delay * 2**attempt)
            delay = backoff * (0.5 + random.random() / 2)  # noqa: S311 - jitter, not crypto
            log.warning("fetch_retry", url=url, attempt=attempt + 1, error=last_error, delay=delay)
            await asyncio.sleep(delay)
    raise FetchError(f"GET {url} failed after {attempts} attempts: {last_error}")


async def get(
    client: httpx.AsyncClient, url: str, *, params: dict[str, str] | None = None
) -> httpx.Response:
    """get_with_retries for endpoints where 404 is an error."""
    res = await get_with_retries(client, url, params=params)
    if res is None:  # pragma: no cover - only possible with allow_404=True
        raise FetchError(f"GET {url} → 404")
    return res
