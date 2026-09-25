"""Double-submit CSRF check (P4-T23).

A state-changing request that carries session cookies must echo the `csrf_token` cookie in the
X-CSRF-Token header. Another site can make the browser send the cookies, but cannot read the
token to put it in a header. Login and registration are exempt: they have no session yet.
"""

from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from app.core.errors import error_body
from app.core.security import tokens_match

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
EXEMPT_PATHS = frozenset({"/api/v1/auth/login", "/api/v1/auth/login/2fa", "/api/v1/auth/register"})
SESSION_COOKIES = ("access_token", "refresh_token")


async def csrf_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if (
        request.method not in SAFE_METHODS
        and request.url.path.startswith("/api/")
        and request.url.path not in EXEMPT_PATHS
        and any(c in request.cookies for c in SESSION_COOKIES)
        and not tokens_match(request.cookies.get("csrf_token"), request.headers.get("x-csrf-token"))
    ):
        return JSONResponse(error_body("CSRF_FAILED", "Missing or invalid CSRF token"), 403)
    return await call_next(request)
