"""Telegram mínimo: solo enviar mensajes (y leer getUpdates para encontrar el chat_id).

No usa el transporte de scraping (no es un sitio que se scrapea). El token va en la URL de la API,
así que **ningún error deja ver la URL**: los logs de un repo público son públicos.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

API = "https://api.telegram.org"
MAX_LEN = 4000  # el límite de Telegram es 4096


class TelegramError(Exception):
    pass


@dataclass(frozen=True)
class Chat:
    id: int
    name: str


class TelegramClient:
    def __init__(
        self, token: str, chat_id: str | None, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._token = token
        self.chat_id = chat_id
        self._http = httpx.Client(timeout=20, transport=transport)

    def _call(self, method: str, payload: dict[str, object]) -> object:
        try:
            r = self._http.post(f"{API}/bot{self._token}/{method}", json=payload)
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise TelegramError(f"{method}: {type(e).__name__}") from None  # sin URL ni token
        if not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description") if isinstance(data, dict) else None
            raise TelegramError(f"{method}: HTTP {r.status_code} {desc or ''}".strip())
        return data.get("result")

    def send(self, text: str) -> None:
        if not self.chat_id:
            raise TelegramError("falta TELEGRAM_CHAT_ID")
        if len(text) > MAX_LEN:
            text = text[: MAX_LEN - 1] + "…"
        self._call(
            "sendMessage",
            {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
        )

    def chats(self) -> list[Chat]:
        """Chats que le escribieron al bot (para obtener el chat_id la primera vez)."""
        result = self._call("getUpdates", {"timeout": 0})
        found: dict[int, Chat] = {}
        for upd in result if isinstance(result, list) else []:
            msg = upd.get("message") or upd.get("channel_post") or {}
            chat = msg.get("chat") or {}
            if "id" in chat:
                name = chat.get("title") or " ".join(
                    x for x in (chat.get("first_name"), chat.get("last_name")) if x
                )
                found[int(chat["id"])] = Chat(int(chat["id"]), name or chat.get("type", "?"))
        return list(found.values())

    def close(self) -> None:
        self._http.close()


def from_env(*, require_chat: bool = True) -> TelegramClient | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or (require_chat and not chat):
        return None
    return TelegramClient(token, chat)
