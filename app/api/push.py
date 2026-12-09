"""Web push alert endpoints (FT-J7 Run B): /api/push/*.

PUBLIC on the live site, so everything here is hardened: body size cap
before parsing, https-only push-service hosts on an allowlist (this server
must never be used to call arbitrary URLs), key format checks, a per-IP
sliding-window rate limit, and endpoints (bearer tokens) never logged in
full — the host only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import db
from ..config import AppConfig, Settings
from ..services.push import TESTS_PER_DAY, _send_one, load_or_create_vapid, \
    vapid_public_key
from .deps import get_config, get_db, get_settings

log = logging.getLogger(__name__)

router = APIRouter()

PUSH_DISABLED = JSONResponse(
    status_code=503, content={"detail": "push alerts are disabled"})
BAD_REQUEST = "Invalid request"
CAP_REACHED = "This tracker has reached its alert limit."

MAX_BODY_BYTES = 8 * 1024
MAX_ENDPOINT_LEN = 1024
ALLOWED_PUSH_HOSTS = (
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "notify.windows.com",
    "push.apple.com",
)
TARGET_MIN, TARGET_MAX = 50, 50000
CABINS = ("ECONOMY", "BUSINESS")
# urlsafe base64, padding optional
_B64_URLSAFE = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_=")

# --- per-IP sliding-window rate limit (in memory, bounded) ---
RATE_MAX = 20
RATE_WINDOW = 600.0  # 10 minutes
RATE_MAX_IPS = 10_000
_rate_lock = threading.Lock()
_rate_hits: "OrderedDict[str, deque[float]]" = OrderedDict()


def client_ip(request: Request, settings: Settings) -> str:
    """Socket peer, unless TRUST_PROXY_HEADERS says the proxy is trusted."""
    if settings.trust_proxy_headers:
        cf = request.headers.get("cf-connecting-ip")
        if cf:
            return cf.strip()
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limit(ip: str) -> int | None:
    """Sliding window: returns seconds to wait (Retry-After) when the IP is
    over RATE_MAX in RATE_WINDOW, else None. Keeps at most RATE_MAX_IPS IPs,
    dropping the oldest."""
    now = time.monotonic()
    with _rate_lock:
        if ip not in _rate_hits:
            if len(_rate_hits) >= RATE_MAX_IPS:
                _rate_hits.popitem(last=False)  # oldest IP out
            _rate_hits[ip] = deque()
        hits = _rate_hits[ip]
        while hits and now - hits[0] >= RATE_WINDOW:
            hits.popleft()
        if len(hits) >= RATE_MAX:
            retry_after = int(RATE_WINDOW - (now - hits[0])) + 1
            return max(retry_after, 1)
        hits.append(now)
        return None


def _reset_rate_limit() -> None:  # tests
    with _rate_lock:
        _rate_hits.clear()


def _endpoint_host(endpoint: str) -> str:
    return urlparse(endpoint).netloc


def _valid_endpoint(value) -> str:
    """https only, <= 1024 chars, host equal to or ending in an allowed
    push service (stops this server calling arbitrary URLs)."""
    if not isinstance(value, str) or not value \
            or len(value) > MAX_ENDPOINT_LEN:
        raise HTTPException(422, BAD_REQUEST)
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc:
        raise HTTPException(422, BAD_REQUEST)
    host = (parsed.hostname or "").lower()
    if not any(host == h or host.endswith("." + h)
               for h in ALLOWED_PUSH_HOSTS):
        raise HTTPException(422, BAD_REQUEST)
    return value


def _valid_b64(value, max_len: int) -> str:
    if not isinstance(value, str) or not value or len(value) > max_len \
            or not set(value) <= _B64_URLSAFE:
        raise HTTPException(422, BAD_REQUEST)
    return value


async def _parse_body(request: Request) -> dict:
    """Body cap FIRST, then parse. Oversize or malformed -> 422."""
    raw = request.headers.get("content-length")
    if raw is not None and raw.isdigit() and int(raw) > MAX_BODY_BYTES:
        raise HTTPException(422, BAD_REQUEST)
    # Stream with a running cap so a chunked body (no Content-Length) is
    # never buffered past MAX_BODY_BYTES.
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise HTTPException(422, BAD_REQUEST)
        chunks.append(chunk)
    body = b"".join(chunks)
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(422, BAD_REQUEST)
    if not isinstance(data, dict):
        raise HTTPException(422, BAD_REQUEST)
    return data


def _sgt_day(settings: Settings) -> str:
    return datetime.now(ZoneInfo(settings.timezone)).date().isoformat()


def _validate_alerts(data, config: AppConfig) -> list[dict]:
    alerts = data.get("alerts")
    if alerts is None:
        alerts = []
    if not isinstance(alerts, list) \
            or len(alerts) > 2 * len(config.destinations):
        raise HTTPException(422, BAD_REQUEST)
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for a in alerts:
        if not isinstance(a, dict):
            raise HTTPException(422, BAD_REQUEST)
        route, cabin, target = a.get("route"), a.get("cabin"), a.get("target")
        if route not in config.destinations:
            raise HTTPException(422, BAD_REQUEST)
        if not isinstance(cabin, str) or cabin.upper() not in CABINS:
            raise HTTPException(422, BAD_REQUEST)
        if isinstance(target, bool) or not isinstance(target, int) \
                or not TARGET_MIN <= target <= TARGET_MAX:
            raise HTTPException(422, BAD_REQUEST)
        pair = (route, cabin.upper())
        if pair in seen:
            raise HTTPException(422, BAD_REQUEST)
        seen.add(pair)
        out.append({"route": route, "cabin": cabin.upper(), "target": target})
    return out


@router.get("/push/key")
def push_key(settings: Settings = Depends(get_settings)):
    if not settings.push_enabled:
        return PUSH_DISABLED
    try:
        return {"publicKey": vapid_public_key(settings)}
    except Exception:
        log.exception("could not load VAPID key")
        raise HTTPException(503, detail="push alerts are unavailable")


@router.post("/push/subscribe")
async def push_subscribe(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
    settings: Settings = Depends(get_settings),
):
    if not settings.push_enabled:
        return PUSH_DISABLED
    wait = rate_limit(client_ip(request, settings))
    if wait is not None:
        raise _retry_429(wait)
    data = await _parse_body(request)
    sub = data.get("subscription")
    if not isinstance(sub, dict):
        raise HTTPException(422, BAD_REQUEST)
    endpoint = _valid_endpoint(sub.get("endpoint"))
    keys = sub.get("keys")
    if not isinstance(keys, dict):
        raise HTTPException(422, BAD_REQUEST)
    _valid_b64(keys.get("p256dh"), 128)
    _valid_b64(keys.get("auth"), 64)
    alerts = _validate_alerts(data, config)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log.info("push subscribe from %s", _endpoint_host(endpoint))

    existing = db.push_subscription_by_endpoint(conn, endpoint)
    if existing is None and db.push_subscription_count(conn) \
            >= settings.push_max_subscriptions:
        raise HTTPException(429, detail=CAP_REACHED)

    if not alerts:
        # empty alerts = delete the subscription
        if existing is not None:
            conn.execute("DELETE FROM push_subscriptions WHERE id=?",
                         (existing["id"],))
            conn.commit()
        return {"ok": True, "alerts": 0}

    if existing is None:
        cur = conn.execute(
            "INSERT INTO push_subscriptions (endpoint, p256dh, auth,"
            " created_at, updated_at) VALUES (?,?,?,?,?)",
            (endpoint, keys["p256dh"], keys["auth"], now, now))
        sub_id = int(cur.lastrowid)
    else:
        sub_id = int(existing["id"])
        conn.execute(
            "UPDATE push_subscriptions SET p256dh=?, auth=?, updated_at=?"
            " WHERE id=?", (keys["p256dh"], keys["auth"], now, sub_id))
    # replace the alert set; keep last_sent_* for pairs whose target did
    # not change, clear it where the target moved.
    old = {f"{r['route']}|{r['cabin']}": r for r
           in db.push_alerts_for_sub(conn, sub_id)}
    conn.execute("DELETE FROM push_alerts WHERE sub_id=?", (sub_id,))
    for a in alerts:
        prev = old.get(f"{a['route']}|{a['cabin']}")
        keep = prev is not None and int(prev["target_sgd"]) == a["target"]
        conn.execute(
            "INSERT INTO push_alerts (sub_id, route, cabin, target_sgd,"
            " last_sent_price, last_sent_provider, last_sent_departure,"
            " last_sent_at) VALUES (?,?,?,?,?,?,?,?)",
            (sub_id, a["route"], a["cabin"], a["target"],
             prev["last_sent_price"] if keep else None,
             prev["last_sent_provider"] if keep else None,
             prev["last_sent_departure"] if keep else None,
             prev["last_sent_at"] if keep else None))
    conn.commit()
    return {"ok": True, "alerts": len(alerts)}


@router.post("/push/unsubscribe")
async def push_unsubscribe(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    if not settings.push_enabled:
        return PUSH_DISABLED
    wait = rate_limit(client_ip(request, settings))
    if wait is not None:
        raise _retry_429(wait)
    data = await _parse_body(request)
    endpoint = _valid_endpoint(data.get("endpoint"))
    log.info("push unsubscribe from %s", _endpoint_host(endpoint))
    conn.execute("DELETE FROM push_subscriptions WHERE endpoint=?",
                 (endpoint,))
    conn.commit()
    return {"ok": True}


@router.post("/push/test")
async def push_test(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    if not settings.push_enabled:
        return PUSH_DISABLED
    wait = rate_limit(client_ip(request, settings))
    if wait is not None:
        raise _retry_429(wait)
    data = await _parse_body(request)
    endpoint = _valid_endpoint(data.get("endpoint"))
    sub = db.push_subscription_by_endpoint(conn, endpoint)
    if sub is None:
        raise HTTPException(404, detail="unknown subscription")
    day = _sgt_day(settings)
    tests_today = int(sub["tests_today"]) \
        if sub["tests_day"] == day else 0
    if tests_today >= TESTS_PER_DAY:
        raise HTTPException(429, detail="Test limit reached for today")
    conn.execute(
        "UPDATE push_subscriptions SET tests_today=?, tests_day=?"
        " WHERE id=?", (tests_today + 1, day, sub["id"]))
    conn.commit()
    log.info("push test to %s", _endpoint_host(endpoint))
    outcome = await asyncio.to_thread(
        _send_one, sub, {"title": "Fares", "body": "Alerts are on",
                         "url": "/", "tag": "push-test"},
        settings, load_or_create_vapid(settings))
    if outcome == "removed":
        conn.execute("DELETE FROM push_subscriptions WHERE id=?",
                     (sub["id"],))
        conn.commit()
    return {"ok": outcome == "sent"}


def _retry_429(retry_after: int) -> HTTPException:
    exc = HTTPException(429, detail="Too many requests")
    exc.headers = {"Retry-After": str(retry_after)}
    return exc