"""SQLite connection, schema init and query helpers (spec §5 + amendments).

Every helper takes an explicit connection. WAL mode, foreign keys on.
API keys never touch this file.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_PATH_DEFAULT = Path("data/fares.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS poll_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    queries_executed INTEGER DEFAULT 0,
    alerts_triggered INTEGER DEFAULT 0,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS fare_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    poll_run_id INTEGER NOT NULL REFERENCES poll_runs(id),
    captured_at TEXT NOT NULL,
    route TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'SIN',
    destination TEXT NOT NULL,
    carrier_code TEXT NOT NULL,
    carrier_name TEXT NOT NULL,
    is_full_service INTEGER NOT NULL,
    cabin TEXT NOT NULL,
    departure_date TEXT NOT NULL,
    return_date TEXT NOT NULL,
    stay_days INTEGER NOT NULL,
    stops INTEGER NOT NULL,
    duration_minutes INTEGER NOT NULL,
    layover_summary TEXT,
    price_sgd INTEGER NOT NULL,
    bag_addon_sgd INTEGER NOT NULL DEFAULT 0,
    bag_fee_verified INTEGER NOT NULL DEFAULT 0,
    booking_url TEXT,
    provider TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snapshots_lookup
    ON fare_snapshots(route, cabin, carrier_code, departure_date, captured_at);

CREATE TABLE IF NOT EXISTS threshold_config (
    route TEXT NOT NULL,
    cabin TEXT NOT NULL,
    target_price_sgd INTEGER NOT NULL,
    min_drop_sgd INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (route, cabin)
);

CREATE TABLE IF NOT EXISTS alert_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    triggered_at TEXT NOT NULL,
    route TEXT NOT NULL,
    cabin TEXT NOT NULL,
    carrier_code TEXT NOT NULL,
    departure_date TEXT NOT NULL,
    return_date TEXT NOT NULL,
    prev_price_sgd INTEGER,
    new_price_sgd INTEGER NOT NULL,
    delta_sgd INTEGER,
    reason TEXT NOT NULL,
    basis TEXT NOT NULL DEFAULT 'BARE',
    competitor_summary TEXT,
    dedupe_key TEXT NOT NULL,
    delivered_channels TEXT
);

CREATE INDEX IF NOT EXISTS idx_alerts_dedupe
    ON alert_history(dedupe_key, triggered_at);

CREATE TABLE IF NOT EXISTS range_scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS range_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id INTEGER NOT NULL REFERENCES range_scans(id),
    captured_at TEXT NOT NULL,
    route TEXT NOT NULL,
    cabin TEXT NOT NULL,
    carrier_code TEXT NOT NULL,
    carrier_name TEXT NOT NULL,
    departure_date TEXT NOT NULL,
    return_date TEXT NOT NULL,
    price_sgd INTEGER NOT NULL,
    provider TEXT NOT NULL,
    stops INTEGER,
    via TEXT,
    nonstop_price INTEGER,
    any_price INTEGER
);

CREATE INDEX IF NOT EXISTS idx_range_quotes_lookup
    ON range_quotes(route, cabin, scan_id);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    tests_today INTEGER NOT NULL DEFAULT 0,
    tests_day TEXT
);

CREATE TABLE IF NOT EXISTS push_alerts (
    sub_id INTEGER NOT NULL REFERENCES push_subscriptions(id)
        ON DELETE CASCADE,
    route TEXT NOT NULL,
    cabin TEXT NOT NULL,
    target_sgd INTEGER NOT NULL,
    last_sent_price INTEGER,
    last_sent_provider TEXT,
    last_sent_departure TEXT,
    last_sent_at TEXT,
    PRIMARY KEY (sub_id, route, cabin)
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_connection(db_path: Path = DB_PATH_DEFAULT) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: the connection is request-scoped and closed in the
    # dependency teardown, which FastAPI may run on a different threadpool worker
    # than the one that created it (sync endpoint + generator dependency).
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection, seed_thresholds: list[tuple] | None = None) -> None:
    conn.executescript(SCHEMA)
    _migrate_range_quotes(conn)
    if seed_thresholds:
        for route, cabin, target, min_drop in seed_thresholds:
            conn.execute(
                "INSERT OR IGNORE INTO threshold_config"
                " (route, cabin, target_price_sgd, min_drop_sgd, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (route, cabin, target, min_drop, utcnow_iso()),
            )
    conn.commit()


def _migrate_range_quotes(conn: sqlite3.Connection) -> None:
    """Add the FT-J8 stops/via/nonstop_price/any_price columns to
    range_quotes when missing (old databases); idempotent, so init_db may
    run any number of times."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(range_quotes)")}
    for col, decl in (("stops", "INTEGER"), ("via", "TEXT"),
                      ("nonstop_price", "INTEGER"), ("any_price", "INTEGER")):
        if col not in cols:
            conn.execute(f"ALTER TABLE range_quotes ADD COLUMN {col} {decl}")


# ---------------------------------------------------------------- helpers --

def insert_poll_run(conn: sqlite3.Connection, started_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO poll_runs (started_at, status) VALUES (?, 'RUNNING')",
        (started_at or utcnow_iso(),),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_poll_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    queries_executed: int = 0,
    alerts_triggered: int = 0,
    error_message: str | None = None,
) -> None:
    conn.execute(
        "UPDATE poll_runs SET completed_at=?, status=?, queries_executed=?,"
        " alerts_triggered=?, error_message=? WHERE id=?",
        (utcnow_iso(), status, queries_executed, alerts_triggered, error_message, run_id),
    )
    conn.commit()


def insert_snapshots(conn: sqlite3.Connection, rows: list[tuple]) -> int:
    """rows: one tuple per snapshot, column order matching fare_snapshots."""
    conn.executemany(
        "INSERT INTO fare_snapshots (poll_run_id, captured_at, route, origin,"
        " destination, carrier_code, carrier_name, is_full_service, cabin,"
        " departure_date, return_date, stay_days, stops, duration_minutes,"
        " layover_summary, price_sgd, bag_addon_sgd, bag_fee_verified,"
        " booking_url, provider) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return len(rows)


# ------------------------------------------------------ range-scan helpers

def insert_range_scan(conn: sqlite3.Connection, started_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO range_scans (started_at, status) VALUES (?, 'RUNNING')",
        (started_at or utcnow_iso(),),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_range_scan(
    conn: sqlite3.Connection,
    scan_id: int,
    status: str,
    calls: int = 0,
    error_message: str | None = None,
) -> None:
    conn.execute(
        "UPDATE range_scans SET completed_at=?, status=?, calls=?,"
        " error_message=? WHERE id=?",
        (utcnow_iso(), status, calls, error_message, scan_id),
    )
    conn.commit()


def insert_range_quotes(conn: sqlite3.Connection, rows: list[tuple]) -> int:
    """rows: one tuple per quote, column order matching range_quotes."""
    conn.executemany(
        "INSERT INTO range_quotes (scan_id, captured_at, route, cabin,"
        " carrier_code, carrier_name, departure_date, return_date,"
        " price_sgd, provider) VALUES (?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    return len(rows)


def insert_range_quotes_any(conn: sqlite3.Connection, rows: list[tuple]) -> int:
    """All-airlines scan rows (FT-J8): the 10 insert_range_quotes fields
    plus optional stops, via, nonstop_price and any_price — 12-tuples
    (Run A shape, stops/via) or 14-tuples (Run C adds the two grid
    prices)."""
    if not rows:
        return 0
    cols = ["scan_id", "captured_at", "route", "cabin", "carrier_code",
            "carrier_name", "departure_date", "return_date", "price_sgd",
            "provider", "stops", "via"]
    width = len(rows[0])
    if width == 14:
        cols += ["nonstop_price", "any_price"]
    elif width != 12:
        raise ValueError(f"range quote tuple must be 12 or 14 long, got {width}")
    conn.executemany(
        "INSERT INTO range_quotes (" + ",".join(cols) + ")"
        " VALUES (" + ",".join("?" * len(cols)) + ")", rows)
    conn.commit()
    return len(rows)


def label_range_quote(
        conn: sqlite3.Connection, scan_id: int, route: str, cabin: str,
        departure_date: str, code: str, name: str,
        stops: int | None, via: str | None) -> int:
    """Stamp the identified airline onto every row of scan/route/cabin/
    departure_date. Never touches price_sgd — the grid price is the
    truth. Returns the number of rows updated."""
    cur = conn.execute(
        "UPDATE range_quotes SET carrier_code=?, carrier_name=?,"
        " stops=?, via=? WHERE scan_id=? AND route=? AND cabin=?"
        " AND departure_date=?",
        (code, name, stops, via, scan_id, route, cabin, departure_date),
    )
    conn.commit()
    return cur.rowcount


def range_scan_with_rows(
        conn: sqlite3.Connection, route: str, cabin: str) -> int | None:
    """Newest range scan that has rows for route+cabin (any status), or None."""
    row = conn.execute(
        "SELECT scan_id FROM range_quotes WHERE route=? AND cabin=?"
        " ORDER BY scan_id DESC LIMIT 1", (route, cabin)).fetchone()
    return None if row is None else int(row["scan_id"])


def range_by_date(
        conn: sqlite3.Connection, route: str, cabin: str,
        scan_id: int) -> list[sqlite3.Row]:
    """One row per departure date in a scan: the cheapest row across carriers
    (ties: lowest carrier code), sorted by departure date."""
    return conn.execute(
        "SELECT rq.departure_date, rq.return_date, rq.carrier_code,"
        " rq.carrier_name, rq.price_sgd FROM range_quotes rq"
        " WHERE rq.scan_id=? AND rq.route=? AND rq.cabin=?"
        " AND rq.id = (SELECT r2.id FROM range_quotes r2"
        "   WHERE r2.scan_id=rq.scan_id AND r2.route=rq.route"
        "   AND r2.cabin=rq.cabin AND r2.departure_date=rq.departure_date"
        "   ORDER BY r2.price_sgd, r2.carrier_code, r2.id LIMIT 1)"
        " ORDER BY rq.departure_date",
        (scan_id, route, cabin)).fetchall()


def range_scans_with_rows(
        conn: sqlite3.Connection, route: str, cabin: str,
        limit: int) -> list[sqlite3.Row]:
    """The last `limit` SUCCESS/PARTIAL scans that have rows for route+cabin,
    newest first."""
    return conn.execute(
        "SELECT rs.* FROM range_scans rs WHERE rs.status"
        " IN ('SUCCESS','PARTIAL')"
        " AND EXISTS (SELECT 1 FROM range_quotes rq"
        "   WHERE rq.scan_id=rs.id AND rq.route=? AND rq.cabin=?)"
        " ORDER BY rs.id DESC LIMIT ?", (route, cabin, limit)).fetchall()


# ------------------------------------------------------ push-alert helpers

def push_subscription_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM push_subscriptions").fetchone()[0])


def push_subscription_by_endpoint(
        conn: sqlite3.Connection, endpoint: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM push_subscriptions WHERE endpoint=?",
        (endpoint,)).fetchone()


def push_alerts_for_sub(conn: sqlite3.Connection,
                        sub_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM push_alerts WHERE sub_id=? ORDER BY route, cabin",
        (sub_id,)).fetchall()


def get_thresholds(conn: sqlite3.Connection) -> dict[tuple[str, str], dict]:
    rows = conn.execute("SELECT * FROM threshold_config").fetchall()
    return {
        (r["route"], r["cabin"]):
            {"target_price_sgd": r["target_price_sgd"], "min_drop_sgd": r["min_drop_sgd"]}
        for r in rows
    }


def upsert_thresholds(
    conn: sqlite3.Connection, route: str, cabin: str,
    target_price_sgd: int | None = None, min_drop_sgd: int | None = None,
) -> None:
    cur = conn.execute(
        "SELECT target_price_sgd, min_drop_sgd FROM threshold_config"
        " WHERE route=? AND cabin=?", (route, cabin))
    row = cur.fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO threshold_config (route, cabin, target_price_sgd,"
            " min_drop_sgd, updated_at) VALUES (?,?,?,?,?)",
            (route, cabin, target_price_sgd, min_drop_sgd, utcnow_iso()))
    else:
        conn.execute(
            "UPDATE threshold_config SET"
            " target_price_sgd=COALESCE(?, target_price_sgd),"
            " min_drop_sgd=COALESCE(?, min_drop_sgd),"
            " updated_at=? WHERE route=? AND cabin=?",
            (target_price_sgd, min_drop_sgd, utcnow_iso(), route, cabin))
    conn.commit()


def recent_alerts(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM alert_history ORDER BY triggered_at DESC, id DESC LIMIT ?",
        (limit,)).fetchall()


def find_recent_alert(
    conn: sqlite3.Connection, dedupe_key: str, since: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM alert_history WHERE dedupe_key=? AND triggered_at>=?"
        " ORDER BY triggered_at DESC, id DESC LIMIT 1",
        (dedupe_key, since)).fetchone()


def last_completed_poll(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM poll_runs WHERE status IN ('SUCCESS','PARTIAL')"
        " ORDER BY completed_at DESC, id DESC LIMIT 1").fetchone()


def last_poll_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The most recent run whatever its status.

    `last_completed_poll` deliberately skips FAILED runs (it answers "when did
    we last get data"), so a health check built on it reports `ok` while the
    poller is failing every cycle. Health must look at this one instead.
    """
    return conn.execute(
        "SELECT * FROM poll_runs ORDER BY id DESC LIMIT 1").fetchone()


def prior_snapshot_price(
    conn: sqlite3.Connection, run_id: int | None, route: str, cabin: str,
    carrier: str, dep: str, ret: str, provider: str | None = None,
) -> int | None:
    if run_id is None:
        return None
    sql = ("SELECT price_sgd FROM fare_snapshots WHERE poll_run_id=? AND route=?"
           " AND cabin=? AND carrier_code=? AND departure_date=? AND return_date=?")
    params: list = [run_id, route, cabin, carrier, dep, ret]
    if provider is not None:
        # Never compare across providers: a 403-fallback switch changes the
        # price basis, and the delta would be provider noise, not a fare move.
        sql += " AND provider=?"
        params.append(provider)
    row = conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone()
    return None if row is None else int(row["price_sgd"])


def run_min_prices(
        conn: sqlite3.Connection, run_id: int,
) -> dict[tuple[str, str, str], int]:
    """Lowest real-carrier snapshot price per (route, cabin, provider).

    Market-curve rows (carrier_code 'MKT', written by the calendar probe) are
    excluded: they are the market minimum across all carriers, so including
    them would compare the previous market floor against the current cheapest
    targeted carrier quote and suppress every promo-drop alert.

    Keyed by provider as well: a promo drop is only meaningful against the
    same provider's previous low. A skiplagged 1000 vs a fli 800 is a price
    BASIS change, not a S$200 drop, and must not fire.
    """
    rows = conn.execute(
        "SELECT route, cabin, provider, MIN(price_sgd + bag_addon_sgd) AS low"
        " FROM fare_snapshots WHERE poll_run_id=? AND carrier_code<>'MKT'"
        " GROUP BY route, cabin, provider",
        (run_id,)).fetchall()
    return {(r["route"], r["cabin"], r["provider"]): r["low"] for r in rows}


def set_alert_channels(
    conn: sqlite3.Connection, triggered_at: str, dedupe_key: str,
    channels: list[str],
) -> None:
    conn.execute(
        "UPDATE alert_history SET delivered_channels=? WHERE triggered_at=?"
        " AND dedupe_key=?",
        (json.dumps(channels), triggered_at, dedupe_key))
    conn.commit()


# ------------------------------------------------- Build B API helpers --

def has_snapshots(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM fare_snapshots LIMIT 1").fetchone() is not None


def trend_points(
        conn: sqlite3.Connection, route: str, cabin: str,
        primary_carrier: str) -> list[tuple]:
    """Per departure date: (date, primary_bare|None, market_bare, market_eff).

    market_* span every carrier including the 'MKT' calendar curve;
    market_eff includes the bag add-on (bare does not).
    """
    rows = conn.execute(
        "SELECT departure_date,"
        " MIN(CASE WHEN carrier_code=? THEN price_sgd END) AS primary_bare,"
        " MIN(price_sgd) AS market_bare,"
        " MIN(price_sgd + bag_addon_sgd) AS market_effective"
        " FROM fare_snapshots WHERE route=? AND cabin=?"
        " GROUP BY departure_date ORDER BY departure_date",
        (primary_carrier, route, cabin)).fetchall()
    return [(r["departure_date"], r["primary_bare"], r["market_bare"],
             r["market_effective"]) for r in rows]


def carrier_pairs(conn: sqlite3.Connection,
                  routes: list[str]) -> list[tuple[str, str]]:
    """Distinct real carriers (the 'MKT' curve excluded) per route."""
    out: list[tuple[str, str]] = []
    for route in routes:
        rows = conn.execute(
            "SELECT DISTINCT carrier_code FROM fare_snapshots"
            " WHERE route=? AND carrier_code<>'MKT' ORDER BY carrier_code",
            (route,)).fetchall()
        out.extend((route, r["carrier_code"]) for r in rows)
    return out


def carrier_benchmark(conn: sqlite3.Connection, route: str,
                      carrier: str) -> dict:
    """Economy month buckets, business min, latest real-carrier row."""
    buckets = conn.execute(
        "SELECT substr(departure_date, 1, 7) AS month, MIN(price_sgd) AS low"
        " FROM fare_snapshots WHERE route=? AND carrier_code=?"
        " AND cabin='ECONOMY' GROUP BY month ORDER BY month",
        (route, carrier)).fetchall()
    biz = conn.execute(
        "SELECT MIN(price_sgd) AS low FROM fare_snapshots"
        " WHERE route=? AND carrier_code=? AND cabin='BUSINESS'",
        (route, carrier)).fetchone()
    latest = None
    for cabin in ("ECONOMY", "BUSINESS"):
        latest = conn.execute(
            "SELECT * FROM fare_snapshots WHERE route=? AND carrier_code=?"
            " AND cabin=? ORDER BY captured_at DESC, id DESC LIMIT 1",
            (route, carrier, cabin)).fetchone()
        if latest is not None:
            break
    return {
        "eco_buckets": [(r["month"], r["low"]) for r in buckets],
        "biz_min": None if biz["low"] is None else int(biz["low"]),
        "latest": latest,
    }


def run_primary_lowest(conn: sqlite3.Connection, run_id: int,
                       carrier: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT route, cabin, departure_date, MIN(price_sgd) AS low"
        " FROM fare_snapshots WHERE poll_run_id=? AND carrier_code=?"
        " GROUP BY route, cabin, departure_date ORDER BY route, cabin",
        (run_id, carrier)).fetchall()


def run_economy_rows(conn: sqlite3.Connection, run_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM fare_snapshots WHERE poll_run_id=? AND cabin='ECONOMY'"
        " AND carrier_code<>'MKT'", (run_id,)).fetchall()


def insert_alert(conn: sqlite3.Connection, alert: dict) -> int:
    cur = conn.execute(
        "INSERT INTO alert_history (triggered_at, route, cabin, carrier_code,"
        " departure_date, return_date, prev_price_sgd, new_price_sgd,"
        " delta_sgd, reason, basis, competitor_summary, dedupe_key,"
        " delivered_channels) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (alert["triggered_at"], alert["route"], alert["cabin"],
         alert["carrier_code"], alert["departure_date"], alert["return_date"],
         alert["prev_price_sgd"], alert["new_price_sgd"], alert["delta_sgd"],
         alert["reason"], alert.get("basis", "BARE"),
         alert.get("competitor_summary"), alert["dedupe_key"],
         json.dumps(alert.get("delivered_channels", []))),
    )
    conn.commit()
    return int(cur.lastrowid)
