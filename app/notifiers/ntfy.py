"""ntfy push — the zero-account default channel (amendments A5).

Enabled only when NTFY_TOPIC_URL is set. 10s timeout, one retry;
failures log and return False — never abort the poll.
"""
from __future__ import annotations

import logging

import httpx

from ..models import Alert
from .base import Notifier, format_alert_message

log = logging.getLogger(__name__)

_PRIORITY = {"THRESHOLD_BREACH": "5", "PROMO_DROP": "4"}


class NtfyNotifier(Notifier):
    name = "ntfy"

    def __init__(self, topic_url: str, dashboard_url: str = "http://localhost:8000",
                 client: httpx.AsyncClient | None = None):
        self.url = topic_url
        self.dashboard = dashboard_url
        self._client = client

    async def send(self, alert: Alert) -> bool:
        headers = {
            "Title": f"[FARE DROP] SIN -> {alert.route} {alert.reason}",
            "Priority": _PRIORITY.get(alert.reason, "3"),
            "Click": self.dashboard,
            "Tags": "airplane",
        }
        body = format_alert_message(alert)
        client = self._client or httpx.AsyncClient()
        owned = self._client is None
        try:
            for attempt in range(2):  # initial + one retry
                try:
                    r = await client.post(self.url, content=body,
                                         headers=headers, timeout=10)
                    if 200 <= r.status_code < 300:
                        return True
                    log.warning("ntfy: HTTP %s (attempt %s)",
                                r.status_code, attempt + 1)
                except httpx.HTTPError as exc:
                    log.warning("ntfy attempt %s failed: %s", attempt + 1, exc)
            return False
        finally:
            if owned:
                await client.aclose()
