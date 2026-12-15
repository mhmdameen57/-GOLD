from fastapi import APIRouter, Depends

from app.api.deps import current_user
from app.api.v1 import (
    account,
    admin,
    agents,
    auth,
    backtests,
    broker,
    execution,
    health,
    market,
    reports,
    settings,
    signals,
    ws,
)

router = APIRouter(prefix="/api/v1")
# Public: health checks and the auth endpoints themselves (/me checks the session on its own).
router.include_router(health.router)
router.include_router(auth.router)
# Everything else needs a signed-in user; admin-only routes add require_admin on top.
protected = [Depends(current_user)]
router.include_router(market.router, dependencies=protected)
router.include_router(backtests.router, dependencies=protected)
router.include_router(signals.router, dependencies=protected)
router.include_router(account.router, dependencies=protected)
router.include_router(execution.router, dependencies=protected)
router.include_router(reports.router, dependencies=protected)
router.include_router(settings.router, dependencies=protected)
router.include_router(admin.router, dependencies=protected)
router.include_router(broker.router, dependencies=protected)
router.include_router(agents.router, dependencies=protected)
router.include_router(ws.router)  # authenticates the socket with the same cookie (deps.ws_user)
