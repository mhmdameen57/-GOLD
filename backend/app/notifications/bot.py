"""Telegram bot service (P3-T11/T12).

    python -m app.notifications.bot

Two concurrent loops:
  • commands (long polling): /start <token> links a private chat to the admin who made the token;
    /status /signals /stop /resume /help work only there, for the Telegram account that linked it,
    while that platform account is active and an admin. /stop and /resume ask for confirmation
    with inline buttons, which obey the same rule.
  • dispatcher: forwards bus events — approved signals, outcomes, system alerts, execution
    results — to linked chats. In semi-auto mode a signal carries a signed "execute" button.
    Identical alerts are sent at most once per 10 minutes; loss-limit alerts once per trading day.
  • outbox: every message is stored before it is sent (telegram_outbox); what could not be sent
    is sent again at start and every minute, a signal no longer valid as "missed" (M1-T11).
"""

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.audit import audit
from app.core.events import EVENT_PREFIX, heartbeat_forever
from app.data.repository import dialect_insert
from app.data.types import as_utc
from app.execution.worker import COMMANDS_KEY
from app.models.signals import Signal, TelegramLink, TelegramOutbox
from app.models.user import User
from app.notifications import actions
from app.notifications import templates as tpl
from app.notifications.telegram import TelegramClient, TelegramError, inline_keyboard
from app.risk.kill_switch import get_state, set_state
from app.risk.limits import trading_day_start
from app.signals.account import paper_snapshot
from app.signals.config import load_configs, load_settings

log = structlog.get_logger()

ALERT_DEDUPE_SECONDS = 600
ALERT_TYPES = {
    "data.stale",
    "data.recovered",
    "killswitch.changed",
    "strategy.unhealthy",
    "strategy.recovered",
    "risk.limit_reached",
    "execution.orphan",
    "execution.worker_error",
    "ai.budget_exceeded",
}
EXECUTE_LABEL = "⚡ تنفيذ على الحساب التجريبي"
NOT_ALLOWED = "غير مسموح"
PRIVATE_ONLY = "الربط متاح في المحادثة الخاصة مع البوت فقط."
LINK_REFUSED = "رمز الربط غير صالح أو منتهي. أنشئ رمزاً جديداً من الإعدادات."

# The outbox (M1-T11): every message is stored, then sent; what was not sent is tried again.
OUTBOX_INTERVAL = 60.0  # s between resend passes
OUTBOX_RESEND_AFTER = timedelta(seconds=30)  # a message this young may still be being sent
OUTBOX_MAX_AGE = timedelta(hours=24)  # older: dropped, no longer news
OUTBOX_MAX_ATTEMPTS = 8
MISSED_PREFIX = (
    "⌛ <b>إشارة فاتت</b>: لم تصل في وقتها بسبب انقطاع، ولم تعد صالحة. للعلم فقط، لا للتنفيذ.\n\n"
)


def actor_of(user: User) -> str:
    """Audit actor for an action taken from Telegram: the platform account behind the chat."""
    return f"telegram:{user.email}"


class BotService:
    def __init__(
        self,
        client: TelegramClient,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        admin_chat_ids: list[int] | None = None,
        secret: str = "",
    ) -> None:
        self.client, self.sessions, self.redis = client, sessions, redis
        self.admin_chat_ids = set(admin_chat_ids or [])
        self.secret = secret  # signs the execute buttons (app.notifications.actions)

    # --- recipients -------------------------------------------------------------------------

    async def linked_chats(self) -> list[int]:
        """Chats that receive signals and account news: linked by an account that is still an
        active admin. A disabled or demoted admin's chat goes quiet at once."""
        async with self.sessions() as s:
            rows = await s.scalars(
                select(TelegramLink.chat_id)
                .join(User, User.id == TelegramLink.user_id)
                .where(
                    TelegramLink.active.is_(True),
                    User.is_active.is_(True),
                    User.role == "admin",
                )
            )
            return list(rows)

    async def account_for(self, chat_id: int | None, telegram_user_id: int | None) -> User | None:
        """The admin a chat acts for, checked again on every command and button (T0-1): the link
        is active, the Telegram account is the one that linked it, and the platform account is
        still active and an admin. None: refuse."""
        if not chat_id or not telegram_user_id:
            return None
        async with self.sessions() as s:
            link = await s.get(TelegramLink, chat_id)
            if link is None or not link.active or link.user_id is None:
                return None
            if link.telegram_user_id != telegram_user_id:
                return None
            user = await s.get(User, link.user_id)
            if user is None or not user.is_active or user.role != "admin":
                return None
            return user

    async def send(
        self,
        chat_id: int,
        text: str,
        markup: dict[str, Any] | None = None,
        *,
        signal_id: str | None = None,
    ) -> bool:
        """Store the message in the outbox, then send it (M1-T11). Not sent now (Telegram or the
        network down): it stays pending and resend_pending tries again. True: delivered."""
        async with self.sessions() as s:
            row = TelegramOutbox(
                chat_id=chat_id,
                text=text,
                markup=markup,
                signal_id=uuid.UUID(signal_id) if signal_id else None,
            )
            s.add(row)
            await s.commit()
            row_id = row.id
        return await self._deliver(row_id, chat_id, text, markup)

    async def _deliver(
        self, row_id: int, chat_id: int, text: str, markup: dict[str, Any] | None
    ) -> bool:
        error: str | None = None
        final = False  # will never succeed: do not try again
        try:
            await self.client.send_message(chat_id, text, markup)
        except TelegramError as exc:
            log.warning(
                "telegram_send_failed", chat_id=chat_id, code=exc.code, error=exc.description
            )
            error, final = f"{exc.code}: {exc.description}", exc.code in (400, 403)
            if exc.code == 403:  # the user blocked the bot: stop sending to that chat
                async with self.sessions() as s:
                    link = await s.get(TelegramLink, chat_id)
                    if link:
                        link.active = False
                        await s.commit()
        except Exception as exc:  # Telegram unreachable: the outbox sends it later
            log.warning("telegram_send_deferred", chat_id=chat_id, error=repr(exc))
            error = repr(exc)
        async with self.sessions() as s:
            row = await s.get(TelegramOutbox, row_id)
            if row is not None:
                row.attempts += 1
                if error is None:
                    row.status, row.sent_at = "sent", datetime.now(UTC)
                else:
                    row.last_error = error[:500]
                    if final or row.attempts >= OUTBOX_MAX_ATTEMPTS:
                        row.status = "dropped"
                await s.commit()
        return error is None

    async def resend_pending(self, now: datetime | None = None) -> int:
        """Send again what the outbox still holds: messages from when the bot, the network or
        Telegram was down. A signal no longer active and valid goes out as missed, without its
        execute button; a message older than OUTBOX_MAX_AGE, or for a chat no longer linked, is
        dropped. Returns how many were delivered."""
        now = now or datetime.now(UTC)
        async with self.sessions() as s:
            rows = (
                await s.scalars(
                    select(TelegramOutbox)
                    .where(TelegramOutbox.status == "pending")
                    .order_by(TelegramOutbox.id)
                    .limit(200)
                )
            ).all()
            allowed = set(await self.linked_chats()) | self.admin_chat_ids
            due: list[tuple[int, int, str, dict[str, Any] | None]] = []
            for row in rows:
                age = now - as_utc(row.created_at)
                if age < OUTBOX_RESEND_AFTER:
                    continue  # its first send may still be under way
                if age > OUTBOX_MAX_AGE or row.chat_id not in allowed:
                    row.status, row.last_error = "dropped", "too old or chat no longer linked"
                    continue
                text, markup = row.text, row.markup
                if row.signal_id is not None:
                    signal = await s.get(Signal, row.signal_id)
                    if (
                        signal is None
                        or signal.status != "active"
                        or as_utc(signal.valid_until) <= now
                    ):
                        text, markup = MISSED_PREFIX + text, None
                due.append((row.id, row.chat_id, text, markup))
            await s.commit()
        delivered = 0
        for row_id, chat_id, text, markup in due:
            delivered += await self._deliver(row_id, chat_id, text, markup)
        if due:
            log.info("telegram_outbox_resent", due=len(due), delivered=delivered)
        return delivered

    async def outbox_forever(self) -> None:
        while True:  # right away at start: what was missed while the bot was down
            try:
                await self.resend_pending()
            except Exception:
                log.exception("telegram_outbox_failed")
            await asyncio.sleep(OUTBOX_INTERVAL)

    async def broadcast(
        self,
        text: str,
        *,
        admins_too: bool = False,
        markup: dict[str, Any] | None = None,
        signal_id: str | None = None,
    ) -> None:
        targets = set(await self.linked_chats()) | (self.admin_chat_ids if admins_too else set())
        await asyncio.gather(
            *(self.send(c, text, markup, signal_id=signal_id) for c in sorted(targets))
        )

    # --- commands -----------------------------------------------------------------------------

    async def handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            await self._callback(update["callback_query"])
            return
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not chat_id or not text.startswith("/"):
            return
        command, _, arg = text.partition(" ")
        command = command.split("@")[0].lower()

        sender = message.get("from") or {}
        if command == "/start":
            await self._link(chat_id, chat.get("type"), arg.strip(), sender)
            return
        if await self.account_for(chat_id, sender.get("id")) is None:
            await self.send(
                chat_id,
                tpl.NOT_LINKED,
            )
            return
        if command == "/status":
            await self.send(chat_id, await self._status())
        elif command == "/signals":
            await self.send(chat_id, await self._signals())
        elif command == "/stop":
            await self.send(
                chat_id,
                "هل تريد إيقاف كل التداول الآلي الآن؟",
                inline_keyboard([("⛔ إيقاف الآن", "kill:on"), ("إلغاء", "kill:cancel")]),
            )
        elif command == "/resume":
            await self.send(
                chat_id,
                "هل تريد استئناف التداول؟",
                inline_keyboard([("▶️ استئناف", "kill:off"), ("إلغاء", "kill:cancel")]),
            )
        else:
            await self.send(chat_id, tpl.HELP)

    async def _link(
        self, chat_id: int, chat_type: str | None, token: str, sender: dict[str, Any]
    ) -> None:
        # A group would hand the trading buttons to every member: private chats only. Checked
        # before the token is used, so the admin can retry in the right chat.
        if chat_type != "private" or not sender.get("id"):
            await self.send(chat_id, PRIVATE_ONLY)
            return
        owner = await self.redis.getdel(f"telegram:link:{token}") if token else None
        try:
            user_id = uuid.UUID(str(owner)) if owner else None
        except ValueError:  # a token from before T0-1 held "user:<email>"
            user_id = None
        async with self.sessions() as s:
            user = await s.get(User, user_id) if user_id else None
            if user is None or not user.is_active or user.role != "admin":
                await self.send(chat_id, LINK_REFUSED)
                return
            values = {
                "user_id": user.id,
                "telegram_user_id": sender["id"],
                "username": sender.get("username"),
                "active": True,
            }
            stmt = dialect_insert(s, TelegramLink).values(chat_id=chat_id, **values)
            stmt = stmt.on_conflict_do_update(index_elements=["chat_id"], set_=values)
            await s.execute(stmt)
            await audit(
                s,
                actor=actor_of(user),
                action="telegram.linked",
                entity="telegram_link",
                entity_id=str(chat_id),
                payload={"telegram_user_id": sender["id"], "username": sender.get("username")},
            )
            await s.commit()
        await self.send(
            chat_id, "✅ تم ربط هذه المحادثة. ستصلك الإشارات والتنبيهات هنا.\n\n" + tpl.HELP
        )

    async def _callback(self, cq: dict[str, Any]) -> None:
        data = cq.get("data", "")
        message = cq.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        # Whoever pressed the button, not whoever the chat belongs to.
        user = await self.account_for(chat_id, (cq.get("from") or {}).get("id"))
        if data.startswith(f"{actions.PREFIX}:"):
            await self._execute_callback(cq["id"], user, data)
            return
        if user is None or not chat_id:
            await self.client.answer_callback(cq["id"], NOT_ALLOWED)
            return
        await self.client.answer_callback(cq["id"])
        if data in ("kill:on", "kill:off"):
            async with self.sessions() as s:
                await set_state(self.redis, s, active=data == "kill:on", actor=actor_of(user))
            text = "⛔ تم تفعيل إيقاف الطوارئ." if data == "kill:on" else "▶️ تم استئناف التداول."
        else:
            text = "تم الإلغاء."
        await self.client.edit_message(chat_id, message["message_id"], text)

    async def _execute_callback(self, callback_id: str, user: User | None, data: str) -> None:
        """Semi-auto (P5-T08): queue the same command as the web button. The worker re-checks the
        mode, the signal, the broker and every risk limit, and reports back in this chat."""
        signal_id = actions.parse_execute_callback(self.secret, data, datetime.now(UTC))
        if user is None:
            await self.client.answer_callback(callback_id, NOT_ALLOWED)
            return
        if signal_id is None:
            await self.client.answer_callback(callback_id, "انتهت صلاحية الزر أو أنه غير صالح")
            return
        async with self.sessions() as s:
            mode = (await load_settings(s)).execution_mode
            if mode == "signals_only":
                await self.client.answer_callback(callback_id, "التنفيذ متوقف (إشارات فقط)")
                return
            await audit(
                s,
                actor=actor_of(user),
                action="execution.queued",
                entity="signal",
                entity_id=signal_id,
            )
            await s.commit()
        await self.redis.rpush(  # type: ignore[misc]
            COMMANDS_KEY,
            json.dumps({"op": "execute", "signal_id": signal_id, "actor": actor_of(user)}),
        )
        await self.client.answer_callback(callback_id, "⏳ تم إرسال أمر التنفيذ")

    async def _execute_markup(self, data: dict[str, Any]) -> dict[str, Any] | None:
        if not self.secret or not data.get("valid_until"):
            return None
        async with self.sessions() as s:
            if (await load_settings(s)).execution_mode != "semi_auto":
                return None
        valid_until = datetime.fromisoformat(data["valid_until"])
        callback = actions.execute_callback(self.secret, data["id"], valid_until)
        return inline_keyboard([(EXECUTE_LABEL, callback)])

    async def _status(self) -> str:
        async with self.sessions() as s:
            settings = await load_settings(s)
            configs = await load_configs(s)
            now = datetime.now(UTC)
            snap = await paper_snapshot(s, settings, now)
            last = await s.scalar(
                select(Signal.created_at).order_by(Signal.created_at.desc()).limit(1)
            )
            kill = await get_state(self.redis, s)
        return tpl.status_message(
            kill_active=kill.active,
            strategies=[n for n, c in configs.items() if c.enabled],
            open_positions=snap.open_positions,
            today_pnl=float(snap.realized_today),
            balance=float(snap.balance),
            last_signal=last.isoformat() if last else None,
        )

    async def _signals(self) -> str:
        from app.signals.serialize import signal_to_dict

        async with self.sessions() as s:
            rows = await s.scalars(
                select(Signal)
                .where(Signal.status == "active")
                .order_by(Signal.created_at.desc())
                .limit(5)
            )
            items = [signal_to_dict(r) for r in rows]
        if not items:
            return "لا توجد إشارات نشطة الآن."
        return "\n\n———\n\n".join(tpl.signal_message(i) for i in items)

    async def poll_forever(self) -> None:
        offset: int | None = None
        while True:
            try:
                for update in await self.client.get_updates(offset):
                    offset = update["update_id"] + 1
                    try:
                        await self.handle_update(update)
                    except Exception:
                        log.exception("telegram_update_failed", update_id=update.get("update_id"))
            except Exception:
                log.exception("telegram_poll_failed")
                await asyncio.sleep(5)

    # --- dispatcher -------------------------------------------------------------------------------

    async def dispatch(self, event: dict[str, Any]) -> bool:
        """Send one bus event if it concerns the user. Returns True when something was sent."""
        etype, data = event.get("type", ""), event.get("data") or {}
        if etype == "signal.created":
            if data.get("status") == "active":  # rejected signals are visible in the UI only
                markup = await self._execute_markup(data)
                await self.broadcast(tpl.signal_message(data), markup=markup, signal_id=data["id"])
                return True
            return False
        if etype == "report.daily":
            await self.broadcast(tpl.daily_report_message(data))
            return True
        if etype == "report.learning":
            await self.broadcast(tpl.learning_report_message(data))
            return True
        if etype == "execution.result":
            await self.broadcast(tpl.execution_result_message(data))
            return True
        if etype == "execution.closed":
            await self.broadcast(tpl.execution_closed_message(data))
            return True
        if etype == "signal.updated" and data.get("outcome") not in (None, "pending", "none"):
            if await self.redis.set(f"alert:outcome:{data['id']}", "1", nx=True, ex=86400 * 30):
                await self.broadcast(tpl.outcome_message(data))
                return True
            return False
        if etype in ALERT_TYPES:
            text = tpl.alert_message(etype, data)
            if etype == "risk.limit_reached":  # once per trading day and limit
                day = trading_day_start(datetime.now(UTC)).date().isoformat()
                key = f"alert:limit:{data.get('reason')}:{day}"
            else:
                key = f"alert:dedupe:{etype}:{data.get('strategy') or data.get('active') or ''}"
            if text and await self.redis.set(key, "1", nx=True, ex=ALERT_DEDUPE_SECONDS):
                await self.broadcast(text, admins_too=True)
                return True
        return False

    async def dispatch_forever(self) -> None:
        pubsub = self.redis.pubsub()
        await pubsub.subscribe(
            f"{EVENT_PREFIX}signals", f"{EVENT_PREFIX}system", f"{EVENT_PREFIX}trades"
        )
        async for message in pubsub.listen():
            if message.get("type") != "message":
                continue
            try:
                await self.dispatch(json.loads(message["data"]))
            except Exception:
                log.exception("telegram_dispatch_failed")


async def _main() -> int:
    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.redis_client import get_redis

    settings = get_settings()
    if not settings.telegram_bot_token:
        log.warning("telegram_disabled", reason="TELEGRAM_BOT_TOKEN not set; idling")
        # Idle forever (no crash loop); the heartbeat tells the admin page why nothing is sent.
        await heartbeat_forever(get_redis(), "telegram", note="no_token")
    bot = BotService(
        TelegramClient(settings.telegram_bot_token),
        get_sessionmaker(),
        get_redis(),
        settings.telegram_admin_chat_ids,
        secret=settings.secret_key,
    )
    await asyncio.gather(
        bot.poll_forever(),
        bot.dispatch_forever(),
        bot.outbox_forever(),
        heartbeat_forever(get_redis(), "telegram"),
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
