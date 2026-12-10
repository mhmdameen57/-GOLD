"""Registration, login (+2FA), refresh rotation, logout and 2FA management (P4-T23).

Sessions live in cookies: `access_token` (JWT, 15 min, httpOnly), `refresh_token` (opaque,
7 days, httpOnly, sent only to /api/v1/auth) and `csrf_token` (readable by JS, echoed in the
X-CSRF-Token header — double-submit, checked by app.core.csrf).
"""

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select, update

from app.api.deps import (
    ACCESS_COOKIE,
    CSRF_COOKIE,
    REFRESH_COOKIE,
    CurrentUser,
    RedisDep,
    Session,
    actor,
)
from app.config import get_settings
from app.core.audit import audit
from app.core.errors import AppError
from app.core.security import (
    TokenError,
    create_token,
    decode_token,
    decrypt_secret,
    encrypt_secret,
    hash_backup_code,
    hash_password,
    hash_token,
    new_backup_codes,
    new_csrf_token,
    new_opaque_token,
    new_totp_secret,
    password_problems,
    totp_uri,
    verify_password,
    verify_totp,
)
from app.data.types import as_utc
from app.models.user import RefreshToken, User, UserSettings

router = APIRouter(tags=["auth"])
log = structlog.get_logger()

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
REFRESH_PATH = "/api/v1/auth"
CHALLENGE_LIFETIME = timedelta(minutes=5)


class Credentials(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not EMAIL_RE.match(v):
            raise ValueError("invalid e-mail address")
        return v


class RegisterIn(Credentials):
    disclaimer_accepted: bool


class TwoFactorIn(BaseModel):
    challenge: str
    code: str = Field(min_length=6, max_length=16)


class CodeIn(BaseModel):
    code: str = Field(min_length=6, max_length=16)


class DisableIn(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    code: str = Field(min_length=6, max_length=16)


def user_to_dict(user: User) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "email": user.email,
        "role": user.role,
        "two_factor_enabled": user.two_factor_enabled,
        "disclaimer_accepted": user.disclaimer_accepted,
    }


# --- Rate limiting ----------------------------------------------------------------------------


class LoginLimiter:
    """Failed attempts per IP and per e-mail in a fixed window (FR: 5 per 15 min)."""

    def __init__(self, redis: Redis, ip: str, email: str) -> None:
        s = get_settings()
        self.redis = redis
        self.keys = [f"rl:login:ip:{ip}", f"rl:login:email:{email}"]
        self.max = s.login_max_attempts
        self.window = s.login_window_minutes * 60

    async def _guard(self, op: Any) -> Any:
        try:
            return await op
        except RedisError as exc:
            # Without Redis there is no limiter: refuse in production, allow (loudly) elsewhere.
            if get_settings().is_production:
                raise AppError("UNAVAILABLE", "Login temporarily unavailable", 503) from exc
            log.warning("login_limiter_unavailable", error=str(exc))
            return None

    async def check(self) -> None:
        counts = await self._guard(self.redis.mget(self.keys))
        if counts and any(int(c or 0) >= self.max for c in counts):
            ttl = await self._guard(self.redis.ttl(self.keys[1])) or self.window
            raise AppError(
                "RATE_LIMITED",
                "Too many attempts, try again later",
                429,
                {"retry_after": max(int(ttl), 1)},
            )

    async def fail(self) -> None:
        for key in self.keys:
            if await self._guard(self.redis.incr(key)) == 1:
                await self._guard(self.redis.expire(key, self.window))

    async def succeed(self) -> None:
        await self._guard(self.redis.delete(self.keys[1]))


def _ip(request: Request) -> str:
    # Nginx sets X-Real-IP; direct connections (dev) use the socket address.
    return request.headers.get("x-real-ip") or (
        request.client.host if request.client else "unknown"
    )


# --- Sessions ---------------------------------------------------------------------------------


def _cookie(response: Response, name: str, value: str, max_age: int, **kw: Any) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        secure=get_settings().cookie_secure,
        samesite="strict",
        **kw,
    )


async def _issue_session(
    session: Session,
    response: Response,
    user: User,
    request: Request,
    family: uuid.UUID | None = None,
) -> None:
    s = get_settings()
    access = create_token(
        str(user.id), "access", timedelta(minutes=s.access_token_minutes), {"role": user.role}
    )
    raw, digest = new_opaque_token()
    refresh_life = timedelta(days=s.refresh_token_days)
    session.add(
        RefreshToken(
            user_id=user.id,
            family_id=family or uuid.uuid4(),
            token_hash=digest,
            expires_at=datetime.now(UTC) + refresh_life,
            user_agent=(request.headers.get("user-agent") or "")[:200],
        )
    )
    life = int(refresh_life.total_seconds())
    _cookie(response, ACCESS_COOKIE, access, s.access_token_minutes * 60, httponly=True, path="/")
    _cookie(response, REFRESH_COOKIE, raw, life, httponly=True, path=REFRESH_PATH)
    _cookie(response, CSRF_COOKIE, new_csrf_token(), life, httponly=False, path="/")


def _clear_session(response: Response) -> None:
    response.delete_cookie(ACCESS_COOKIE, path="/")
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_PATH)
    response.delete_cookie(CSRF_COOKIE, path="/")


async def _complete_login(
    session: Session, response: Response, request: Request, user: User, method: str
) -> dict[str, Any]:
    user.last_login_at = datetime.now(UTC)
    await _issue_session(session, response, user, request)
    await audit(
        session,
        actor=actor(user),
        action="auth.login",
        entity="user",
        entity_id=str(user.id),
        payload={"ip": _ip(request), "method": method},
    )
    await session.commit()
    return {"user": user_to_dict(user)}


# --- Endpoints --------------------------------------------------------------------------------


@router.post("/auth/register", status_code=201)
async def register(
    body: RegisterIn, request: Request, response: Response, session: Session
) -> dict[str, Any]:
    # Closed by default: an open form let anyone on the internet make an account, and the very
    # first one became the admin of a trading machine. Admins come from the CLI
    # (python -m app.users create-admin) and promote others on the admin page.
    if not get_settings().registration_enabled:
        raise AppError("REGISTRATION_CLOSED", "Registration is closed", 403)
    if not body.disclaimer_accepted:
        raise AppError("DISCLAIMER_REQUIRED", "The risk disclaimer must be accepted", 422)
    problems = password_problems(body.password, body.email)
    if problems:
        raise AppError("WEAK_PASSWORD", "Password is too weak", 422, {"problems": problems})
    if await session.scalar(select(User.id).where(User.email == body.email)):
        raise AppError("EMAIL_TAKEN", "An account with this e-mail already exists", 409)

    user = User(
        email=body.email,
        password_hash=hash_password(body.password),
        role="user",  # never admin from a public form
        disclaimer_accepted=True,
    )
    session.add(user)
    await session.flush()
    session.add(UserSettings(user_id=user.id))
    await audit(
        session,
        actor=actor(user),
        action="auth.registered",
        entity="user",
        entity_id=str(user.id),
        payload={"role": user.role, "ip": _ip(request)},
    )
    return await _complete_login(session, response, request, user, "register")


@router.post("/auth/login")
async def login(
    body: Credentials, request: Request, response: Response, session: Session, redis: RedisDep
) -> dict[str, Any]:
    limiter = LoginLimiter(redis, _ip(request), body.email)
    await limiter.check()
    user = await session.scalar(select(User).where(User.email == body.email))
    ok, rehash = verify_password(user.password_hash if user else None, body.password)
    if not ok or user is None:
        await limiter.fail()
        await audit(
            session,
            actor="anonymous",
            action="auth.login_failed",
            entity="user",
            entity_id=str(user.id) if user else None,
            payload={"email": body.email, "ip": _ip(request)},
        )
        await session.commit()
        raise AppError("INVALID_CREDENTIALS", "Wrong e-mail or password", 401)
    if not user.is_active:
        raise AppError("ACCOUNT_DISABLED", "This account is disabled", 403)
    if rehash:
        user.password_hash = hash_password(body.password)

    if user.two_factor_enabled:
        await session.commit()
        challenge = create_token(str(user.id), "2fa", CHALLENGE_LIFETIME)
        return {"two_factor_required": True, "challenge": challenge}
    await limiter.succeed()
    return await _complete_login(session, response, request, user, "password")


@router.post("/auth/login/2fa")
async def login_two_factor(
    body: TwoFactorIn, request: Request, response: Response, session: Session, redis: RedisDep
) -> dict[str, Any]:
    try:
        user_id = uuid.UUID(decode_token(body.challenge, "2fa")["sub"])
    except (TokenError, ValueError) as exc:
        raise AppError("CHALLENGE_EXPIRED", "Sign in again", 401) from exc
    user = await session.get(User, user_id)
    if user is None or not user.is_active or not user.two_factor_enabled:
        raise AppError("CHALLENGE_EXPIRED", "Sign in again", 401)

    limiter = LoginLimiter(redis, _ip(request), user.email)
    await limiter.check()
    method = _check_second_factor(user, body.code)
    if method is None:
        await limiter.fail()
        await audit(
            session,
            actor=actor(user),
            action="auth.2fa_failed",
            entity="user",
            entity_id=str(user.id),
            payload={"ip": _ip(request)},
        )
        await session.commit()
        raise AppError("INVALID_CODE", "Wrong verification code", 401)
    await limiter.succeed()
    return await _complete_login(session, response, request, user, method)


def _check_second_factor(user: User, code: str) -> str | None:
    """'totp' or 'backup_code' when valid (a backup code is consumed), else None."""
    if user.totp_secret_enc and verify_totp(decrypt_secret(user.totp_secret_enc), code):
        return "totp"
    hashes = list((user.backup_codes or {}).get("hashes", []))
    digest = hash_backup_code(code)
    if digest in hashes:
        hashes.remove(digest)
        user.backup_codes = {"hashes": hashes}
        return "backup_code"
    return None


@router.post("/auth/refresh")
async def refresh(request: Request, response: Response, session: Session) -> dict[str, Any]:
    raw = request.cookies.get(REFRESH_COOKIE)
    token = (
        await session.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
        if raw
        else None
    )
    now = datetime.now(UTC)
    if token is None or as_utc(token.expires_at) <= now:
        _clear_session(response)
        raise AppError("SESSION_EXPIRED", "Sign in again", 401)
    if token.revoked_at is not None:
        # A rotated token came back: someone else has a copy. End the whole family.
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == token.family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await audit(
            session,
            actor="system:auth",
            action="auth.refresh_reuse",
            entity="user",
            entity_id=str(token.user_id),
            reason="REFRESH_TOKEN_REUSE",
        )
        await session.commit()
        _clear_session(response)
        raise AppError("SESSION_EXPIRED", "Sign in again", 401)

    user = await session.get(User, token.user_id)
    if user is None or not user.is_active:
        _clear_session(response)
        raise AppError("SESSION_EXPIRED", "Sign in again", 401)
    token.revoked_at = now
    await _issue_session(session, response, user, request, family=token.family_id)
    await session.commit()
    return {"user": user_to_dict(user)}


@router.post("/auth/logout", status_code=204)
async def logout(request: Request, session: Session) -> Response:
    raw = request.cookies.get(REFRESH_COOKIE)
    if raw:
        token = await session.scalar(
            select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw))
        )
        if token is not None:
            await session.execute(
                update(RefreshToken)
                .where(RefreshToken.family_id == token.family_id, RefreshToken.revoked_at.is_(None))
                .values(revoked_at=datetime.now(UTC))
            )
            await audit(
                session,
                actor="system:auth",
                action="auth.logout",
                entity="user",
                entity_id=str(token.user_id),
            )
            await session.commit()
    response = Response(status_code=204)
    _clear_session(response)
    return response


@router.get("/me")
async def me(user: CurrentUser, session: Session) -> dict[str, Any]:
    # The display time zone: every page shows times in it (frontend core/format.js).
    prefs = await session.get(UserSettings, user.id)
    return user_to_dict(user) | {"timezone": prefs.timezone if prefs is not None else "UTC"}


# --- 2FA management ---------------------------------------------------------------------------


@router.post("/auth/2fa/setup")
async def two_factor_setup(user: CurrentUser, session: Session) -> dict[str, Any]:
    if user.two_factor_enabled:
        raise AppError("TWO_FACTOR_ENABLED", "Two-factor authentication is already on", 409)
    secret = new_totp_secret()
    user.totp_secret_enc = encrypt_secret(secret)
    await session.commit()
    return {"secret": secret, "otpauth_url": totp_uri(secret, user.email)}


@router.post("/auth/2fa/enable")
async def two_factor_enable(body: CodeIn, user: CurrentUser, session: Session) -> dict[str, Any]:
    if user.two_factor_enabled:
        raise AppError("TWO_FACTOR_ENABLED", "Two-factor authentication is already on", 409)
    if not user.totp_secret_enc:
        raise AppError("TWO_FACTOR_NOT_SET_UP", "Start the setup first", 409)
    if not verify_totp(decrypt_secret(user.totp_secret_enc), body.code):
        raise AppError("INVALID_CODE", "Wrong verification code", 422)
    codes, hashes = new_backup_codes()
    user.two_factor_enabled = True
    user.backup_codes = {"hashes": hashes}
    await audit(
        session, actor=actor(user), action="auth.2fa_enabled", entity="user", entity_id=str(user.id)
    )
    await session.commit()
    return {"backup_codes": codes}


@router.post("/auth/2fa/disable")
async def two_factor_disable(
    body: DisableIn, user: CurrentUser, session: Session
) -> dict[str, Any]:
    if not user.two_factor_enabled:
        raise AppError("TWO_FACTOR_DISABLED", "Two-factor authentication is off", 409)
    ok, _ = verify_password(user.password_hash, body.password)
    if not ok or _check_second_factor(user, body.code) is None:
        raise AppError("INVALID_CODE", "Wrong password or code", 422)
    user.two_factor_enabled = False
    user.totp_secret_enc = None
    user.backup_codes = None
    await audit(
        session,
        actor=actor(user),
        action="auth.2fa_disabled",
        entity="user",
        entity_id=str(user.id),
    )
    await session.commit()
    return user_to_dict(user)
