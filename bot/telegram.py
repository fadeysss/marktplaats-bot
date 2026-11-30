"""Minimal Telegram Bot API client (plain HTTP, no framework)."""
from __future__ import annotations

import html
import json
import logging

import httpx

log = logging.getLogger(__name__)


def esc(s) -> str:
    return html.escape(str(s), quote=False)


class Telegram:
    def __init__(self, cfg: dict):
        self.token = cfg.get("telegram_token", "")
        self.chat_id = str(cfg.get("telegram_chat_id", ""))
        self.dry_run = cfg.get("dry_run", False) or not self.token
        self.base = f"https://api.telegram.org/bot{self.token}"
        self.http = httpx.Client(timeout=40)

    def _call(self, method: str, **params):
        if self.dry_run:
            return None
        try:
            r = self.http.post(f"{self.base}/{method}", json=params)
            data = r.json()
            if not data.get("ok"):
                log.warning("Telegram %s failed: %s", method, data.get("description"))
                return None
            return data.get("result")
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram %s error: %s", method, e)
            return None

    def send(self, text: str, buttons: list[tuple[str, str]] | None = None, chat_id: str | None = None,
             silent: bool = False):
        if self.dry_run:
            print("\n----- TELEGRAM (dry run) -----\n" + text + "\n------------------------------")
            return None
        params = {
            "chat_id": chat_id or self.chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": silent,
        }
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}
        return self._call("sendMessage", **params)

    def pin(self, message: dict | None):
        if message and message.get("message_id"):
            self._call("pinChatMessage", chat_id=self.chat_id, message_id=message["message_id"],
                       disable_notification=True)

    def send_photos(self, urls: list[str], limit: int = 4, silent: bool = False):
        urls = [u for u in urls if u][:limit]
        if self.dry_run or not urls:
            return
        if len(urls) == 1:
            self._call("sendPhoto", chat_id=self.chat_id, photo=urls[0], disable_notification=silent)
            return
        media = [{"type": "photo", "media": u} for u in urls]
        if self._call("sendMediaGroup", chat_id=self.chat_id, media=media,
                      disable_notification=silent) is None:
            self._call("sendPhoto", chat_id=self.chat_id, photo=urls[0], disable_notification=silent)

    def updates(self, offset: int | None, timeout: int = 20) -> list[dict]:
        if self.dry_run:
            return []
        params = {"timeout": timeout, "allowed_updates": json.dumps(["message"])}
        if offset is not None:
            params["offset"] = offset
        try:
            r = self.http.get(f"{self.base}/getUpdates", params=params, timeout=timeout + 10)
            data = r.json()
            return data.get("result", []) if data.get("ok") else []
        except Exception as e:  # noqa: BLE001
            log.info("getUpdates error: %s", e)
            return []
