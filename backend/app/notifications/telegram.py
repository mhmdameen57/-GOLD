"""Minimal Telegram Bot API client over httpx (sendMessage, callbacks, long polling)."""

import asyncio
from typing import Any

import httpx
import structlog

log = structlog.get_logger()
API = "https://api.telegram.org"


class TelegramError(Exception):
    def __init__(self, code: int, description: str) -> None:
        super().__init__(f"Telegram {code}: {description}")
        self.code, self.description = code, description


class TelegramClient:
    def __init__(self, token: str, client: httpx.AsyncClient | None = None) -> None:
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is not set")
        self._base = f"{API}/bot{token}"
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(35.0, connect=10.0))

    async def aclose(self) -> None:
        await self._client.aclose()

    async def call(self, method: str, **params: Any) -> Any:
        """POST a Bot API method; honours one 429 `retry_after` before giving up."""
        payload = {k: v for k, v in params.items() if v is not None}
        for attempt in range(2):
            res = await self._client.post(f"{self._base}/{method}", json=payload)
            body = res.json()
            if body.get("ok"):
                return body.get("result")
            retry_after = (body.get("parameters") or {}).get("retry_after")
            if res.status_code == 429 and retry_after and attempt == 0:
                await asyncio.sleep(min(float(retry_after), 30.0))
                continue
            raise TelegramError(
                body.get("error_code", res.status_code), body.get("description", "")
            )
        raise TelegramError(429, "rate limited")  # pragma: no cover

    async def send_message(
        self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None
    ) -> Any:
        return await self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=reply_markup,
        )

    async def edit_message(self, chat_id: int, message_id: int, text: str) -> Any:
        return await self.call(
            "editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML"
        )

    async def answer_callback(self, callback_id: str, text: str | None = None) -> Any:
        return await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    async def get_updates(self, offset: int | None, poll_seconds: int = 25) -> list[dict[str, Any]]:
        result = await self.call(
            "getUpdates",
            offset=offset,
            timeout=poll_seconds,
            allowed_updates=["message", "callback_query"],
        )
        return list(result or [])


def inline_keyboard(*rows: list[tuple[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}
