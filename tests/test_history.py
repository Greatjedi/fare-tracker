"""GET /api/history — byDate/stats/daily math, validation, empty states."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import deps
from app.config import DestinationInfo, Settings, load_config
from app.main import app

CONFIG = "tests/fixtures/config_3city.yaml"


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "fares.db"
    settings = Settings(database_path=db_path)
    config = load_config(CONFIG)
    conn = db.get_connection(db_path)
    db.init_db(conn)
    conn.close()
    app.state.config = config
    app.state.test_db_path = db_path
    app.dependency_overrides[deps.get_settings] = lambda: settings
    yield TestClient(app)
    app.dependency_overrides.clear()


def _conn(client):
    return db.get_connection(app.state.test_db_path)


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _scan(conn, started: datetime, status: str = "SUCCESS") -> int:
    scan = db.insert_range_scan(conn, started_at=_ts(started))
    db.finish_range_scan(conn, scan, status)
    conn.execute("UPDATE range_scans SET completed_at=? WHERE id=?",
                 (_ts(started + timedelta(minutes=10)), scan))
    conn.commit()
    return scan


def _rq(conn, scan, route, cabin, code, name, dep, ret, price,
        provider="fli"):
    db.insert_range_quotes(conn, [(scan, _ts(datetime(2026, 12, 8,
                                                      tzinfo=timezone.utc)),
                                  route, cabin, code, name, dep, ret, price,
                                  provider)])


def _get(client, route="HKG", cabin="ECONOMY"):
    return client.get("/api/history",
                      params={"route": route, "cabin": cabin})


def _body(client, route="HKG", cabin="ECONOMY"):
    r = _get(client, route, cabin)
    assert r.status_code == 200
    return r.json()


# ---- byDate: cheapest per date, newest scan with rows ----

def test_history_by_date_cheapest_across_carriers(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 500)
    _rq(conn, scan, "HKG", "ECONOMY", "SQ", "Singapore Airlines",
        "2027-01-10", "2027-01-22", 450)   # same date: SQ is cheaper
    _rq(conn, scan, "HKG", "ECONOMY", "TR", "Scoot",
        "2027-02-10", "2027-02-22", 300)
    conn.close()
    by_date = _body(client)["byDate"]
    assert [d["departure"] for d in by_date] == ["2027-01-10", "2027-02-10"]
    assert by_date[0] == {"departure": "2027-01-10",
                          "return": "2027-01-22", "price": 450,
                          "code": "SQ", "name": "Singapore Airlines",
                          "stops": None, "via": None, "alt": None}


def test_history_by_date_carries_stops_and_via_from_labelled_row(client):
    """FT-J8: a labelled all-airlines row exposes stops and via in byDate."""
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    db.insert_range_quotes_any(conn, [(scan, _ts(now), "HKG", "ECONOMY",
                                       "CZ", "China Southern Airlines",
                                       "2027-01-10", "2027-01-22", 450,
                                       "fli", 1, "CAN")])
    _rq(conn, scan, "HKG", "ECONOMY", "TR", "Scoot",
        "2027-02-10", "2027-02-22", 300)  # old-style row: stops/via NULL
    conn.close()
    by_date = _body(client)["byDate"]
    assert by_date[0]["code"] == "CZ"
    assert by_date[0]["stops"] == 1 and by_date[0]["via"] == "CAN"
    assert by_date[0]["alt"] is None  # no grid prices -> no alt
    assert by_date[1]["stops"] is None and by_date[1]["via"] is None
    assert by_date[1]["alt"] is None


def test_history_by_date_carries_alt_from_grid_prices(client):
    """FT-J8 Run D: byDate items expose alt like bestAhead — the cheaper
    one-stop when a nonstop was chosen, the nonstop when a one-stop
    (or unlabelled) fare was chosen, null when the grids say nothing."""
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    db.insert_range_quotes_any(conn, [
        # nonstop chosen S$500, one-stop grid cheaper at S$470
        (scan, _ts(now), "HKG", "ECONOMY", "CZ", "China Southern Airlines",
         "2027-01-10", "2027-01-22", 500, "fli", 0, None, 500, 470),
        # unlabelled one-stop-or-unknown chosen S$470, nonstop S$445
        (scan, _ts(now), "HKG", "ECONOMY", "ANY", "Full-service airline",
         "2027-02-10", "2027-02-22", 470, "fli", None, None, 445, 470),
        # nonstop chosen, no cheaper any-grid -> null
        (scan, _ts(now), "HKG", "ECONOMY", "SQ", "Singapore Airlines",
         "2027-03-10", "2027-03-22", 460, "fli", 0, None, 460, 460),
    ])
    conn.close()
    by_date = _body(client)["byDate"]
    assert [d["alt"] for d in by_date] == [
        {"price": 470, "stops": "1+"},
        {"price": 445, "stops": 0},
        None]


def test_history_by_date_tie_goes_to_lowest_carrier_code(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    # SQ inserted first but CX has the lower code -> CX wins the tie
    _rq(conn, scan, "HKG", "ECONOMY", "SQ", "Singapore Airlines",
        "2027-01-10", "2027-01-22", 450)
    _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 450)
    conn.close()
    assert _body(client)["byDate"][0]["code"] == "CX"


def test_history_newest_scan_with_rows_wins_over_older(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    old = _scan(conn, now - timedelta(days=1))
    _rq(conn, old, "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 900)
    new = _scan(conn, now)
    # the newer scan has rows, but only for another route+cabin: for
    # HKG/ECONOMY the older scan is still the newest one WITH rows
    _rq(conn, new, "PVG", "BUSINESS", "SQ", "Singapore Airlines",
        "2027-03-01", "2027-03-13", 3000)
    _rq(conn, old, "HKG", "ECONOMY", "SQ", "Singapore Airlines",
        "2027-01-10", "2027-01-22", 700)  # cheaper row in the older scan
    conn.close()
    body = _body(client)
    assert body["byDate"] == [{"departure": "2027-01-10",
                               "return": "2027-01-22", "price": 700,
                               "code": "SQ", "name": "Singapore Airlines",
                               "stops": None, "via": None, "alt": None}]
    assert body["scannedAt"] == _ts(now - timedelta(days=1)
                                    + timedelta(minutes=10))


def test_history_newest_scan_with_rows_for_pair_wins(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    old = _scan(conn, now - timedelta(days=2))
    _rq(conn, old, "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 900)
    mid = _scan(conn, now - timedelta(days=1))  # empty for HKG/ECONOMY
    _rq(conn, mid, "PVG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-02-01", "2027-02-13", 500)
    new = _scan(conn, now)
    _rq(conn, new, "HKG", "ECONOMY", "SQ", "Singapore Airlines",
        "2027-01-20", "2027-02-01", 600)
    conn.close()
    body = _body(client)
    assert [d["price"] for d in body["byDate"]] == [600]
    assert body["scannedAt"] == _ts(now + timedelta(minutes=10))


# ---- stats math ----

def test_history_stats_known_list(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    prices = [100, 120, 130, 140, 150, 160, 170, 180, 500, 600]
    for i, p in enumerate(sorted(prices)):
        dep = (datetime(2027, 1, 1) + timedelta(days=i * 7)).date()
        ret = dep + timedelta(days=12)
        _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
            dep.isoformat(), ret.isoformat(), p)
    conn.close()
    stats = _body(client)["stats"]
    assert stats["low"] == 100
    assert stats["typical"] == 155          # median of the 10 sorted prices
    assert stats["high"] == 500            # nearest-rank 90th: rank 9
    assert stats["n"] == 10
    assert stats["suggested"] == 120       # 20th: rank 2 = 120, round10, >= low
    assert stats["share"] == 0.2           # 2 of 10 dates <= 120


def test_history_suggested_rounds_to_nearest_10_and_clamps_to_low(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    # p20 = 104 -> rounds DOWN to 100 -> clamped up to low (104)
    prices = [104, 104, 105, 105, 105, 105, 105, 105, 105, 105]
    for i, p in enumerate(prices):
        dep = (datetime(2027, 1, 1) + timedelta(days=i * 7)).date()
        ret = dep + timedelta(days=12)
        _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
            dep.isoformat(), ret.isoformat(), p)
    conn.close()
    stats = _body(client)["stats"]
    assert stats["low"] == 104
    assert stats["suggested"] == 104
    assert stats["share"] == 0.2


def test_history_suggested_never_rounds_under_a_price_cluster(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    # p20 = 611 sits in a cluster; nearest-10 would be 610 (share 0.1).
    prices = [582, 611, 611, 611, 611, 700, 720, 750, 800, 900]
    for i, p in enumerate(prices):
        dep = (datetime(2027, 1, 1) + timedelta(days=i * 7)).date()
        ret = dep + timedelta(days=12)
        _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
            dep.isoformat(), ret.isoformat(), p)
    conn.close()
    stats = _body(client)["stats"]
    assert stats["suggested"] == 611
    assert stats["share"] == 0.5


def test_history_stats_below_ten_dates_nulls_suggested_and_share(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    for i, p in enumerate([300, 350, 400, 450, 900]):
        dep = (datetime(2027, 1, 1) + timedelta(days=i * 7)).date()
        ret = dep + timedelta(days=12)
        _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
            dep.isoformat(), ret.isoformat(), p)
    conn.close()
    stats = _body(client)["stats"]
    assert stats["low"] == 300 and stats["typical"] == 400
    assert stats["high"] == 900 and stats["n"] == 5
    assert stats["suggested"] is None and stats["share"] is None


# ---- daily ----

def test_history_daily_one_point_per_day_newest_wins(client):
    conn = _conn(client)
    # SGT = UTC+8: both 01:00 and 10:00 UTC on Dec 8 are Dec 8 in SGT
    _rq(conn, _scan(conn, datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)),
        "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 500)
    _rq(conn, _scan(conn, datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc)),
        "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 480)   # earlier on Dec 8 SGT
    _rq(conn, _scan(conn, datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)),
        "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 450)   # newest on Dec 8 SGT wins
    conn.close()
    daily = _body(client)["daily"]
    assert daily == [{"date": "2026-12-07", "low": 500, "typical": 500},
                     {"date": "2026-12-08", "low": 450, "typical": 450}]


def test_history_daily_skips_thin_scans(client):
    conn = _conn(client)
    base = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)

    def add_scan(day_offset, n_dates, low):
        scan = _scan(conn, base + timedelta(days=day_offset))
        for i in range(n_dates):
            dep = (datetime(2027, 1, 1) + timedelta(days=i)).date()
            _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
                dep.isoformat(), (dep + timedelta(days=12)).isoformat(),
                low + i * 10)
        return scan

    add_scan(0, 20, 400)   # full scan
    add_scan(1, 20, 410)   # full scan
    add_scan(2, 3, 200)    # throttled: 3 dates << half the median (20)
    conn.close()
    daily = _body(client)["daily"]
    assert [d["date"] for d in daily] == ["2026-12-01", "2026-12-02"]
    assert all(d["low"] >= 400 for d in daily)  # the 200 spike is gone


def test_history_daily_ignores_failed_and_empty_scans(client):
    conn = _conn(client)
    base = datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc)
    ok = _scan(conn, base)
    _rq(conn, ok, "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 500)
    failed = _scan(conn, base + timedelta(days=1), status="FAILED")
    _rq(conn, failed, "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 100)
    _scan(conn, base + timedelta(days=2))  # no rows at all
    conn.close()
    daily = _body(client)["daily"]
    assert daily == [{"date": "2026-12-05", "low": 500, "typical": 500}]


# ---- validation and empty states ----

def test_history_unknown_route_404(client):
    r = _get(client, route="XYZ")
    assert r.status_code == 404


def test_history_bad_cabin_422(client):
    assert _get(client, cabin="PREMIUM").status_code == 422
    assert _get(client, cabin="economy").status_code == 200  # case-insensitive
    body = _body(client, cabin="economy")
    assert body["cabin"] == "ECONOMY"


def test_history_no_scans_empty_by_date_null_stats(client):
    body = _body(client)
    assert body == {"route": "HKG", "city": "Hong Kong",
                    "cabin": "ECONOMY", "scannedAt": None,
                    "byDate": [], "stats": None, "daily": []}


def test_history_city_name_falls_back_to_route_code(client):
    app.state.config = load_config(CONFIG).model_copy(update={
        "destinations": {"ZZZ": ["ZZZ"]},
        "destination_info": {"ZZZ": DestinationInfo(
            name=None, airports=["ZZZ"], photo=None, thumb=None,
            photo_alt=None, photo_credit=None)},
    })
    try:
        assert _body(client, route="ZZZ")["city"] == "ZZZ"
    finally:
        app.state.config = load_config(CONFIG)


def test_history_scopes_by_route_and_cabin(client):
    conn = _conn(client)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
    scan = _scan(conn, now)
    _rq(conn, scan, "HKG", "ECONOMY", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 500)
    _rq(conn, scan, "HKG", "BUSINESS", "CX", "Cathay Pacific",
        "2027-01-10", "2027-01-22", 3000)
    conn.close()
    assert [d["price"] for d in _body(client, "HKG", "BUSINESS")["byDate"]] \
        == [3000]
    assert _body(client, "PVG")["byDate"] == []