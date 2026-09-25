"""Shared API dependencies: DB session, Redis, and the authenticated user (P4-T23)."""

import uuid
from typing import Annotated

from fastapi import Depends, Request, WebSocket, WebSocketException, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.security import TokenError, decode_token
from app.db import get_session
from app.models.user import User
from app.redis_client import get_redis

ACCESS_COOKIE = "access_token"
REFRESH_COOKIE = "refresh_token"
CSRF_COOKIE = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"

Session = Annotated[AsyncSession, Depends(get_session)]


def redis_dep() -> Redis:
    return get_redis()


RedisDep = Annotated[Redis, Depends(redis_dep)]


async def _user_from_token(session: AsyncSession, token: str | None) -> User | None:
    if not token:
        return None
    try:
        claims = decode_token(token, "access")
        user_id = uuid.UUID(claims["sub"])
    except (TokenError, ValueError):
        return None
    user = await session.get(User, user_id)
    return user if user is not None and user.is_active else None


async def current_user(request: Request, session: Session) -> User:
    user = await _user_from_token(session, request.cookies.get(ACCESS_COOKIE))
    if user is None:
        raise AppError("UNAUTHORIZED", "Authentication required", 401)
    return user


CurrentUser = Annotated[User, Depends(current_user)]


async def require_admin(user: CurrentUser) -> User:
    if user.role != "admin":
        raise AppError("FORBIDDEN", "Administrator role required", 403)
    return user


AdminUser = Annotated[User, Depends(require_admin)]


async def ws_user(websocket: WebSocket, session: Session) -> User:
    """Same cookie as HTTP; SameSite=Strict stops other sites opening an authenticated socket."""
    user = await _user_from_token(session, websocket.cookies.get(ACCESS_COOKIE))
    if user is None:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="unauthorized")
    return user


def actor(user: User) -> str:
    """Audit actor for a user action."""
    return f"user:{user.email}"
