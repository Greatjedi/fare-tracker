"""Web push alerts (FT-J7 Run B): VAPID key handling + the alert sender.

The VAPID private key is a standalone PEM file next to the database
(vapid_private.pem, chmod 0600). Deleting it rotates the keys: every
subscription then dies with a 404/410 on the next send and is removed.
The public key served to browsers is derived from the loaded private key
(uncompressed P-256 point, urlsafe base64, no padding) — never stored.

The alert price per route+cabin comes from app.api.summary._alert_price —
the SAME value the page shows as bestAhead (cheaper of the 10-month scan
and the near-date fare); the SQL is not copied here.

The private key is never logged or printed. Endpoints are bearer tokens:
only their host is ever logged.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from ..api.summary import _alert_price
from ..config import AppConfig, Settings

log = logging.getLogger(__name__)

TS_FMT = "%Y-%m-%dT%H:%M:%SZ"
FRESH_AFTER = timedelta(hours=36)
TESTS_PER_DAY = 3
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug",
           "Sep", "Oct", "Nov", "Dec")


# ------------------------------------------------------------- VAPID keys

def vapid_key_path(settings: Settings) -> Path:
    """vapid_private.pem in the same folder as the database."""
    return Path(settings.database_path).resolve().parent / "vapid_private.pem"


def load_or_create_vapid(settings: Settings) -> Vapid:
    """Load VAPID from the PEM file next to the database, creating it
    (0600) on first need. The public key is derived here, not stored."""
    path = vapid_key_path(settings)
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        vapid = Vapid()
        vapid.generate_keys()
        vapid.save_key(str(path))
        os.chmod(path, 0o600)
        log.info("generated VAPID key at %s", path)
    else:
        vapid = Vapid.from_file(str(path))
    return vapid


def vapid_public_key(settings: Settings) -> str:
    """Uncompressed P-256 point of the loaded key, urlsafe base64, no padding."""
    vapid = load_or_create_vapid(settings)
    point = vapid.public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(point).rstrip(b"=").decode("ascii")


# ----------------------------------------------------------------- payload

def _day_month(iso: str) -> str:
    """'2027-01-03' -> '3 Jan'."""
    d = datetime.strptime(iso, "%Y-%m-%d")
    return f"{d.day} {_MONTHS[d.month - 1]}"


def alert_payload(config: AppConfig, route: str, cabin: str, target: int,
                  price: dict) -> dict:
    city = config.destination_info[route].name \
        if route in config.destination_info else route
    cabin_word = "Economy" if cabin == "ECONOMY" else "Business"
    # FT-J8: name the connection when the winning row has one
    via = price.get("via")
    via_text = f" via {via}" if via else ""
    return {
        "title": f"{city} {cabin_word.lower()} under S${target}",
        "body": (f"{price['name']} S${price['price']:,}{via_text} · "
                 f"{_day_month(price['departure'])} \u2013 "
                 f"{_day_month(price['return'])}"),
        "url": f"/#{route}",
        "tag": f"{route}-{cabin}",
    }


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, TS_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None


# ------------------------------------------------------------------ sender

def _dedupe_send(price: int, provider: str, departure: str,
                 alert: sqlite3.Row) -> bool:
    """Dedupe rules (FT-J7): never resend the same departure at the same or
    a higher price. Send when any of: never sent (last_sent_price null); the
    provider differs AND the departure differs; same provider and the price
    dropped by at least 10."""
    last = alert["last_sent_price"]
    if last is None:
        return True
    if alert["last_sent_provider"] != provider \
            and alert["last_sent_departure"] != departure:
        return True
    if alert["last_sent_provider"] == provider and price <= last - 10:
        return True
    return False


def _today_scan_success(conn: sqlite3.Connection, tz: ZoneInfo,
                        now: datetime) -> bool:
    """The NEWEST range scan of the SGT day is a SUCCESS. A throttled PARTIAL
    scan must not re-arm alerts (it may have missed the cheap date)."""
    day = now.astimezone(tz).date().isoformat()
    rows = conn.execute(
        "SELECT started_at, status FROM range_scans ORDER BY id DESC LIMIT 5"
    ).fetchall()
    for r in rows:
        started = _parse_ts(r["started_at"])
        if started is None or started.astimezone(tz).date().isoformat() != day:
            continue
        return r["status"] == "SUCCESS"
    return False


def _send_one(sub: sqlite3.Row, payload: dict, settings: Settings,
              vapid: Vapid) -> str:
    """Fire one push; returns 'sent', 'removed' or 'failed'. Never raises."""
    info = {"endpoint": sub["endpoint"],
            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}}
    host = urlparse(sub["endpoint"]).netloc
    try:
        webpush(
            subscription_info=info,
            data=json.dumps(payload),
            vapid_private_key=vapid,
            vapid_claims={"sub": settings.vapid_subject_value},
            ttl=86400,
            timeout=10,
        )
        return "sent"
    except WebPushException as exc:
        status = exc.status_code
        if status in (404, 410):
            return "removed"
        log.warning("push to %s failed: HTTP %s", host, status)
        return "failed"
    except Exception:
        log.exception("push to %s errored", host)
        return "failed"


async def send_push_alerts(conn: sqlite3.Connection, config: AppConfig,
                           settings: Settings,
                           dry_run: bool = False) -> dict:
    """Evaluate every stored alert against the shared cheapest-ahead price
    and send what qualifies. Returns {"sent", "failed", "removed", "skipped"}
    (plus "titles" on a dry run — no network, no state change)."""
    counts = {"sent": 0, "failed": 0, "removed": 0, "skipped": 0}
    titles: list[str] = []
    if not settings.push_enabled:
        return counts
    now = datetime.now(timezone.utc)
    tz = ZoneInfo(settings.timezone)
    vapid = None if dry_run else load_or_create_vapid(settings)
    subs = conn.execute(
        "SELECT * FROM push_subscriptions").fetchall()
    prices: dict[tuple[str, str], dict | None] = {}  # one lookup per pair
    for sub in subs:
        alerts = conn.execute(
            "SELECT * FROM push_alerts WHERE sub_id=? ORDER BY route, cabin",
            (sub["id"],)).fetchall()
        for alert in alerts:
            route, cabin = alert["route"], alert["cabin"]
            if (route, cabin) not in prices:
                prices[(route, cabin)] = _alert_price(conn, route, cabin)
            price = prices[(route, cabin)]
            # Freshness guard: skip (state untouched) unless the price row is
            # < 36 h old AND the departure is after today (SGT).
            captured = _parse_ts(price["captured_at"]) if price else None
            if price is None or captured is None \
                    or (now - captured) > FRESH_AFTER:
                counts["skipped"] += 1
                continue
            today_sgt = now.astimezone(tz).date()
            try:
                dep = datetime.strptime(price["departure"], "%Y-%m-%d").date()
            except ValueError:
                counts["skipped"] += 1
                continue
            if dep <= today_sgt:
                counts["skipped"] += 1
                continue
            target = int(alert["target_sgd"])
            p = int(price["price"])
            if p <= target:
                if not _dedupe_send(p, price["provider"],
                                    price["departure"], alert):
                    counts["skipped"] += 1
                    continue
                payload = alert_payload(config, route, cabin, target, price)
                if dry_run:
                    counts["sent"] += 1
                    titles.append(payload["title"])
                    continue
                outcome = await asyncio.to_thread(
                    _send_one, sub, payload, settings, vapid)
                if outcome == "removed":
                    conn.execute(
                        "DELETE FROM push_subscriptions WHERE id=?",
                        (sub["id"],))
                    conn.commit()
                    counts["removed"] += 1
                    break  # subscription gone: its other alerts are too
                elif outcome == "failed":
                    counts["failed"] += 1
                    continue
                else:
                    counts["sent"] += 1
                conn.execute(
                    "UPDATE push_alerts SET last_sent_price=?,"
                    " last_sent_provider=?, last_sent_departure=?,"
                    " last_sent_at=? WHERE sub_id=? AND route=? AND cabin=?",
                    (p, price["provider"], price["departure"],
                     now.strftime(TS_FMT), sub["id"], route, cabin))
                conn.commit()
            elif not dry_run and _today_scan_success(conn, tz, now):
                # Re-arm only above target AND with the newest range scan of
                # the day a SUCCESS.
                conn.execute(
                    "UPDATE push_alerts SET last_sent_price=NULL,"
                    " last_sent_provider=NULL, last_sent_departure=NULL,"
                    " last_sent_at=NULL WHERE sub_id=? AND route=? AND cabin=?",
                    (sub["id"], route, cabin))
                conn.commit()
    if dry_run:
        counts["titles"] = titles
    return counts