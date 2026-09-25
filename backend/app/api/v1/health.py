"""GET /api/v1/health — probes every dependency (P0-T05).

200 when all dependencies are up, 503 otherwise; the body always lists each check.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy import text

from app import __version__
from app.config import get_settings
from app.db import get_engine
from app.redis_client import get_redis

router = APIRouter(tags=["health"])

Probe = Callable[[], Awaitable[None]]


class CheckResult(BaseModel):
    status: Literal["up", "down"]
    latency_ms: float
    error: str | None = None


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    checks: dict[str, CheckResult]


async def _probe_database() -> None:
    async with get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _probe_redis() -> None:
    await get_redis().ping()


def get_probes() -> dict[str, Probe]:
    return {"database": _probe_database, "redis": _probe_redis}


async def _run(probe: Probe, limit_s: float) -> CheckResult:
    started = time.perf_counter()
    try:
        await asyncio.wait_for(probe(), limit_s)
    except Exception as exc:
        # Report the error type only; messages may contain connection strings.
        return CheckResult(
            status="down",
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
            error=type(exc).__name__,
        )
    return CheckResult(status="up", latency_ms=round((time.perf_counter() - started) * 1000, 1))


@router.get("/health", response_model=HealthResponse)
async def health(
    response: Response, probes: dict[str, Probe] = Depends(get_probes)
) -> HealthResponse:
    limit_s = get_settings().health_timeout_seconds
    names = list(probes)
    results = await asyncio.gather(*(_run(probes[n], limit_s) for n in names))
    checks = dict(zip(names, results, strict=True))
    healthy = all(c.status == "up" for c in checks.values())
    response.status_code = 200 if healthy else 503
    response.headers["Cache-Control"] = "no-store"
    return HealthResponse(
        status="ok" if healthy else "degraded", version=__version__, checks=checks
    )
