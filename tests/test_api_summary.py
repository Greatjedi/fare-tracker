"""GET /api/summary — verdicts, staleness, week notes, rivals, low30."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import deps
from app.api.summary import _best_ahead, _public_ahead
from app.config import Settings, load_config, seed_rows
from app.main import app

CONFIG = "tests/fixtures/config_3city.yaml"
DEP, RET = "2027-01-13", "2027-01-25"


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "fares.db"
    settings = Settings(database_path=db_path)
    config = load_config(CONFIG)
    conn = db.get_connection(db_path)
    db.init_db(conn, seed_rows(config))
    conn.close()
    app.state.config = config
    app.state.test_db_path = db_path
    app.dependency_overrides[deps.get_settings] = lambda: settings
    yield TestClient(app)
    app.dependency_overrides.clear()


def _conn(client) -> "object":
    return db.get_connection(app.state.test_db_path)


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _run(conn, completed_at: datetime, status: str = "SUCCESS") -> int:
    run = db.insert_poll_run(conn, started_at=_ts(completed_at - timedelta(minutes=5)))
    db.finish_poll_run(conn, run, status)
    conn.execute("UPDATE poll_runs SET completed_at=? WHERE id=?",
                 (_ts(completed_at), run))
    conn.commit()
    return run


def _snap(conn, run, captured_at: datetime, route, cabin, carrier, name,
          price, bag=0, verified=0, provider="mock",
          dep=DEP, ret=RET, fsc=1):
    db.insert_snapshots(conn, [(
        run, _ts(captured_at), route, "SIN", route, carrier, name,
        fsc, cabin, dep, ret, 12, 0, 120, "Nonstop", price, bag, verified,
        None, provider)])


def _body(client):
    r = client.get("/api/summary")
    assert r.status_code == 200
    return r.json()


def _entry(body, cabin, route):
    return next(e for e in body["cabins"][cabin] if e["route"] == route)


# ---- tests below ----

def test_summary_empty_db_503(client):
    r = client.get("/api/summary")
    assert r.status_code == 503
    assert r.json() == {"detail": "no data yet"}


def test_summary_verdicts_book_wait_nodata(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now - timedelta(hours=1))
    _snap(conn, run, now - timedelta(hours=1), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 350)          # <= 400 target -> BOOK
    _snap(conn, run, now - timedelta(hours=1), "PVG", "ECONOMY", "CX",
          "Cathay Pacific", 500)          # > 450 target -> WAIT
    conn.close()
    body = _body(client)
    hkg = _entry(body, "ECONOMY", "HKG")
    assert (hkg["price"], hkg["target"], hkg["verdict"]) == (350, 400, "BOOK")
    pvg = _entry(body, "ECONOMY", "PVG")
    assert (pvg["price"], pvg["target"], pvg["verdict"]) == (500, 450, "WAIT")
    # TYO economy has no CX row in this run at all -> NO_DATA
    tyo = _entry(body, "ECONOMY", "TYO")
    assert tyo["price"] is None and tyo["verdict"] == "NO_DATA"
    assert tyo["note"] == "No full-service fare in the last check."
    assert tyo["carrier"] is None
    assert tyo["low30"] is None and tyo["rival"] is None


def test_summary_failed_run_falls_back_and_stale(client):
    conn = _conn(client)
    now = _now()
    good = _run(conn, now - timedelta(hours=2))
    _snap(conn, good, now - timedelta(hours=2), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 350, provider="fli")
    failed = _run(conn, now - timedelta(minutes=30), status="FAILED")
    assert failed != good
    conn.close()
    body = _body(client)
    # newest run FAILED with no rows: page still shows the previous run
    assert body["lastPoll"]["status"] == "FAILED"
    assert body["checkedAt"] == _ts(now - timedelta(hours=2))
    assert body["stale"] is True
    assert body["provider"] == "fli"
    assert body["trip"] == {"departure": DEP, "return": RET}
    hkg = _entry(body, "ECONOMY", "HKG")
    assert hkg["price"] == 350 and hkg["verdict"] == "BOOK"


def test_summary_stale_old_checked_at(client):
    conn = _conn(client)
    now = _now()
    old = _run(conn, now - timedelta(hours=13))  # SUCCESS but 13 h old
    _snap(conn, old, now - timedelta(hours=13), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 350)
    conn.close()
    body = _body(client)
    assert body["lastPoll"]["status"] == "SUCCESS"
    assert body["stale"] is True

    conn = _conn(client)
    run = db.last_poll_run(conn)["id"]
    conn.execute("UPDATE poll_runs SET completed_at=? WHERE id=?",
                 (_ts(now - timedelta(hours=1)), run))
    conn.commit()
    conn.close()
    assert _body(client)["stale"] is False


def test_summary_notes_up_down_flat_first_week(client):
    conn = _conn(client)
    now = _now()
    week = now - timedelta(days=7)
    old_run = _run(conn, week)   # history run, completed a week ago
    run = _run(conn, now)        # current run
    # HKG: 500 -> 2,000 (up, thousands separator)
    _snap(conn, old_run, week, "HKG", "ECONOMY", "CX", "Cathay Pacific", 500)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 2000)
    # PVG: 650 -> 500 (down)
    _snap(conn, old_run, week, "PVG", "ECONOMY", "CX", "Cathay Pacific", 650)
    _snap(conn, run, now, "PVG", "ECONOMY", "CX", "Cathay Pacific", 500)
    # TYO: 505 -> 500 (flat, |delta| < 10)
    _snap(conn, old_run, week, "TYO", "ECONOMY", "CX", "Cathay Pacific", 505)
    _snap(conn, run, now, "TYO", "ECONOMY", "CX", "Cathay Pacific", 500)
    conn.close()
    body = _body(client)
    assert _entry(body, "ECONOMY", "HKG")["note"] == "Up S$1,500 this week."
    assert _entry(body, "ECONOMY", "PVG")["note"] == "Down S$150 this week."
    assert _entry(body, "ECONOMY", "TYO")["note"] == "Flat this week."


def test_summary_note_first_week_when_no_history(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350)
    conn.close()
    assert _entry(_body(client), "ECONOMY", "HKG")["note"] == \
        "First week of readings."


def test_summary_note_window_outside_5_9_days(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    near = _run(conn, now - timedelta(days=4))
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 500)
    # 4 days old: outside the 5-9 day window -> no comparison
    _snap(conn, near, now - timedelta(days=4), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 300)
    conn.close()
    assert _entry(_body(client), "ECONOMY", "HKG")["note"] == \
        "First week of readings."

    conn = _conn(client)
    run = _run(conn, now)
    hist = _run(conn, now - timedelta(days=8))
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 500)
    # a 5-day-old row exists too, but 8 d is closest to 7 d -> use it
    _snap(conn, hist, now - timedelta(days=8), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 450)
    _snap(conn, hist, now - timedelta(days=5), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 400)
    conn.close()
    # 500 - 450 = +50 -> Up S$50 (not Up S$100 from the 5-day row)
    assert _entry(_body(client), "ECONOMY", "HKG")["note"] == \
        "Up S$50 this week."


def test_summary_other_provider_ignored_for_note_and_low30(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now - timedelta(hours=1))
    _snap(conn, run, now - timedelta(hours=1), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 350, provider="fli")
    # cheaper history exists, but only from the OTHER provider
    sk = _run(conn, now - timedelta(days=7))
    _snap(conn, sk, now - timedelta(days=7), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 200, provider="skiplagged")
    _snap(conn, sk, now - timedelta(days=3), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 100, provider="skiplagged")
    conn.close()
    body = _body(client)
    hkg = _entry(body, "ECONOMY", "HKG")
    assert hkg["note"] == "First week of readings."  # no fli history
    # low30: only the fli row is in-window/same-provider (the 350 one)
    assert hkg["low30"] == 350


def test_summary_rival_from_config_with_bag(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350)
    # HKG ECONOMY rivals = [TR] only; ZG is ignored even though cheaper
    _snap(conn, run, now, "HKG", "ECONOMY", "TR", "Scoot", 100, bag=40)
    _snap(conn, run, now, "HKG", "ECONOMY", "ZG", "ZIPAIR Tokyo", 50)
    conn.close()
    rival = _entry(_body(client), "ECONOMY", "HKG")["rival"]
    assert rival == {"code": "TR", "name": "Scoot", "effective": 140,
                     "bagFeeVerified": False}


def test_summary_rival_null_when_config_says_primary_only(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "BUSINESS", "CX", "Cathay Pacific", 2000)
    # HKG BUSINESS rivals = [] -> primary only, LCC rows must be ignored
    _snap(conn, run, now, "HKG", "BUSINESS", "TR", "Scoot", 300, bag=40,
          fsc=0)
    conn.close()
    assert _entry(_body(client), "BUSINESS", "HKG")["rival"] is None


def test_summary_rival_fallback_to_lcc_reference(client):
    # config with no rivals entries -> lcc_reference_carriers fallback
    app.state.config = load_config(CONFIG).model_copy(update={"rivals": {}})
    try:
        conn = _conn(client)
        now = _now()
        run = _run(conn, now)
        _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350)
        _snap(conn, run, now, "HKG", "ECONOMY", "TR", "Scoot", 100, bag=40)
        _snap(conn, run, now, "HKG", "ECONOMY", "9C", "Spring Airlines",
              60, bag=30)  # effective 90 < TR 140
        conn.close()
        rival = _entry(_body(client), "ECONOMY", "HKG")["rival"]
        assert rival["code"] == "9C" and rival["effective"] == 90
    finally:
        app.state.config = load_config(CONFIG)


def test_summary_mkt_rows_ignored(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "MKT", "Market curve", 1,
          fsc=0)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350)
    conn.close()
    hkg = _entry(_body(client), "ECONOMY", "HKG")
    assert hkg["price"] == 350 and hkg["verdict"] == "BOOK"


def test_summary_cabins_order_city_airports(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350)
    _snap(conn, run, now, "HKG", "BUSINESS", "CX", "Cathay Pacific", 2000)
    conn.close()
    body = _body(client)
    assert set(body) == {"origin", "originName", "checkedAt", "lastPoll",
                         "stale", "provider", "rangeCheckedAt", "trip",
                         "cabins"}
    config = load_config(CONFIG)
    order = list(config.destinations)  # HKG, PVG, TYO
    assert order == ["HKG", "PVG", "TYO"]
    for cabin in ("ECONOMY", "BUSINESS"):
        entries = body["cabins"][cabin]
        assert [e["route"] for e in entries] == order
    cities = {e["route"]: e["city"] for e in body["cabins"]["ECONOMY"]}
    assert cities == {"HKG": "Hong Kong", "PVG": "Shanghai",
                      "TYO": "Tokyo"}
    airports = {e["route"]: e["airports"] for e in body["cabins"]["ECONOMY"]}
    assert airports["HKG"] == "HKG"
    assert airports["PVG"] == "PVG · SHA"
    assert airports["TYO"] == "NRT · HND"
    assert set(body["cabins"]["ECONOMY"][0]) == {
        "route", "city", "photo", "thumb", "photoAlt", "photoCredit",
        "airports", "price", "target", "verdict", "carrier", "rival",
        "note", "low30", "provider", "bestAhead"}


def test_summary_low30_same_provider_only(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now - timedelta(hours=1))
    _snap(conn, run, now - timedelta(hours=1), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 350, provider="fli")
    # in-window, same provider -> becomes the 30-day low
    old_fli = _run(conn, now - timedelta(days=20))
    _snap(conn, old_fli, now - timedelta(days=20), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 300, provider="fli")
    # outside the 30-day window -> ignored
    vold = _run(conn, now - timedelta(days=40))
    _snap(conn, vold, now - timedelta(days=40), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 100, provider="fli")
    # in-window but other provider -> ignored
    sk = _run(conn, now - timedelta(days=2))
    _snap(conn, sk, now - timedelta(days=2), "HKG", "ECONOMY", "CX",
          "Cathay Pacific", 50, provider="skiplagged")
    conn.close()
    assert _entry(_body(client), "ECONOMY", "HKG")["low30"] == 300


def test_summary_threshold_missing_is_wait(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "TYO", "ECONOMY", "CX", "Cathay Pacific", 350)
    conn.execute("DELETE FROM threshold_config WHERE route='TYO'"
                 " AND cabin='ECONOMY'")
    conn.commit()
    conn.close()
    tyo = _entry(_body(client), "ECONOMY", "TYO")
    assert tyo["price"] == 350 and tyo["target"] is None
    assert tyo["verdict"] == "WAIT"

def test_summary_price_is_cheapest_full_service_any_carrier(client):
    """SQ 900 vs CX 1100 in the same run: the entry prices SQ and names it."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 1100)
    _snap(conn, run, now, "HKG", "ECONOMY", "SQ", "Singapore Airlines", 900)
    # a cheaper LCC (even with its bag) never becomes the price
    _snap(conn, run, now, "HKG", "ECONOMY", "TR", "Scoot", 100, bag=40,
          fsc=0)
    conn.close()
    hkg = _entry(_body(client), "ECONOMY", "HKG")
    assert hkg["price"] == 900 and hkg["verdict"] == "WAIT"  # > 400 target
    assert hkg["carrier"] == {"code": "SQ", "name": "Singapore Airlines"}


def test_summary_price_uses_effective_not_bare(client):
    """CX bare 500 vs SQ 480 + S$0 ... and an FSC-with-bag case: the bag
    add-on is part of the comparison."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 500,
          bag=100)          # effective 600
    _snap(conn, run, now, "HKG", "ECONOMY", "SQ", "Singapore Airlines", 550)
    conn.close()
    hkg = _entry(_body(client), "ECONOMY", "HKG")
    assert hkg["price"] == 550
    assert hkg["carrier"]["code"] == "SQ"


def test_summary_note_tracks_cheapest_fsc_across_carrier_change(client):
    """Last week CX was the full-service floor (500); this week only SQ
    answered (450). The note compares the cheapest FSC across runs even
    though the winning carrier changed."""
    conn = _conn(client)
    now = _now()
    week = now - timedelta(days=7)
    old_run = _run(conn, week)
    run = _run(conn, now)
    _snap(conn, old_run, week, "HKG", "ECONOMY", "CX", "Cathay Pacific", 500)
    _snap(conn, run, now, "HKG", "ECONOMY", "SQ", "Singapore Airlines", 450)
    conn.close()
    assert _entry(_body(client), "ECONOMY", "HKG")["note"] == \
        "Down S$50 this week."


def test_summary_lcc_only_run_is_no_data(client):
    """A run with only LCC + MKT rows has no full-service price."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "TR", "Scoot", 100, bag=40,
          fsc=0)
    _snap(conn, run, now, "HKG", "ECONOMY", "MKT", "Market curve", 1,
          fsc=0)
    conn.close()
    hkg = _entry(_body(client), "ECONOMY", "HKG")
    assert hkg["price"] is None and hkg["carrier"] is None
    assert hkg["verdict"] == "NO_DATA"


# ------------------------------------------------- range scan (bestAhead) --


def _scan(conn, completed: datetime, status: str = "SUCCESS", calls: int = 50) -> int:
    scan = db.insert_range_scan(conn, started_at=_ts(completed - timedelta(minutes=10)))
    db.finish_range_scan(conn, scan, status, calls=calls)
    conn.execute("UPDATE range_scans SET completed_at=? WHERE id=?",
                 (_ts(completed), scan))
    conn.commit()
    return scan


def _rq(conn, scan, route, cabin, code, name, dep, ret, price, provider="fli"):
    db.insert_range_quotes(conn, [(scan, _ts(_now()), route, cabin, code,
                                  name, dep, ret, price, provider)])


def test_summary_best_ahead_null_without_scans(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350)
    conn.close()
    body = _body(client)
    assert body["rangeCheckedAt"] is None
    assert _entry(body, "ECONOMY", "HKG")["bestAhead"] is None


def test_summary_best_ahead_cheapest_across_carriers_newest_scan(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 1350)
    old = _scan(conn, now - timedelta(days=1))
    _rq(conn, old, "HKG", "ECONOMY", "CX", "Cathay Pacific", "2027-06-14",
        "2027-06-26", 900)
    new = _scan(conn, now)
    _rq(conn, new, "HKG", "ECONOMY", "SQ", "Singapore Airlines",
        "2027-07-05", "2027-07-17", 700)
    _rq(conn, new, "HKG", "ECONOMY", "CX", "Cathay Pacific", "2027-08-01",
        "2027-08-13", 450)
    # a cheaper row in the OLD scan must not win
    _rq(conn, old, "HKG", "ECONOMY", "TR", "Scoot", "2027-06-01",
        "2027-06-13", 100)
    conn.close()
    body = _body(client)
    assert body["rangeCheckedAt"] == _ts(now)
    best = _entry(body, "ECONOMY", "HKG")["bestAhead"]
    assert best == {"code": "CX", "name": "Cathay Pacific", "price": 450,
                    "departure": "2027-08-01", "return": "2027-08-13",
                    "stops": None, "via": None, "alt": None}


def test_summary_best_ahead_per_route_cabin_from_own_scan(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350)
    scan = _scan(conn, now)
    _rq(conn, scan, "PVG", "BUSINESS", "SQ", "Singapore Airlines",
        "2027-09-01", "2027-09-13", 3000)
    conn.close()
    body = _body(client)
    assert _entry(body, "BUSINESS", "PVG")["bestAhead"]["price"] == 3000
    assert _entry(body, "ECONOMY", "HKG")["bestAhead"] is None


def test_summary_entry_provider_and_range_checked_at(client):
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 350,
          provider="fli")
    _snap(conn, run, now, "PVG", "ECONOMY", "CX", "Cathay Pacific", 500,
          provider="mock")
    _scan(conn, now - timedelta(hours=2))
    conn.close()
    body = _body(client)
    assert _entry(body, "ECONOMY", "HKG")["provider"] == "fli"
    assert _entry(body, "ECONOMY", "PVG")["provider"] == "mock"
    # NO_DATA entry has no price row -> null provider
    assert _entry(body, "ECONOMY", "TYO")["provider"] is None
    assert body["rangeCheckedAt"] == _ts(now - timedelta(hours=2))


def test_summary_rival_from_previous_check_within_24h(client):
    """fli often drops budget carriers on one check: the page keeps the
    rival from the newest earlier run (same provider, same trip, <= 24 h),
    and ignores one from another provider or older than a day."""
    conn = _conn(client)
    now = _now()
    old = _run(conn, now - timedelta(hours=30))
    _snap(conn, old, now - timedelta(hours=30), "HKG", "ECONOMY", "TR",
          "Scoot", 500, bag=80, fsc=0, provider="fli")
    prev = _run(conn, now - timedelta(hours=6))
    _snap(conn, prev, now - timedelta(hours=6), "HKG", "ECONOMY", "TR",
          "Scoot", 900, bag=80, fsc=0, provider="fli")
    _snap(conn, prev, now - timedelta(hours=6), "HKG", "ECONOMY", "TR",
          "Scoot", 400, bag=80, fsc=0, provider="skiplagged")
    new = _run(conn, now)
    _snap(conn, new, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 1172,
          provider="fli")
    conn.close()
    rival = _entry(_body(client), "ECONOMY", "HKG")["rival"]
    assert rival == {"code": "TR", "name": "Scoot", "effective": 980,
                     "bagFeeVerified": False}


def test_summary_best_ahead_uses_near_fare_when_cheaper_than_scan(client):
    """The scan can miss a carrier (e.g. Juneyao); today's fare is inside the
    10 months too, so it wins when cheaper."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "PVG", "BUSINESS", "HO", "Juneyao Airlines", 2300)
    scan = _scan(conn, now)
    _rq(conn, scan, "PVG", "BUSINESS", "CX", "Cathay Pacific", "2026-12-31",
        "2027-01-12", 3786)
    conn.close()
    best = _entry(_body(client), "BUSINESS", "PVG")["bestAhead"]
    assert best == {"code": "HO", "name": "Juneyao Airlines", "price": 2300,
                    "departure": DEP, "return": RET,
                    "stops": None, "via": None, "alt": None}


def test_summary_best_ahead_carries_stops_and_via_from_labelled_row(client):
    """FT-J8: a labelled all-airlines row exposes stops and via in bestAhead."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 500)
    scan = _scan(conn, now)
    db.insert_range_quotes_any(conn, [(scan, _ts(now), "HKG", "ECONOMY",
                                       "CZ", "China Southern Airlines",
                                       "2027-05-04", "2027-05-16", 420,
                                       "fli", 1, "CAN")])
    conn.close()
    best = _entry(_body(client), "ECONOMY", "HKG")["bestAhead"]
    assert best == {"code": "CZ", "name": "China Southern Airlines",
                    "price": 420, "departure": "2027-05-04",
                    "return": "2027-05-16", "stops": 1, "via": "CAN",
                    "alt": None}


def test_best_ahead_old_schema_without_stops_via_columns(tmp_path):
    """An old database whose range_quotes lacks the FT-J8 columns still
    reads as stops/via None (defensive column check)."""
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE range_quotes (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " scan_id INTEGER, captured_at TEXT, route TEXT, cabin TEXT,"
        " carrier_code TEXT, carrier_name TEXT, departure_date TEXT,"
        " return_date TEXT, price_sgd INTEGER, provider TEXT)")
    conn.execute(
        "INSERT INTO range_quotes (scan_id, captured_at, route, cabin,"
        " carrier_code, carrier_name, departure_date, return_date,"
        " price_sgd, provider) VALUES (1, 'x', 'HKG', 'ECONOMY', 'ANY',"
        " 'Full-service airline', '2027-05-04', '2027-05-16', 420, 'fli')")
    conn.commit()
    ahead = _best_ahead(conn, "HKG", "ECONOMY")
    assert ahead["stops"] is None and ahead["via"] is None
    assert ahead["code"] == "ANY" and ahead["price"] == 420
    # no grid prices at all -> no alt (defensive column check)
    assert _public_ahead(ahead)["alt"] is None
    conn.close()


# ------------------------------------------------- alt (Run D) -------------


def _rq_any(conn, scan, route, cabin, code, name, dep, ret, price,
            stops, via, nonstop_price, any_price):
    """A Run-C 14-tuple range_quotes row (grid prices included)."""
    db.insert_range_quotes_any(conn, [(scan, _ts(_now()), route, cabin,
                                       code, name, dep, ret, price, "fli",
                                       stops, via, nonstop_price,
                                       any_price)])


def test_summary_best_ahead_alt_one_stop_when_nonstop_chosen(client):
    """Nonstop chosen (stops 0) and the any-grid is cheaper: alt points
    at the one-stop fare."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 900)
    scan = _scan(conn, now)
    _rq_any(conn, scan, "HKG", "ECONOMY", "CZ", "China Southern Airlines",
            "2027-05-04", "2027-05-16", 500, 0, None, 500, 470)
    conn.close()
    best = _entry(_body(client), "ECONOMY", "HKG")["bestAhead"]
    assert set(best) == {"code", "name", "price", "departure", "return",
                         "stops", "via", "alt"}
    assert best["alt"] == {"price": 470, "stops": "1+"}


def test_summary_best_ahead_alt_nonstop_when_one_stop_chosen(client):
    """A one-stop fare was chosen (stops NULL or 1) and a nonstop grid
    price exists: alt points at the nonstop fare."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 900)
    scan = _scan(conn, now)
    # unlabelled one-stop row (stops NULL) with a cheaper nonstop grid
    _rq_any(conn, scan, "HKG", "ECONOMY", "ANY", "Full-service airline",
            "2027-05-04", "2027-05-16", 470, None, None, 445, 470)
    conn.close()
    best = _entry(_body(client), "ECONOMY", "HKG")["bestAhead"]
    assert best["alt"] == {"price": 445, "stops": 0}

    conn = _conn(client)
    scan2 = _scan(conn, now)
    # a labelled one-stop row behaves the same
    _rq_any(conn, scan2, "HKG", "ECONOMY", "CZ", "China Southern Airlines",
            "2027-05-04", "2027-05-16", 470, 1, "CAN", 445, 470)
    conn.close()
    best = _entry(_body(client), "ECONOMY", "HKG")["bestAhead"]
    assert best["alt"] == {"price": 445, "stops": 0}


def test_summary_best_ahead_alt_null_without_cheaper_alternative(client):
    """alt is null when the grids offer nothing cheaper: nonstop chosen
    with any_price >= price or missing, or no grid prices at all."""
    conn = _conn(client)
    now = _now()
    run = _run(conn, now)
    _snap(conn, run, now, "HKG", "ECONOMY", "CX", "Cathay Pacific", 900)
    scan = _scan(conn, now)
    # nonstop chosen, any grid not cheaper (equal) -> null
    _rq_any(conn, scan, "HKG", "ECONOMY", "SQ", "Singapore Airlines",
            "2027-05-04", "2027-05-16", 500, 0, None, 500, 500)
    conn.close()
    best = _entry(_body(client), "ECONOMY", "HKG")["bestAhead"]
    assert best["price"] == 500 and best["alt"] is None

    # an unlabelled row with no grid prices (old-style ANY row) -> null
    conn = _conn(client)
    scan3 = _scan(conn, now)
    _rq(conn, scan3, "HKG", "ECONOMY", "ANY", "Full-service airline",
        "2027-05-04", "2027-05-16", 420)
    conn.close()
    best = _entry(_body(client), "ECONOMY", "HKG")["bestAhead"]
    assert best["stops"] is None and best["alt"] is None
