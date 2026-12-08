"""Notifiers: delivery, retries, failures, MarkdownV2 escaping."""
import json
from datetime import date

import httpx
import pytest

from app.models import Alert
from app.notifiers.base import format_alert_message
from app.notifiers.ntfy import NtfyNotifier
from app.notifiers.telegram import TelegramNotifier, escape_md2

ALERT = Alert(
    triggered_at="2027-01-10T12:00:00Z", route="HKG", cabin="ECONOMY",
    carrier_code="CX", carrier_name="Cathay Pacific",
    departure_date=date(2027, 1, 13), return_date=date(2027, 1, 25),
    prev_price_sgd=475, new_price_sgd=456, delta_sgd=-19,
    reason="PROMO_DROP", basis="EFFECTIVE",
    competitor_summary="SQ nonstop S$667 (-S$211 saved)",
    dedupe_key="HKG:ECONOMY:CX:2027-01-13:2027-01-25")


def test_message_template_and_bag_line():
    msg = format_alert_message(ALERT)
    assert "SIN -> HKG" in msg
    assert "down S$19 from S$475" in msg
    assert "Jan 13 - Jan 25, 2027 (12 days)" in msg
    assert "vs. Rivals: SQ nonstop S$667 (-S$211 saved)" in msg
    assert "Bag: 20kg included" in msg
    assert "http://localhost:8000" in msg

    lcc = ALERT.model_copy(update={"carrier_code": "TR",
                                   "carrier_name": "Scoot",
                                   "bag_addon_sgd": 80})
    assert "Bag: +S$80 for 20kg (2 legs)" in format_alert_message(lcc)


def test_escape_md2():
    assert escape_md2("a_b *c* [d]") == r"a\_b \*c\* \[d\]"


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                             base_url="https://example")


def _run(coro):
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_ntfy_success_headers():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        seen["body"] = request.content.decode()
        return httpx.Response(200)

    n = NtfyNotifier("https://ntfy.sh/topic", client=_client(handler))
    assert _run(n.send(ALERT)) is True
    h = httpx.Headers(seen["headers"])
    assert h["title"].startswith("[FARE DROP]")
    assert h["click"] == "http://localhost:8000"
    assert h["priority"] == "4"
    assert "FARE DROP" in seen["body"]


def test_ntfy_failure_returns_false_after_retry():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500)

    n = NtfyNotifier("https://ntfy.sh/topic", client=_client(handler))
    assert _run(n.send(ALERT)) is False
    assert calls["n"] == 2  # initial + one retry


def test_telegram_markdownv2_payload():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    t = TelegramNotifier("TOKEN123", "42", client=_client(handler))
    assert _run(t.send(ALERT)) is True
    p = seen["payload"]
    assert p["parse_mode"] == "MarkdownV2"
    assert p["chat_id"] == "42"
    assert "*\\[FARE DROP\\]" in p["text"]


def test_telegram_disabled_without_both_vars(monkeypatch, tmp_path):
    from app.cli import build_notifiers
    from app.config import Settings
    monkeypatch.delenv("NTFY_TOPIC_URL", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert build_notifiers(Settings(_env_file=None)) == []
