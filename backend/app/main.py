from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from app import __version__
from app.api.v1 import router as v1_router
from app.config import get_settings
from app.core.csrf import csrf_middleware
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging, request_id_middleware
from app.db import dispose_engine
from app.redis_client import close_redis


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    log = structlog.get_logger()
    log.info("startup", env=get_settings().app_env, version=__version__)
    yield
    await dispose_engine()
    await close_redis()
    log.info("shutdown")


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.app_env != "development")

    app = FastAPI(
        title="Gold Platform API",
        version=__version__,
        lifespan=lifespan,
        # API docs only outside production.
        docs_url=None if settings.is_production else "/api/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/api/openapi.json",
    )
    app.middleware("http")(csrf_middleware)
    app.middleware("http")(request_id_middleware)
    register_error_handlers(app)
    app.include_router(v1_router)
    return app


app = create_app()
