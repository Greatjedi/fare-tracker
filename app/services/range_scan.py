"""Daily whole-range scan: cheapest full-service fares ~10 months ahead.

Two modes (`range_scan.mode` in config.yaml):

- `per_carrier` (default, the original scan): one single-airline
  round-trip `search_dates` call per route/cabin/carrier window.
- `all_airlines` (FT-J8): per route/cabin/window up to TWO grid
  `search_dates` calls across EVERY airline except the budget ones
  (`AppConfig.excluded_carriers()`): the "any" grid (<= `max_stops` stops
  each way) and, when `prefer_nonstop`, a "nonstop" grid (0 stops).
  Empty-or-failed grid calls are re-run in `empty_retry_passes` extra
  passes (after `empty_retry_pause_s` each) before being recorded as
  errors; rows are written per route/cabin only after all passes, one row
  per date holding the CHOSEN fare (C3: prefer nonstop unless the
  one-stop-or-better fare saves enough) plus both grid prices.
  Afterwards the cheapest dates get a round-trip `search_flights` call
  naming the airline (label_range_quote — the grid price is never
  changed).

One call covers ~60 days reliably, so the bookable range is walked in
fixed windows. Empty windows are the normal far-out fli answer, not
errors; failing calls are recorded and the scan carries on. Three
consecutive empty-or-failing calls trigger one 120 s back-off (Google
Flights throttles bursts), then the streak resets.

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


async def _walk_windows(fetch, label: str, today: date, sleep,
                        state: dict, on_rows) -> tuple[int, int, list[str]]:
    """One `fetch(window_no, start, end)` call per WINDOWS entry.

    Returns (calls, rows, errors). Empty-or-failing calls feed the shared
    back-off streak in `state` ({"streak": int}); non-empty results call
    `on_rows(results)` immediately.
    """
    calls = rows = 0
    errors: list[str] = []
    for window_no, (lo, hi) in enumerate(WINDOWS, start=1):
        calls += 1
        try:
            results = await fetch(window_no, today + timedelta(days=lo),
                                  today + timedelta(days=hi))
        except ProviderError as exc:
            log.warning("range scan %s window %d failed: %s",
                        label, window_no, exc)
            errors.append(f"{label} window {window_no}: {exc}")
            state["streak"] += 1
            if state["streak"] >= BACKOFF_STREAK:
                await sleep(BACKOFF_SECONDS)
                state["streak"] = 0
            continue
        if results:
            state["streak"] = 0
            rows += len(results)
            on_rows(results)
        else:
            state["streak"] += 1
            if state["streak"] >= BACKOFF_STREAK:
                await sleep(BACKOFF_SECONDS)
                state["streak"] = 0
    return calls, rows, errors


def _pick_fare(cfg, ns: int | None, an: int | None) -> tuple[int | None, int | None]:
    """(price, stops) for one departure date from the nonstop (`ns`) and
    one-stop-or-better (`an`) grid prices — C3's choose rule.

    Prefer nonstop unless the other fare saves at least
    `nonstop_min_saving_sgd` AND at least `nonstop_min_saving_pct` % of the
    nonstop price; `prefer_nonstop` False keeps the "any" fare (Run A's
    behaviour). stops is 0 only when the nonstop fare was chosen —
    otherwise the stops of the "any" fare stay unknown until identify.
    """
    if not cfg.prefer_nonstop or ns is None:
        return an, None
    if an is None or an >= ns:
        return ns, 0
    saving = ns - an
    if saving >= cfg.nonstop_min_saving_sgd \
            and saving * 100 >= cfg.nonstop_min_saving_pct * ns:
        return an, None
    return ns, 0


async def _scan_all_airlines(conn, app: AppConfig, fli_provider, scan_id: int,
                             stay_days: int, today: date,
                             sleep) -> dict:
    """FT-J8 Run C all_airlines scan: collect both grids per route/cabin
    into memory (pass 1 + `empty_retry_passes` retry passes over the
    empty/failed (route, cabin, window, kind) entries), then choose one
    row per date and identify the cheapest dates."""
    cfg = app.range_scan
    exclude = app.excluded_carriers()
    kinds = ("any", "nonstop") if cfg.prefer_nonstop else ("any",)
    max_stops_of = {"any": cfg.max_stops, "nonstop": 0}
    grids: dict[tuple[str, str], dict[str, dict]] = {
        (route, cabin): {kind: {} for kind in kinds}
        for route in app.destinations for cabin in CABINS}
    # pending: (route, cabin, window index, kind) still empty or failed,
    # mapped to the reason text recorded when it stays that way.
    pending: dict[tuple, str] = {
        (route, cabin, w, kind): "empty"
        for route in app.destinations for cabin in CABINS
        for w in range(len(WINDOWS)) for kind in kinds}
    state = {"streak": 0}
    calls = 0

    for pass_no in range(1 + max(0, cfg.empty_retry_passes)):
        if pass_no > 0:
            if not pending:
                break
            await sleep(cfg.empty_retry_pause_s)
        for key in sorted(pending):
            route, cabin, window_no, kind = key
            lo, hi = WINDOWS[window_no]
            label = f"{route}/{cabin}/{kind}"
            calls += 1
            try:
                results = await fli_provider.fetch_range_any(
                    route, cabin, today + timedelta(days=lo),
                    today + timedelta(days=hi), stay_days,
                    exclude=exclude, max_stops=max_stops_of[kind])
            except ProviderError as exc:
                log.warning("range scan %s window %d failed: %s",
                            label, window_no + 1, exc)
                pending[key] = str(exc)
                state["streak"] += 1
                if state["streak"] >= BACKOFF_STREAK:
                    await sleep(BACKOFF_SECONDS)
                    state["streak"] = 0
                continue
            if results:
                state["streak"] = 0
                grid = grids[(route, cabin)][kind]
                for dep, ret, price in results:
                    grid[dep] = (ret, price)
                pending.pop(key)
            else:
                pending[key] = "empty"
                state["streak"] += 1
                if state["streak"] >= BACKOFF_STREAK:
                    await sleep(BACKOFF_SECONDS)
                    state["streak"] = 0

    # A still-empty "any" grid means throttling (some <=1-stop fare always
    # exists), so it is an error and makes the scan PARTIAL. A still-empty
    # "nonstop" grid can be genuine (no nonstop service in that cabin, or a
    # window past the bookable horizon): log it, but do not fail the scan —
    # PARTIAL would also stop push alerts from re-arming.
    errors: list[str] = []
    for (route, cabin, window_no, kind), why in sorted(pending.items()):
        text = f"{route}/{cabin}/{kind} window {window_no + 1}: {why}"
        if kind == "nonstop" and why == "empty":
            log.info("range scan %s (no nonstop fares)", text)
        else:
            errors.append(text)

    rows_total = 0
    for route in app.destinations:
        for cabin in CABINS:
            any_grid = grids[(route, cabin)]["any"]
            ns_grid = grids[(route, cabin)].get("nonstop", {})
            captured = db.utcnow_iso()
            out: list[tuple] = []
            for dep in sorted(any_grid.keys() | ns_grid.keys()):
                rec_a, rec_n = any_grid.get(dep), ns_grid.get(dep)
                price, stops = _pick_fare(cfg, rec_n[1] if rec_n else None,
                                          rec_a[1] if rec_a else None)
                ret = (rec_a if rec_a and price == rec_a[1] else rec_n)[0]
                out.append((scan_id, captured, route, cabin, "ANY",
                            "Full-service airline", dep.isoformat(),
                            ret.isoformat(), price, "fli", stops, None,
                            rec_n[1] if rec_n else None,
                            rec_a[1] if rec_a else None))
            rows_total += db.insert_range_quotes_any(conn, out)
            ic, ie = await _label_cheapest_dates(
                conn, app, fli_provider, scan_id, route, cabin)
            calls += ic
            errors += ie

    if not rows_total:
        status = "FAILED"
    elif errors:
        status = "PARTIAL"
    else:
        status = "SUCCESS"
    return {"status": status, "calls": calls, "rows": rows_total,
            "errors": errors}


def _previous_label(conn: sqlite3.Connection, scan_id: int, route: str,
                    cabin: str, dep_str: str, price: int,
                    stops: int | None) -> sqlite3.Row | None:
    """The newest earlier all-airlines label (rows carrying nonstop_price or
    any_price) for this route/cabin/departure date at exactly this price, or
    None. A nonstop-chosen row (stops 0) only reuses a nonstop label; a row
    whose stops are still unknown (NULL) may reuse any label."""
    return conn.execute(
        "SELECT carrier_code, carrier_name, stops, via FROM range_quotes"
        " WHERE scan_id < ? AND route=? AND cabin=? AND departure_date=?"
        " AND price_sgd=? AND carrier_code <> 'ANY'"
        " AND (nonstop_price IS NOT NULL OR any_price IS NOT NULL)"
        " AND (? IS NOT 0 OR stops = 0)"
        " ORDER BY scan_id DESC LIMIT 1",
        (scan_id, route, cabin, dep_str, price, stops)).fetchone()


async def _label_cheapest_dates(conn: sqlite3.Connection, app: AppConfig,
                                fli_provider, scan_id: int, route: str,
                                cabin: str) -> tuple[int, list[str]]:
    """Name the airline for the `identify_cheapest` cheapest dates of this
    route/cabin in this scan, walking dates in chosen-price order (ties:
    earlier date) and stopping after `identify_cheapest` labels OR
    `2 * identify_cheapest` attempts, so one unnameable date does not eat
    the headline. Nonstop-chosen rows are identified with max_stops=0;
    others use the configured `max_stops`. The grid price is passed as the
    identify `target_price` so the named airline matches it; a label whose
    price still drifts >15% only logs a warning. ProviderError is recorded
    like a window error, never fatal. Returns (calls, errors).
    """
    cfg = app.range_scan
    exclude = app.excluded_carriers()
    calls = 0
    errors: list[str] = []
    rows = conn.execute(
        "SELECT departure_date, return_date, price_sgd, stops FROM range_quotes"
        " WHERE scan_id=? AND route=? AND cabin=?"
        " ORDER BY price_sgd, departure_date",
        (scan_id, route, cabin)).fetchall()
    # One row per departure date (the scan writes exactly one); the loop
    # order is chosen-price order, ties: earlier date.
    per_date: dict[str, tuple[str, int, int | None]] = {}
    for row in rows:
        per_date.setdefault(row["departure_date"],
                            (row["return_date"], row["price_sgd"],
                             row["stops"]))
    attempts = labelled = 0
    for dep_str, (ret_str, grid_price, stops) in sorted(
            per_date.items(), key=lambda kv: (kv[1][1], kv[0])):
        if labelled >= cfg.identify_cheapest \
                or attempts >= 2 * cfg.identify_cheapest:
            break
        prev = _previous_label(conn, scan_id, route, cabin, dep_str,
                               grid_price, stops)
        if prev is not None:
            # Same date, same price, same stop class in an earlier
            # all-airlines scan: reuse its label, no search spent (the end
            # of a scan is where Google throttling leaves identify empty).
            db.label_range_quote(conn, scan_id, route, cabin, dep_str,
                                 prev["carrier_code"], prev["carrier_name"],
                                 prev["stops"], prev["via"])
            labelled += 1
            continue
        attempts += 1
        calls += 1
        try:
            info = await fli_provider.identify(
                route, cabin, date.fromisoformat(dep_str),
                date.fromisoformat(ret_str), exclude=exclude,
                max_stops=0 if stops == 0 else cfg.max_stops,
                target_price=grid_price)
        except ProviderError as exc:
            log.warning("range scan identify %s/%s %s failed: %s",
                        route, cabin, dep_str, exc)
            errors.append(f"{route}/{cabin}/identify {dep_str}: {exc}")
            continue
        if not info:
            log.info("range scan identify %s/%s %s: no matching itinerary",
                     route, cabin, dep_str)
            continue
        price = info.get("price")
        if price is not None and grid_price:
            drift = abs(price - grid_price) / grid_price
            if drift > 0.15:
                log.warning("identify %s/%s %s: S$%s vs grid S$%s (>15%%)",
                            route, cabin, dep_str, price, grid_price)
        db.label_range_quote(conn, scan_id, route, cabin, dep_str,
                             info["code"], info["name"],
                             info.get("stops"), info.get("via"))
        labelled += 1
    return calls, errors


async def run_range_scan(
    conn: sqlite3.Connection,
    app: AppConfig,
    fli_provider,
    stay_days: int = 12,
    today: date | None = None,
    sleep=asyncio.sleep,
) -> dict:
    """Scan every configured route/cabin across WINDOWS, per carrier
    (`per_carrier` mode) or across all airlines (`all_airlines` mode).
    Returns {"scan_id", "status", "calls", "rows", "errors"}."""
    today = today or datetime.now(TZ).date()
    scan_id = db.insert_range_scan(conn)

    if app.range_scan.mode == "all_airlines":
        result = await _scan_all_airlines(conn, app, fli_provider, scan_id,
                                          stay_days, today, sleep)
        db.finish_range_scan(
            conn, scan_id, result["status"], result["calls"],
            "; ".join(result["errors"]) or None)
        return {"scan_id": scan_id, **result}

    calls = 0
    rows_total = 0
    errors: list[str] = []
    state = {"streak": 0}  # shared empty-or-failing streak across the scan

    for route in app.destinations:
        for cabin in CABINS:
            codes = app.full_service.get(route) or [app.primary_carrier]
            for code in codes:
                name = _carrier_name(app, code)

                async def fetch(window_no, start, end, _code=code):
                    return await fli_provider.fetch_range(
                        route, cabin, _code, start, end, stay_days)

                def store(results, _code=code, _name=name):
                    captured = db.utcnow_iso()
                    db.insert_range_quotes(conn, [
                        (scan_id, captured, route, cabin, _code, _name,
                         dep.isoformat(), ret.isoformat(), price, "fli")
                        for dep, ret, price in results
                    ])

                c, r, e = await _walk_windows(
                    fetch, f"{route}/{cabin}/{code}", today, sleep, state,
                    store)
                calls += c
                rows_total += r
                errors += e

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