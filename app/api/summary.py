"""GET /api/summary — one payload for both cabins.

Per route+cabin: cheapest full-service effective price from the newest run
that stored one, verdict against the threshold target, cheapest rival quote
from the same run, a same-provider week note, and a 30-day low. "Full
service" means is_full_service = 1 and a real carrier code (never 'MKT').
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from .. import db
from ..config import AppConfig
from .deps import get_config, get_db

router = APIRouter()

NO_DATA = JSONResponse(status_code=503, content={"detail": "no data yet"})

STALE_AFTER = timedelta(hours=12)
LOW_WINDOW_DAYS = 30
_TS_FMT = "%Y-%m-%dT%H:%M:%SZ"
_CABINS = ("ECONOMY", "BUSINESS")


# ---- time helpers ----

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


# ---- run / row selection ----

_FSC = "f.is_full_service = 1 AND f.carrier_code <> 'MKT'"
_FSC_NOALIAS = "is_full_service = 1 AND carrier_code <> 'MKT'"


def _checked_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """Newest poll run that stored any full-service row.

    A newer FAILED or empty run must not blank the page, so runs without
    full-service rows are skipped entirely.
    """
    return conn.execute(
        "SELECT pr.* FROM poll_runs pr WHERE pr.completed_at IS NOT NULL"
        " AND EXISTS (SELECT 1 FROM fare_snapshots f"
        f"   WHERE f.poll_run_id = pr.id AND {_FSC})"
        " ORDER BY pr.completed_at DESC, pr.id DESC LIMIT 1"
    ).fetchone()


def _fsc_run_for(conn: sqlite3.Connection, route: str,
                 cabin: str) -> sqlite3.Row | None:
    """Newest run with a full-service row for this route+cabin."""
    return conn.execute(
        "SELECT pr.* FROM poll_runs pr WHERE pr.completed_at IS NOT NULL"
        " AND EXISTS (SELECT 1 FROM fare_snapshots f"
        f"   WHERE f.poll_run_id = pr.id AND {_FSC}"
        "     AND f.route = ? AND f.cabin = ?)"
        " ORDER BY pr.completed_at DESC, pr.id DESC LIMIT 1",
        (route, cabin)).fetchone()


def _cheapest_fsc_row(conn: sqlite3.Connection, run_id: int, route: str,
                      cabin: str) -> sqlite3.Row | None:
    """Cheapest full-service effective (price + bag) row; ties go to the
    latest. 'MKT' calendar rows and LCC rows are never a price source."""
    return conn.execute(
        "SELECT * FROM fare_snapshots"
        f" WHERE poll_run_id = ? AND route = ? AND cabin = ?"
        f"   AND {_FSC_NOALIAS} ORDER BY (price_sgd + bag_addon_sgd),"
        " captured_at DESC, id DESC LIMIT 1",
        (run_id, route, cabin)).fetchone()


def _trip_of_run(conn: sqlite3.Connection, run_id: int) -> tuple[str, str] | None:
    """(departure, return) of the newest full-service row in the run."""
    row = conn.execute(
        "SELECT departure_date, return_date FROM fare_snapshots"
        f" WHERE poll_run_id = ? AND {_FSC_NOALIAS}"
        " ORDER BY captured_at DESC, id DESC LIMIT 1",
        (run_id,)).fetchone()
    return None if row is None else (row["departure_date"], row["return_date"])


# ---- per-entry pieces ----

def _rival_codes(config: AppConfig, route: str, cabin: str) -> list[str]:
    """Configured rival codes for route+cabin, else the LCC fallback set.

    A present-but-empty list means "primary only": no rival.
    """
    entry = config.rivals.get(route)
    if entry is not None and cabin in entry:
        return list(entry[cabin])
    return list(config.lcc_reference_carriers)


def _rival_row(conn: sqlite3.Connection, price_row: sqlite3.Row, route: str,
               cabin: str, codes: list[str]) -> sqlite3.Row | None:
    """Cheapest rival (price + bag) from the newest run that has one.

    Same provider and the same trip dates as the primary price row, captured
    within 24 h of it: fli often drops budget carriers on a single check, and
    a blank comparison is worse than a fare from the previous check.
    """
    if not codes or price_row is None:
        return None
    placeholders = ",".join("?" * len(codes))
    return conn.execute(
        "SELECT * FROM fare_snapshots"
        " WHERE route = ? AND cabin = ? AND provider = ?"
        "   AND departure_date = ? AND return_date = ?"
        f"   AND carrier_code IN ({placeholders})"
        "   AND julianday(captured_at) >= julianday(?) - 1"
        "   AND julianday(captured_at) <= julianday(?) + 1"
        " ORDER BY poll_run_id DESC, (price_sgd + bag_addon_sgd), id DESC"
        " LIMIT 1",
        (route, cabin, price_row["provider"], price_row["departure_date"],
         price_row["return_date"], *codes, price_row["captured_at"],
         price_row["captured_at"])).fetchone()


def _week_note(conn: sqlite3.Connection, price_row: sqlite3.Row) -> str:
    """Same-provider week comparison for the full-service price row.

    Only the SAME provider is ever compared (a fallback switch changes the
    price basis, and the delta would be provider noise). The old reading is
    the cheapest full-service effective price per captured time, from the
    reading closest to 7 days before the price row's, inside a 5-9 day
    window. The winning carrier may differ between the two readings: what
    moves is the full-service floor, not one carrier.
    """
    t = _parse_ts(price_row["captured_at"])
    if t is None:
        return "First week of readings."
    lo = t - timedelta(days=9)
    hi = t - timedelta(days=5)
    mid = t - timedelta(days=7)
    candidates = conn.execute(
        "SELECT captured_at, MIN(price_sgd + bag_addon_sgd) AS eff"
        " FROM fare_snapshots"
        f" WHERE route = ? AND cabin = ? AND provider = ?"
        f"   AND {_FSC_NOALIAS}"
        "   AND captured_at BETWEEN ? AND ?"
        " GROUP BY captured_at",
        (price_row["route"], price_row["cabin"], price_row["provider"],
         lo.strftime(_TS_FMT), hi.strftime(_TS_FMT))).fetchall()
    best = None
    for r in candidates:
        rt = _parse_ts(r["captured_at"])
        if rt is None:
            continue
        diff = abs((rt - mid).total_seconds())
        if best is None or diff < best[0]:
            best = (diff, int(r["eff"]))
    if best is None:
        return "First week of readings."
    delta = int(price_row["price_sgd"]) + int(price_row["bag_addon_sgd"]) \
        - best[1]
    if abs(delta) < 10:
        return "Flat this week."
    n = f"S${abs(delta):,}"
    return (f"Down {n} this week." if delta < 0
            else f"Up {n} this week.")


def _low30(conn: sqlite3.Connection, route: str, cabin: str, provider: str,
           now: datetime) -> int | None:
    """Lowest full-service effective price in the last 30 days, same
    provider, any full-service carrier."""
    cutoff = (now - timedelta(days=LOW_WINDOW_DAYS)).strftime(_TS_FMT)
    row = conn.execute(
        "SELECT MIN(price_sgd + bag_addon_sgd) AS low FROM fare_snapshots"
        f" WHERE route = ? AND cabin = ? AND {_FSC_NOALIAS}"
        "   AND provider = ? AND captured_at >= ?",
        (route, cabin, provider, cutoff)).fetchone()
    return None if row["low"] is None else int(row["low"])


def _alt_for(price: int, stops: int | None, nonstop_price: int | None,
             any_price: int | None) -> dict | None:
    """The cheaper alternative fare for a winning range_quotes row
    (FT-J8 Run D), shared by summary bestAhead and history byDate.

    - chosen nonstop (`stops == 0`) and the any-stop grid is cheaper:
      {"price": any_price, "stops": "1+"}
    - chosen one-stop-or-unknown (`stops` NULL or >= 1) and a nonstop
      grid price exists: {"price": nonstop_price, "stops": 0}
    - otherwise null (old-schema rows read None everywhere -> null).
    """
    if stops == 0 and any_price is not None and any_price < price:
        return {"price": int(any_price), "stops": "1+"}
    if stops != 0 and nonstop_price is not None:
        return {"price": int(nonstop_price), "stops": 0}
    return None


def _best_ahead(conn: sqlite3.Connection, route: str, cabin: str) -> dict | None:
    """Cheapest range_quotes row for route+cabin from the newest range scan
    that has rows for that pair (any carrier). Ties at the minimum price
    prefer a labelled row (carrier_code <> 'ANY') over "ANY". None when
    there are none. nonstop_price/any_price ride along defensively (None
    when the columns are absent or NULL); `_public_ahead` turns them into
    the public `alt` object."""
    scan = conn.execute(
        "SELECT scan_id FROM range_quotes WHERE route=? AND cabin=?"
        " ORDER BY scan_id DESC LIMIT 1", (route, cabin)).fetchone()
    if scan is None:
        return None
    row = conn.execute(
        "SELECT * FROM range_quotes WHERE scan_id=? AND route=? AND cabin=?"
        " ORDER BY price_sgd, (carrier_code = 'ANY'), id DESC LIMIT 1",
        (scan["scan_id"], route, cabin)).fetchone()
    if row is None:
        return None
    keys = row.keys()  # old databases may lack the FT-J8/Run C columns

    def _opt(name: str) -> int | None:
        if name not in keys or row[name] is None:
            return None
        return int(row[name])

    return {"code": row["carrier_code"], "name": row["carrier_name"],
            "price": int(row["price_sgd"]),
            "departure": row["departure_date"], "return": row["return_date"],
            "stops": row["stops"] if "stops" in keys else None,
            "via": row["via"] if "via" in keys else None,
            "nonstop_price": _opt("nonstop_price"),
            "any_price": _opt("any_price")}


def _range_checked_at(conn: sqlite3.Connection) -> str | None:
    """completed_at of the newest range scan, null when there is none."""
    row = conn.execute(
        "SELECT completed_at FROM range_scans"
        " WHERE completed_at IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["completed_at"] if row is not None else None


def _verdict(price: int | None, target: int | None) -> str:
    if price is None:
        return "NO_DATA"
    if target is None or price > target:
        return "WAIT"
    return "BOOK"


def _entry(conn: sqlite3.Connection, config: AppConfig,
           thresholds: dict, now: datetime, route: str,
           cabin: str) -> dict:
    run = _fsc_run_for(conn, route, cabin)
    price_row = (_cheapest_fsc_row(conn, run["id"], route, cabin)
                 if run is not None else None)
    price = (int(price_row["price_sgd"]) + int(price_row["bag_addon_sgd"])
             if price_row is not None else None)
    carrier = {"code": price_row["carrier_code"],
               "name": price_row["carrier_name"]} if price_row else None
    target = thresholds.get((route, cabin), {}).get("target_price_sgd")
    info = config.destination_info.get(route)

    rival = None
    if price_row is not None:
        rr = _rival_row(conn, price_row, route, cabin,
                        _rival_codes(config, route, cabin))
        if rr is not None:
            rival = {"code": rr["carrier_code"], "name": rr["carrier_name"],
                     "effective": int(rr["price_sgd"])
                     + int(rr["bag_addon_sgd"]),
                     "bagFeeVerified": bool(rr["bag_fee_verified"])}

    low30 = (_low30(conn, route, cabin, price_row["provider"], now)
             if price_row is not None else None)

    return {
        "route": route,
        "city": (info.name if info and info.name else route),
        "photo": info.photo if info else None,
        "thumb": info.thumb if info else None,
        "photoAlt": info.photo_alt if info else None,
        "photoCredit": info.photo_credit if info else None,
        "airports": " \u00b7 ".join(config.destinations.get(route, [route])),
        "price": price,
        "target": target,
        "verdict": _verdict(price, target),
        "carrier": carrier,
        "rival": rival,
        "note": ("No full-service fare in the last check."
                 if price_row is None else _week_note(conn, price_row)),
        "low30": low30,
        "provider": price_row["provider"] if price_row is not None else None,
        "bestAhead": _public_ahead(_alert_price(conn, route, cabin)),
    }


def _ahead_or_now(ahead: dict | None, price_row, price: int | None) -> dict | None:
    """The near-date fare is inside the 10-month range too: when it beats the
    scan (the scan can miss a carrier, e.g. Juneyao), it is the cheapest."""
    if ahead is None or price_row is None or price is None:
        return ahead  # no scan yet: say nothing about the 10-month range
    if ahead["price"] <= price:
        return ahead
    return {"code": price_row["carrier_code"], "name": price_row["carrier_name"],
            "price": price, "departure": price_row["departure_date"],
            "return": price_row["return_date"],
            "stops": None, "via": None}


def _public_ahead(ahead: dict | None) -> dict | None:
    """The public bestAhead shape: exactly the eight display keys (provider
    and captured_at ride along inside `_alert_price` for the push sender).
    `alt` is the cheaper alternative fare object or null (`_alt_for`); the
    near-date winner from `_ahead_or_now` carries no grid prices, so its
    alt is always null."""
    if ahead is None:
        return None
    return {**{k: ahead[k] for k in ("code", "name", "price", "departure",
                                     "return", "stops", "via")},
            "alt": _alt_for(ahead["price"], ahead["stops"],
                            ahead.get("nonstop_price"),
                            ahead.get("any_price"))}


def _alert_price(conn: sqlite3.Connection, route: str,
                 cabin: str) -> dict | None:
    """The cheapest-ahead price as one flat record — the single shared source
    for both the summary `bestAhead` and the push-alert sender (FT-J7 Run B):
    the same value the page shows (`_ahead_or_now` over the 10-month scan and
    the near-date fare), never a second copy of the SQL.

    Returns {code, name, price, departure, return, stops, via, provider,
    captured_at}. stops/via describe the winning row's connection (None
    for nonstop, unlabelled or near-date rows); provider/captured_at
    describe the row that won: the range scan
    (completed_at, else started_at) when the scan wins, otherwise the
    near-date snapshot row. None when there is no range scan yet (same rule
    as `bestAhead`: no scan = say nothing about the 10-month range).
    """
    ahead = _best_ahead(conn, route, cabin)
    if ahead is None:
        return None
    run = _fsc_run_for(conn, route, cabin)
    price_row = (_cheapest_fsc_row(conn, run["id"], route, cabin)
                 if run is not None else None)
    price = (int(price_row["price_sgd"]) + int(price_row["bag_addon_sgd"])
             if price_row is not None else None)
    winner = _ahead_or_now(ahead, price_row, price)
    if winner is not ahead and price_row is not None:
        # the near-date snapshot beat the scan
        return {**winner, "provider": price_row["provider"],
                "captured_at": price_row["captured_at"]}
    row = conn.execute(
        "SELECT completed_at, started_at FROM range_scans"
        " WHERE id=(SELECT MAX(scan_id) FROM range_quotes"
        "   WHERE route=? AND cabin=?)", (route, cabin)).fetchone()
    captured = None
    if row is not None:
        captured = row["completed_at"] or row["started_at"]
    return {**winner, "provider": "fli", "captured_at": captured}


@router.get("/summary")
def summary(
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
):
    try:
        if not db.has_snapshots(conn):
            return NO_DATA
        now = datetime.now(timezone.utc)
        thresholds = db.get_thresholds(conn)

        last = db.last_poll_run(conn)
        checked = _checked_run(conn)
        checked_at = checked["completed_at"] if checked is not None else None
        checked_dt = _parse_ts(checked_at)
        stale = ((last is not None and last["status"] == "FAILED")
                 or checked_dt is None
                 or (now - checked_dt) > STALE_AFTER)

        trip = _trip_of_run(conn, checked["id"]) \
            if checked is not None else None
        provider = None
        if trip is not None:
            prow = conn.execute(
                "SELECT provider FROM fare_snapshots"
                f" WHERE poll_run_id = ? AND {_FSC_NOALIAS}"
                " ORDER BY captured_at DESC, id DESC LIMIT 1",
                (checked["id"],)).fetchone()
            provider = prow["provider"] if prow is not None else None

        cabins = {
            cabin: [_entry(conn, config, thresholds, now, route, cabin)
                    for route in config.destinations]
            for cabin in _CABINS
        }
        return {
            "origin": config.origin,
            "originName": config.origin_name or config.origin,
            "checkedAt": checked_at,
            "lastPoll": {"status": last["status"] if last else None,
                         "completedAt": last["completed_at"] if last else None},
            "stale": stale,
            "provider": provider,
            "rangeCheckedAt": _range_checked_at(conn),
            "trip": None if trip is None else
                {"departure": trip[0], "return": trip[1]},
            "cabins": cabins,
        }
    except sqlite3.Error:
        return NO_DATA