from redis.asyncio import Redis

from app.config import get_settings

_redis: Redis | None = None


def get_redis() -> Redis:
    global _redis
    if _redis is None:
        # Fail fast when Redis is down (a refused connection takes seconds on Windows);
        # a healthy Redis on the same network connects in milliseconds.
        _redis = Redis.from_url(
            get_settings().redis_url, decode_responses=True, socket_connect_timeout=1.0
        )
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
    _redis = None
