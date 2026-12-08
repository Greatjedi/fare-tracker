"""Telegram Bot API channel — enabled only when both env vars are set.

MarkdownV2 with correct escaping. 10s timeout, one retry; failures log
and return False — never abort the poll. The token is never logged.
"""
from __future__ import annotations

import logging
import re

import httpx

from ..models import Alert
from .base import Notifier, format_alert_message

log = logging.getLogger(__name__)

_MD2_SPECIAL = re.compile(r"([_\[\]()#+|=>{}.!`*\\-])")


def escape_md2(text: str) -> str:
    return _MD2_SPECIAL.sub(r"\\\1", text)


def to_markdown_v2(alert: Alert) -> str:
    lines = format_alert_message(alert).splitlines()
    out: list[str] = []
    for line in lines:
        if line.startswith("[FARE DROP]"):
            out.append(f"*{escape_md2(line)}*")
        else:
            out.append(escape_md2(line))
    return "\n".join(out)


class TelegramNotifier(Notifier):
    name = "telegram"

    def __init__(self, bot_token: str, chat_id: str,
                 client: httpx.AsyncClient | None = None):
        self._token = bot_token
        self.chat_id = chat_id
        self._client = client

    @property
    def _url(self) -> str:
        return f"https://api.telegram.org/bot{self._token}/sendMessage"

    async def send(self, alert: Alert) -> bool:
        payload = {
            "chat_id": self.chat_id,
            "text": to_markdown_v2(alert),
            "parse_mode": "MarkdownV2",
            "disable_web_page_preview": True,
        }
        client = self._client or httpx.AsyncClient()
        owned = self._client is None
        try:
            for attempt in range(2):
                try:
                    r = await client.post(self._url, json=payload, timeout=10)
                    if 200 <= r.status_code < 300 \
                            and r.json().get("ok", False):
                        return True
                    log.warning("telegram: HTTP %s (attempt %s)",
                                r.status_code, attempt + 1)
                except httpx.HTTPError as exc:
                    log.warning("telegram attempt %s failed: %s",
                                attempt + 1, exc)
            return False
        finally:
            if owned:
                await client.aclose()
