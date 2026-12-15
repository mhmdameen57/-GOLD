"""Password hashing, tokens and 2FA primitives (P4-T23). No I/O here — see app.api.deps / auth.

- Passwords: Argon2id (argon2-cffi defaults, rehashed when the parameters change).
- Access tokens: short-lived HS256 JWTs carried in an httpOnly cookie.
- Refresh tokens: random opaque strings; only their SHA-256 is stored.
- TOTP secrets: encrypted at rest with a key derived from SECRET_KEY.
"""

import base64
import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings

ALGORITHM = "HS256"
ISSUER = "gold-platform"
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 128
BACKUP_CODE_COUNT = 10

_hasher = PasswordHasher()
# Verified against when the e-mail is unknown, so both paths cost one Argon2 verification.
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing")


class TokenError(Exception):
    """Invalid, expired or wrong-kind token."""


# --- Passwords --------------------------------------------------------------------------------


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> tuple[bool, bool]:
    """(matches, needs_rehash). A missing hash still costs one verification (no timing oracle)."""
    try:
        _hasher.verify(password_hash or _DUMMY_HASH, password)
    except (VerificationError, InvalidHashError):
        return False, False
    if password_hash is None:
        return False, False
    return True, _hasher.check_needs_rehash(password_hash)


def password_problems(password: str, email: str = "") -> list[str]:
    """Codes for every rule the password breaks (empty = acceptable)."""
    problems = []
    if len(password) < MIN_PASSWORD_LENGTH:
        problems.append("too_short")
    if len(password) > MAX_PASSWORD_LENGTH:
        problems.append("too_long")
    if not re.search(r"[^\W\d_]", password):
        problems.append("needs_letter")
    if not re.search(r"\d", password):
        problems.append("needs_digit")
    local = email.split("@", 1)[0].lower()
    if len(local) >= 4 and local in password.lower():
        problems.append("contains_email")
    return problems


# --- JWT --------------------------------------------------------------------------------------


def create_token(
    subject: str, kind: str, lifetime: timedelta, extra: dict[str, Any] | None = None
) -> str:
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "sub": subject,
        "kind": kind,
        "iss": ISSUER,
        "iat": now,
        "exp": now + lifetime,
        "jti": secrets.token_hex(8),
        **(extra or {}),
    }
    return jwt.encode(claims, get_settings().secret_key, algorithm=ALGORITHM)


def decode_token(token: str, kind: str) -> dict[str, Any]:
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            get_settings().secret_key,
            algorithms=[ALGORITHM],
            issuer=ISSUER,
            options={"require": ["sub", "exp", "kind"]},
        )
    except jwt.PyJWTError as exc:
        raise TokenError(str(exc)) from exc
    if claims.get("kind") != kind:
        raise TokenError("wrong token kind")
    return claims


# --- Opaque tokens ----------------------------------------------------------------------------


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_opaque_token() -> tuple[str, str]:
    """(raw value for the cookie, SHA-256 to store)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def tokens_match(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(str(a), str(b))


# --- TOTP -------------------------------------------------------------------------------------


def _fernet(purpose: str = "totp") -> Fernet:
    """One key per purpose, all derived from SECRET_KEY: a value encrypted for one use cannot be
    decrypted as another."""
    key = hashlib.sha256(f"{purpose}:{get_settings().secret_key}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_secret(secret: str) -> bytes:
    return _fernet().encrypt(secret.encode())


def decrypt_secret(blob: bytes) -> str:
    try:
        return _fernet().decrypt(blob).decode()
    except InvalidToken as exc:
        raise TokenError("cannot decrypt TOTP secret (SECRET_KEY changed?)") from exc


def encrypt_text(value: str, purpose: str) -> bytes:
    """A secret stored at rest for `purpose` (e.g. "broker": the trading account passwords)."""
    return _fernet(purpose).encrypt(value.encode())


def decrypt_text(blob: bytes, purpose: str) -> str:
    try:
        return _fernet(purpose).decrypt(blob).decode()
    except InvalidToken as exc:
        raise TokenError(f"cannot decrypt the {purpose} secret (SECRET_KEY changed?)") from exc


def new_totp_secret() -> str:
    return pyotp.random_base32()


def totp_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="Gold Platform")


def verify_totp(secret: str, code: str) -> bool:
    code = code.strip().replace(" ", "")
    # ±1 step (30 s) tolerates small clock drift on the phone.
    return code.isdigit() and len(code) == 6 and pyotp.TOTP(secret).verify(code, valid_window=1)


def new_backup_codes(count: int = BACKUP_CODE_COUNT) -> tuple[list[str], list[str]]:
    """(codes shown once to the user as xxxx-xxxx, their hashes to store)."""
    codes = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(count)]
    return codes, [hash_backup_code(c) for c in codes]


def hash_backup_code(code: str) -> str:
    return hash_token(code.strip().lower().replace(" ", ""))
