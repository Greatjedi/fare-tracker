"""Daily whole-range scan: cheapest full-service fares ~10 months ahead.

One single-airline round-trip `search_dates` call per route/cabin/carrier
covers ~60 days reliably, so the bookable range is walked in fixed windows.
Empty windows are the normal far-out fli answer, not errors; failing calls
are recorded and the scan carries on. Three consecutive empty-or-failing
calls trigger one 120 s back-off (Google Flights throttles bursts), then the
streak resets.

The `sleep` parameter is injectable so offline tests run instantly.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import db
from ..config import AppConfig
from ..providers.base import ProviderError

log = logging.getLogger(__name__)

# Departure-day windows from `today`: 1-60, 61-120, ... 241-300 (~10 months).
WINDOWS: tuple[tuple[int, int], ...] = (
    (1, 60), (61, 120), (121, 180), (181, 240), (241, 300),
)
CABINS: tuple[str, ...] = ("ECONOMY", "BUSINESS")
BACKOFF_SECONDS = 120.0   # one pause after a streak of empty/failing calls
BACKOFF_STREAK = 3        # consecutive empty-or-failing calls that trigger it
TZ = ZoneInfo("Asia/Singapore")


def _carrier_name(app: AppConfig, code: str) -> str:
    try:
        return app.carrier(code).name
    except KeyError:
        return code


async def run_range_scan(
    conn: sqlite3.Connection,
    app: AppConfig,
    fli_provider,
    stay_days: int = 12,
    today: date | None = None,
    sleep=asyncio.sleep,
) -> dict:
    """Scan every configured route/cabin/full-service carrier across
    WINDOWS. Returns {"scan_id", "status", "calls", "rows", "errors"}."""
    today = today or datetime.now(TZ).date()
    scan_id = db.insert_range_scan(conn)
    calls = 0
    rows_total = 0
    errors: list[str] = []
    streak = 0

    for route in app.destinations:
        for cabin in CABINS:
            codes = app.full_service.get(route) or [app.primary_carrier]
            for code in codes:
                name = _carrier_name(app, code)
                for window_no, (lo, hi) in enumerate(WINDOWS, start=1):
                    start = today + timedelta(days=lo)
                    end = today + timedelta(days=hi)
                    calls += 1
                    try:
                        results = await fli_provider.fetch_range(
                            route, cabin, code, start, end, stay_days)
                    except ProviderError as exc:
                        log.warning("range scan %s/%s/%s window %d failed: %s",
                                    route, cabin, code, window_no, exc)
                        errors.append(
                            f"{route}/{cabin}/{code} window {window_no}: {exc}")
                        streak += 1
                        if streak >= BACKOFF_STREAK:
                            await sleep(BACKOFF_SECONDS)
                            streak = 0
                        continue
                    if results:
                        streak = 0
                        captured = db.utcnow_iso()
                        db.insert_range_quotes(conn, [
                            (scan_id, captured, route, cabin, code, name,
                             dep.isoformat(), ret.isoformat(), price, "fli")
                            for dep, ret, price in results
                        ])
                        rows_total += len(results)
                    else:
                        streak += 1
                        if streak >= BACKOFF_STREAK:
                            await sleep(BACKOFF_SECONDS)
                            streak = 0

    if not rows_total:
        status = "FAILED"
    elif errors:
        status = "PARTIAL"
    else:
        status = "SUCCESS"
    db.finish_range_scan(
        conn, scan_id, status, calls, "; ".join(errors) or None)
    return {"scan_id": scan_id, "status": status, "calls": calls,
            "rows": rows_total, "errors": errors}