"""Account recovery from the server (no e-mail flow exists): run on the machine with the database.

    uv run --extra mt5 python -m app.users list
    uv run --extra mt5 python -m app.users reset-password owner@example.com [--disable-2fa]

The new password is typed twice at a hidden prompt (never on the command line or in logs), must
pass the same rules as registration, and every session of that user is signed out.
"""

import argparse
import asyncio
import getpass
import sys
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.audit import audit
from app.core.security import hash_password, password_problems
from app.models.user import RefreshToken, User


async def list_users(sessions: async_sessionmaker[AsyncSession]) -> list[User]:
    async with sessions() as s:
        return list((await s.scalars(select(User).order_by(User.created_at))).all())


async def reset_password(
    sessions: async_sessionmaker[AsyncSession],
    email: str,
    password: str,
    *,
    disable_2fa: bool = False,
) -> list[str]:
    """Set a new password and sign the user out everywhere. Returns rule violations (if any)."""
    email = email.strip().lower()
    problems = password_problems(password, email)
    if problems:
        return problems
    async with sessions() as s:
        user = await s.scalar(select(User).where(User.email == email))
        if user is None:
            raise LookupError(email)
        user.password_hash = hash_password(password)
        if disable_2fa:
            user.two_factor_enabled = False
            user.totp_secret_enc = None
            user.backup_codes = None
        await s.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )
        await audit(
            s,
            actor="system:cli",
            action="user.password_reset",
            entity="user",
            entity_id=str(user.id),
            payload={"disable_2fa": disable_2fa},
        )
        await s.commit()
    return []


async def _main(argv: list[str]) -> int:
    from app.db import dispose_engine, get_sessionmaker

    parser = argparse.ArgumentParser(prog="python -m app.users")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show accounts (e-mail, role, 2FA)")
    reset = sub.add_parser("reset-password", help="set a new password for an account")
    reset.add_argument("email")
    reset.add_argument("--disable-2fa", action="store_true", help="also turn off 2FA")
    args = parser.parse_args(argv)
    sessions = get_sessionmaker()
    try:
        if args.command == "list":
            for u in await list_users(sessions):
                twofa = "2FA on" if u.two_factor_enabled else "2FA off"
                state = "active" if u.is_active else "disabled"
                print(f"{u.email:32} {u.role:6} {twofa:8} {state}")
            return 0
        first = getpass.getpass("New password: ")
        if first != getpass.getpass("Repeat it: "):
            print("The two entries differ; nothing changed.")
            return 1
        try:
            problems = await reset_password(
                sessions, args.email, first, disable_2fa=args.disable_2fa
            )
        except LookupError:
            print(f"No account {args.email!r}. Run: python -m app.users list")
            return 1
        if problems:
            print("Password refused: " + ", ".join(problems))
            print("Rules: at least 10 characters, a letter and a digit, not the e-mail name.")
            return 1
        print(f"Password changed for {args.email}. All its sessions were signed out.")
        return 0
    finally:
        await dispose_engine()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
