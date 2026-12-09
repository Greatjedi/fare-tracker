"""M1: schema, WAL, threshold seeding, run helpers."""
import sqlite3
from pathlib import Path
from pathlib import Path

import pytest

from app import db
from app.config import load_config, seed_rows

TABLES = {"poll_runs", "fare_snapshots", "threshold_config", "alert_history"}


@pytest.fixture()
def conn(tmp_path):
    c = db.get_connection(tmp_path / "fares.db")
    app = load_config("tests/fixtures/config_3city.yaml")
    db.init_db(c, seed_rows(app))
    yield c
    c.close()


def test_tables_and_wal(conn):
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"


def test_threshold_seed_six_rows(conn):
    rows = conn.execute(
        "SELECT route, cabin, target_price_sgd, min_drop_sgd"
        " FROM threshold_config ORDER BY route, cabin").fetchall()
    assert len(rows) == 6
    by = {(r["route"], r["cabin"]): r for r in rows}
    assert by[("HKG", "ECONOMY")]["target_price_sgd"] == 400
    assert by[("HKG", "BUSINESS")]["target_price_sgd"] == 2200
    assert by[("PVG", "ECONOMY")]["target_price_sgd"] == 450
    assert by[("PVG", "BUSINESS")]["target_price_sgd"] == 3200
    assert by[("TYO", "ECONOMY")]["target_price_sgd"] == 750
    assert by[("TYO", "BUSINESS")]["target_price_sgd"] == 3000
    assert all(r["min_drop_sgd"] == 50 for r in rows
               if r["cabin"] == "BUSINESS")
    assert all(r["min_drop_sgd"] == 15 for r in rows
               if r["cabin"] == "ECONOMY")


def test_seed_never_overwrites_user_values(conn):
    conn.execute("UPDATE threshold_config SET target_price_sgd=111"
                 " WHERE route='HKG' AND cabin='ECONOMY'")
    conn.commit()
    app = load_config("tests/fixtures/config_3city.yaml")
    db.init_db(conn, seed_rows(app))  # re-seed on "first run" of next boot
    row = conn.execute("SELECT target_price_sgd FROM threshold_config"
                       " WHERE route='HKG' AND cabin='ECONOMY'").fetchone()
    assert row[0] == 111


def test_poll_run_lifecycle(conn):
    rid = db.insert_poll_run(conn)
    assert conn.execute("SELECT status FROM poll_runs WHERE id=?",
                        (rid,)).fetchone()[0] == "RUNNING"
    db.finish_poll_run(conn, rid, "SUCCESS", queries_executed=6,
                       alerts_triggered=1)
    row = conn.execute("SELECT * FROM poll_runs WHERE id=?", (rid,)).fetchone()
    assert row["status"] == "SUCCESS"
    assert row["queries_executed"] == 6
    assert row["completed_at"]
    assert db.last_completed_poll(conn)["id"] == rid


def test_snapshot_roundtrip(conn):
    rid = db.insert_poll_run(conn)
    rows = [(rid, "2027-01-01T00:00:00Z", "HKG", "SIN", "HKG", "TR",
             "Scoot", 0, "ECONOMY", "2027-01-13", "2027-01-25", 12, 0,
             138, "Nonstop", 362, 80, 0, None, "mock")]
    assert db.insert_snapshots(conn, rows) == 1
    snap = conn.execute("SELECT * FROM fare_snapshots").fetchone()
    assert snap["bag_addon_sgd"] == 80
    assert snap["bag_fee_verified"] == 0
    assert db.run_min_prices(conn, rid)[("HKG", "ECONOMY", "mock")] == 442


def test_upsert_thresholds(conn):
    db.upsert_thresholds(conn, "HKG", "ECONOMY", target_price_sgd=350)
    th = db.get_thresholds(conn)
    assert th[("HKG", "ECONOMY")]["target_price_sgd"] == 350
    assert th[("HKG", "ECONOMY")]["min_drop_sgd"] == 15  # untouched


def test_init_db_upgrades_existing_db(tmp_path):
    """A pre-range-scan DB gains the new tables on init_db, old data kept."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE poll_runs (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " started_at TEXT NOT NULL, completed_at TEXT, status TEXT NOT NULL,"
        " queries_executed INTEGER DEFAULT 0, alerts_triggered INTEGER DEFAULT 0,"
        " error_message TEXT)")
    conn.execute("INSERT INTO poll_runs (started_at, status)"
                 " VALUES ('2026-01-01T00:00:00Z', 'SUCCESS')")
    conn.commit()
    conn.close()

    conn = db.get_connection(path)
    db.init_db(conn)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"range_scans", "range_quotes"} <= names
    idx = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_range_quotes_lookup" in idx
    row = conn.execute("SELECT status FROM poll_runs").fetchone()
    assert row["status"] == "SUCCESS"  # old data survived the upgrade
    conn.close()


def test_range_scan_helpers(conn):
    scan_id = db.insert_range_scan(conn)
    assert conn.execute("SELECT status FROM range_scans WHERE id=?",
                        (scan_id,)).fetchone()[0] == "RUNNING"
    n = db.insert_range_quotes(conn, [
        (scan_id, "2027-01-01T00:00:00Z", "HKG", "ECONOMY", "CX",
         "Cathay Pacific", "2027-06-14", "2027-06-26", 342, "fli"),
    ])
    assert n == 1
    db.finish_range_scan(conn, scan_id, "SUCCESS", calls=10)
    scan = conn.execute("SELECT * FROM range_scans WHERE id=?",
                        (scan_id,)).fetchone()
    assert (scan["status"], scan["calls"], scan["completed_at"]) == (
        "SUCCESS", 10, scan["completed_at"])
    assert scan["completed_at"]


def test_run_min_prices_ignores_market_curve_rows(conn):
    """Market-curve rows (MKT) must not become the promo-drop baseline."""
    rid = db.insert_poll_run(conn)
    rows = [
        (rid, "2027-01-01T00:00:00Z", "HKG", "SIN", "HKG", "MKT",
         "Market lowest", 0, "ECONOMY", "2027-01-13", "2027-01-25", 12, 0,
         108, "Nonstop", 300, 0, 0, None, "mock"),
        (rid, "2027-01-01T00:00:00Z", "HKG", "SIN", "HKG", "CX",
         "Cathay", 1, "ECONOMY", "2027-01-13", "2027-01-25", 12, 0,
         108, "Nonstop", 520, 0, 0, None, "mock"),
    ]
    db.insert_snapshots(conn, rows)
    assert db.run_min_prices(conn, rid)[("HKG", "ECONOMY", "mock")] == 520
