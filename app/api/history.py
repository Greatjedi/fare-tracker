"""GET /api/history — 10-month price history to pick an alert target.

Built only from the range scan (range_scans / range_quotes, provider fli,
12-day trip); providers are never mixed in one series. "Fare" = cheapest
full-service round-trip price in SGD for route+cabin. Dates/days are
Asia/Singapore (settings.timezone).

- byDate: the newest range scan with rows for route+cabin, one item per
  departure date (cheapest row across carriers, ties: lowest carrier code).
- stats: low/typical/high/suggested over byDate prices (nearest-rank
  percentiles), plus share; suggested and share are null when n < 10,
  stats null when there are no rows.
- daily: one point per SGT day over the last 120 SUCCESS/PARTIAL scans with
  rows (newest scan of the day wins; thin scans are skipped so a throttled
  check cannot draw a false spike), oldest first.
"""
from __future__ import annotations

import math
import sqlite3
import statistics
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from .. import db
from ..config import AppConfig, Settings
from .deps import get_config, get_db, get_settings
from .summary import _alt_for

router = APIRouter()

NO_DATA = JSONResponse(status_code=503, content={"detail": "no data yet"})
CABINS = ("ECONOMY", "BUSINESS")
DAILY_SCAN_LIMIT = 120
_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _parse_ts(value: str | None) -> datetime | None:
    """Parse the '%Y-...Z' timestamps the poller writes; None when unusable."""
    if not value:
        return None
    try:
        return datetime.strptime(value, _TS_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _nearest_rank(sorted_prices: list[int], pct: float) -> int:
    """Nearest-rank percentile: rank = ceil(pct * n), 1-indexed."""
    idx = math.ceil(pct * len(sorted_prices)) - 1
    return sorted_prices[max(idx, 0)]


def _stats(prices: list[int]) -> dict | None:
    """low/typical/high/suggested/share/n over byDate prices.

    suggested = 20th percentile (nearest-rank) rounded to the NEAREST
    multiple of 10, unless that rounds BELOW the percentile, in which case
    the percentile itself (rounding down could fall under a cluster of
    identical fares: 59 Perth dates at S$611 gave S$610 and a 4% share).
    It is never below low. share = fraction of dates at or under it.
    n < 10: suggested and share null. No rows: stats null.
    """
    if not prices:
        return None
    s = sorted(prices)
    n = len(s)
    out: dict = {
        "low": s[0],
        "typical": int(round(statistics.median(s))),
        "high": _nearest_rank(s, 0.90),
        "n": n,
    }
    if n < 10:
        out["suggested"] = None
        out["share"] = None
        return out
    p20 = _nearest_rank(s, 0.20)
    rounded = ((p20 + 5) // 10) * 10
    suggested = rounded if rounded >= p20 else p20
    out["suggested"] = suggested
    out["share"] = round(sum(1 for p in s if p <= suggested) / n, 2)
    return out


def _stops_via(conn: sqlite3.Connection, route: str, cabin: str,
               scan_id: int) -> dict[str, tuple[int | None, str | None,
                                                    int | None,
                                                    int | None]]:
    """(stops, via, nonstop_price, any_price) of the cheapest row per
    departure date in a scan — the same row range_by_date picks (ties:
    price, carrier code, id). Missing columns read None (old databases)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(range_quotes)")}
    names = ("stops", "via", "nonstop_price", "any_price")
    select = ", ".join(f"rq.{n}" if n in cols else f"NULL AS {n}"
                       for n in names)
    rows = conn.execute(
        f"SELECT rq.departure_date, {select} FROM range_quotes rq"
        " WHERE rq.scan_id=? AND rq.route=? AND rq.cabin=?"
        " AND rq.id = (SELECT r2.id FROM range_quotes r2"
        "   WHERE r2.scan_id=rq.scan_id AND r2.route=rq.route"
        "   AND r2.cabin=rq.cabin AND r2.departure_date=rq.departure_date"
        "   ORDER BY r2.price_sgd, r2.carrier_code, r2.id LIMIT 1)",
        (scan_id, route, cabin)).fetchall()
    return {r["departure_date"]: tuple(r[n] for n in names)
            for r in rows}


def _daily(conn: sqlite3.Connection, route: str, cabin: str,
           tz: ZoneInfo) -> list[dict]:
    """One point per SGT day over the last DAILY_SCAN_LIMIT scans with rows,
    oldest first. Thin scans (per-date count under half the median of the
    series) are skipped; the newest scan of a day wins."""
    scans = db.range_scans_with_rows(conn, route, cabin, DAILY_SCAN_LIMIT)
    if not scans:
        return []
    per_scan = [(sc, [int(r["price_sgd"])
                      for r in db.range_by_date(conn, route, cabin, sc["id"])])
                for sc in scans]
    median_count = statistics.median(len(prices) for _, prices in per_scan)
    newest_by_day: dict[str, list[int]] = {}
    for sc, prices in per_scan:  # newest first: first sighting wins
        if len(prices) < median_count / 2:
            continue  # throttled scan: would draw a false spike
        started = _parse_ts(sc["started_at"])
        if started is None:
            continue
        day = started.astimezone(tz).date().isoformat()
        newest_by_day.setdefault(day, prices)
    return [{"date": day, "low": min(prices),
             "typical": int(round(statistics.median(prices)))}
            for day, prices in sorted(newest_by_day.items())]


@router.get("/history")
def history(
    route: str,
    cabin: str,
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
    settings: Settings = Depends(get_settings),
):
    cabin_u = cabin.upper()
    if cabin_u not in CABINS:
        raise HTTPException(422, detail="cabin must be ECONOMY or BUSINESS")
    if route not in config.destinations:
        raise HTTPException(404, detail="unknown route")
    try:
        scan_id = db.range_scan_with_rows(conn, route, cabin_u)
        by_date: list[dict] = []
        stats: dict | None = None
        scanned_at: str | None = None
        if scan_id is not None:
            scan = conn.execute(
                "SELECT started_at, completed_at FROM range_scans WHERE id=?",
                (scan_id,)).fetchone()
            if scan is not None:
                scanned_at = scan["completed_at"] or scan["started_at"]
            sv = _stops_via(conn, route, cabin_u, scan_id)
            by_date = []
            for r in db.range_by_date(conn, route, cabin_u, scan_id):
                stops, via, ns_price, an_price = sv.get(
                    r["departure_date"], (None, None, None, None))
                by_date.append({
                    "departure": r["departure_date"],
                    "return": r["return_date"],
                    "price": int(r["price_sgd"]),
                    "code": r["carrier_code"],
                    "name": r["carrier_name"],
                    "stops": stops,
                    "via": via,
                    "alt": _alt_for(int(r["price_sgd"]), stops, ns_price,
                                    an_price)})
            stats = _stats([d["price"] for d in by_date])
        info = config.destination_info.get(route)
        return {
            "route": route,
            "city": (info.name if info and info.name else route),
            "cabin": cabin_u,
            "scannedAt": scanned_at,
            "byDate": by_date,
            "stats": stats,
            "daily": _daily(conn, route, cabin_u, ZoneInfo(settings.timezone)),
        }
    except sqlite3.Error:
        return NO_DATA