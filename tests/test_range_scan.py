"""Whole-range scan (offline): windows, storage, PARTIAL/FAILED, back-off."""
import asyncio
from datetime import date, timedelta

import pytest

from app import db
from app.config import load_config, seed_rows
from app.providers.base import ProviderUnavailable
from app.services.range_scan import BACKOFF_SECONDS, WINDOWS, run_range_scan

TODAY = date(2026, 12, 8)


@pytest.fixture()
def conn(tmp_path):
    c = db.get_connection(tmp_path / "t.db")
    db.init_db(c, seed_rows(load_config("tests/fixtures/config_3city.yaml")))
    yield c
    c.close()


def _one_route_config():
    """HKG only, one carrier, one cabin-relevant config: 1 x 2 x 1 x 5 calls."""
    return load_config("tests/fixtures/config_3city.yaml").model_copy(update={
        "destinations": {"HKG": ["HKG"]},
        "full_service": {"HKG": ["CX"]},
    })


class _FakeFli:
    """Records every fetch_range call; canned behaviour per window index."""

    def __init__(self, results=None, fail_windows=()):
        # results: {(cabin, window_no): [(dep, ret, price), ...]}
        self.calls = []          # (route, cabin, code, start, end, stay)
        self.results = results or {}
        self.fail_windows = set(fail_windows)

    async def fetch_range(self, route, cabin, code, start, end, stay_days):
        self.calls.append((route, cabin, code, start, end, stay_days))
        window_no = len([c for c in self.calls
                         if c[0] == route and c[1] == cabin and c[2] == code])
        if (cabin, window_no) in self.fail_windows:
            raise ProviderUnavailable("boom")
        return list(self.results.get((cabin, window_no), []))


def _run(coro):
    return asyncio.run(coro)


def _sleeper():
    pauses = []

    async def _sleep(seconds):
        pauses.append(seconds)
    return _sleep, pauses


def test_windows_are_five_60_day_spans_from_today(conn):
    fake = _FakeFli()
    result = _run(run_range_scan(conn, _one_route_config(), fake,
                                 today=TODAY, sleep=_sleeper()[0]))
    assert result["calls"] == 10  # 2 cabins x 5 windows
    seen = sorted({(c[3], c[4]) for c in fake.calls})
    expected = sorted({(TODAY + timedelta(days=lo), TODAY + timedelta(days=hi))
                       for lo, hi in WINDOWS})
    assert seen == expected
    assert seen[0] == (TODAY + timedelta(days=1), TODAY + timedelta(days=60))
    assert seen[-1] == (TODAY + timedelta(days=241), TODAY + timedelta(days=300))
    # one call per route/cabin/code/window with the configured stay
    assert all(c[0] == "HKG" and c[2] == "CX" for c in fake.calls)
    assert {c[1] for c in fake.calls} == {"ECONOMY", "BUSINESS"}


def test_rows_stored_with_carrier_name_and_provider(conn):
    dep, ret = TODAY + timedelta(days=10), TODAY + timedelta(days=22)
    fake = _FakeFli(results={
        ("ECONOMY", 1): [(dep, ret, 342), (dep, ret + timedelta(days=2), 400)],
        ("BUSINESS", 3): [(dep, ret, 3100)],
    })
    result = _run(run_range_scan(conn, _one_route_config(), fake,
                                 today=TODAY, sleep=_sleeper()[0]))
    assert result["status"] == "SUCCESS"
    assert result["rows"] == 3 and result["calls"] == 10
    assert result["errors"] == []
    rows = conn.execute("SELECT * FROM range_quotes ORDER BY id").fetchall()
    assert len(rows) == 3
    assert all(r["carrier_code"] == "CX" for r in rows)
    assert all(r["carrier_name"] == "Cathay Pacific" for r in rows)
    assert all(r["provider"] == "fli" for r in rows)
    assert all(r["scan_id"] == result["scan_id"] for r in rows)
    assert {r["cabin"] for r in rows} == {"ECONOMY", "BUSINESS"}
    prices = sorted(r["price_sgd"] for r in rows)
    assert prices == [342, 400, 3100]
    scan = conn.execute("SELECT * FROM range_scans WHERE id=?",
                        (result["scan_id"],)).fetchone()
    assert scan["status"] == "SUCCESS" and scan["calls"] == 10
    assert scan["completed_at"]


def test_empty_windows_are_not_errors(conn):
    fake = _FakeFli()  # everything empty
    result = _run(run_range_scan(conn, _one_route_config(), fake,
                                 today=TODAY, sleep=_sleeper()[0]))
    assert result["errors"] == []
    assert result["rows"] == 0
    assert result["status"] == "FAILED"  # no rows at all


def test_failing_call_makes_partial_with_error_text(conn):
    dep, ret = TODAY + timedelta(days=10), TODAY + timedelta(days=22)
    fake = _FakeFli(results={("ECONOMY", 1): [(dep, ret, 342)]},
                    fail_windows={("ECONOMY", 3)})
    result = _run(run_range_scan(conn, _one_route_config(), fake,
                                 today=TODAY, sleep=_sleeper()[0]))
    assert result["status"] == "PARTIAL"
    assert len(result["errors"]) == 1
    assert result["errors"][0] == "HKG/ECONOMY/CX window 3: boom"
    assert result["rows"] == 1


def test_backoff_after_three_consecutive_empties(conn):
    sleep, pauses = _sleeper()
    fake = _FakeFli()  # 2 cabins x 5 windows, all empty
    result = _run(run_range_scan(conn, _one_route_config(), fake,
                                 today=TODAY, sleep=sleep))
    # 10 empties form streaks of 3+3+3(+1): three 120 s pauses, one per
    # completed streak, and the streak resets after each.
    assert pauses == [BACKOFF_SECONDS] * 3
    assert result["status"] == "FAILED"


def test_backoff_not_triggered_by_successes(conn):
    dep, ret = TODAY + timedelta(days=10), TODAY + timedelta(days=22)
    sleep, pauses = _sleeper()
    fake = _FakeFli(results={(cabin, w): [(dep, ret, 300)]
                             for cabin in ("ECONOMY", "BUSINESS")
                             for w in range(1, 6)})
    _run(run_range_scan(conn, _one_route_config(), fake, today=TODAY,
                        sleep=sleep))
    assert pauses == []  # every call returned rows


def test_all_calls_failing_is_failed(conn):
    fake = _FakeFli(fail_windows={(c, w) for c in ("ECONOMY", "BUSINESS")
                                  for w in range(1, 6)})
    result = _run(run_range_scan(conn, _one_route_config(), fake,
                                 today=TODAY, sleep=_sleeper()[0]))
    assert result["status"] == "FAILED"
    assert result["rows"] == 0
    assert len(result["errors"]) == 10
    assert "HKG/BUSINESS/CX window 5: boom" in result["errors"]


def test_unknown_carrier_falls_back_to_code_as_name(conn):
    cfg = load_config("tests/fixtures/config_3city.yaml").model_copy(update={
        "destinations": {"HKG": ["HKG"]},
        "full_service": {"HKG": ["XX"]},  # not in config carriers
    })
    dep, ret = TODAY + timedelta(days=10), TODAY + timedelta(days=22)
    fake = _FakeFli(results={("ECONOMY", 1): [(dep, ret, 300)]})
    result = _run(run_range_scan(conn, cfg, fake, today=TODAY,
                                 sleep=_sleeper()[0]))
    row = conn.execute("SELECT carrier_name FROM range_quotes").fetchone()
    assert row["carrier_name"] == "XX"
    assert result["rows"] == 1


def test_primary_carrier_when_route_missing_from_full_service(conn):
    cfg = load_config("tests/fixtures/config_3city.yaml").model_copy(update={
        "destinations": {"HKG": ["HKG"]}, "full_service": {},
    })
    fake = _FakeFli()
    _run(run_range_scan(conn, cfg, fake, today=TODAY, sleep=_sleeper()[0]))
    assert {c[2] for c in fake.calls} == {"CX"}  # primary carrier

def test_cli_scan_range_creates_tables_on_old_db(tmp_path, monkeypatch, capsys):
    """The CLI runs before the service restarts, so it must create the
    range_* tables itself (live crash 2026-12-08: no such table)."""
    import json as _json
    import sqlite3 as _sqlite3
    from app import cli

    db_path = tmp_path / "old.db"
    old = _sqlite3.connect(db_path)
    old.execute("CREATE TABLE poll_runs (id INTEGER PRIMARY KEY)")
    old.commit()
    old.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))

    class _Empty:
        async def fetch_range(self, *a, **k):
            return []

    monkeypatch.setattr(cli, "build_provider", lambda *a, **k: _Empty())
    import app.services.range_scan as rs
    monkeypatch.setattr(rs, "BACKOFF_SECONDS", 0)
    cli.main(["scan-range"])
    out = _json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "FAILED" and out["rows"] == 0
    conn = _sqlite3.connect(db_path)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"range_scans", "range_quotes"} <= names
