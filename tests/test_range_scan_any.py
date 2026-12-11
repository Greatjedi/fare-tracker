"""FT-J8 Run A: all-airlines range scan (offline — mock provider and
monkeypatched fli classes only, never the network)."""
import asyncio
import logging
import sqlite3
from datetime import date, timedelta

import pytest
from fli.models import Airline
from fli.models.google_flights.base import MaxStops

from app import db
from app.config import RangeScanConfig, load_config
from app.providers.base import ProviderError, ProviderUnavailable
from app.providers.fli import FliProvider, _known_airlines
from app.providers.mock import MockProvider
from app.services.range_scan import WINDOWS, _pick_fare, run_range_scan

TODAY = date(2026, 12, 8)
DEP = date(2027, 1, 10)
RET = date(2027, 1, 20)


def _run(coro):
    return asyncio.run(coro)


def _sleeper():
    async def _sleep(seconds):
        pass
    return _sleep


# --------------------------------------------------------------- A1: config

def test_missing_range_scan_block_defaults_to_per_carrier():
    cfg = load_config("tests/fixtures/config_3city.yaml")  # no block
    assert cfg.range_scan.mode == "per_carrier"
    assert cfg.range_scan.max_stops == 1
    assert cfg.range_scan.identify_cheapest == 3
    assert cfg.budget_carriers == []


def test_shipped_config_is_all_airlines_with_budget_carriers():
    cfg = load_config("config.yaml")
    assert cfg.range_scan.mode == "all_airlines"
    excluded = cfg.excluded_carriers()
    assert "TR" in excluded and "ZG" in excluded        # is_full_service false
    assert "9C" in excluded and "AK" in excluded        # budget_carriers list
    for fs in ("SQ", "CX", "QF", "MH", "MU"):
        assert fs not in excluded
    assert excluded == sorted(set(excluded))            # sorted + deduped


# ---------------------------------------------------- A2: _known_airlines

def test_known_airlines_skips_unknown_codes_with_one_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="app.providers.fli"):
        out = _known_airlines(["TR", "QQZZ", "3K"])
    assert out == [Airline.TR, Airline._3K]
    warns = [r.getMessage() for r in caplog.records
             if "unknown airline" in r.getMessage()]
    assert len(warns) == 1 and "QQZZ" in warns[0]


def test_known_airlines_digit_leading_and_empty():
    assert _known_airlines(["9C"]) == [Airline._9C]
    assert _known_airlines(None) is None
    assert _known_airlines([]) is None
    assert _known_airlines(["QQZZ"]) is None  # nothing known -> None


# ------------------------------------------- A2: _run_search_dates filters

@pytest.mark.parametrize(("cfg_stops", "expected"), [
    (0, MaxStops.NON_STOP),
    (1, MaxStops.ONE_STOP_OR_FEWER),
    (2, MaxStops.TWO_OR_FEWER_STOPS),
])
def test_run_search_dates_passes_exclude_and_stops(monkeypatch, cfg_stops,
                                                   expected):
    captured = {}

    class _Fake:
        def search(self, filters, currency=None):
            captured["filters"] = filters
            return []

    monkeypatch.setattr("app.providers.fli.SearchDates", lambda: _Fake())
    FliProvider._run_search_dates({
        "origin": "SIN", "destination": "HKG",
        "start_date": "2027-01-01", "end_date": "2027-01-31",
        "trip_duration": 12, "is_round_trip": True,
        "cabin_class": "ECONOMY", "sort_by_price": True, "currency": "SGD",
        "exclude_airlines": ["TR", "3K"], "max_stops": cfg_stops})
    f = captured["filters"]
    assert f.airlines_exclude == [Airline.TR, Airline._3K]
    assert f.airlines is None
    assert f.stops is expected


# ------------------------------------------------------- A2: identify rows

def _leg(code, dep_ap, arr_ap, dep_time, dur=70):
    return {"departure_airport": dep_ap, "arrival_airport": arr_ap,
            "departure_time": dep_time, "arrival_time": dep_time,
            "duration": dur, "airline_code": code}


def _rt_row(price, out_legs, ret_legs):
    return {"price": price, "currency": "SGD", "legs": out_legs + ret_legs}


def _ident_provider(rows_by_call):
    """FliProvider whose _call returns rows_by_call[call_index]."""
    p = FliProvider(destinations={"HKG": ["HKG"]}, retry_delay=0,
                    call_spacing=0)
    calls = []

    async def _fake(tool, args):
        calls.append(args)
        return {"success": True, "flights": rows_by_call[len(calls) - 1]}
    p._call = _fake
    return p, calls


_CX_OUT = [_leg("CX", "SIN", "HKG", "2027-01-10T06:00:00")]
_CX_RET = [_leg("CX", "HKG", "SIN", "2027-01-20T09:00:00")]


def test_identify_picks_cheapest_itinerary_without_excluded_leg():
    rows = [_rt_row(500, [_leg("TR", "SIN", "HKG", "2027-01-10T06:00:00")],
                    [_leg("TR", "HKG", "SIN", "2027-01-20T09:00:00")]),
            _rt_row(600, _CX_OUT, _CX_RET)]
    p, calls = _ident_provider([rows])
    out = _run(p.identify("HKG", "ECONOMY", DEP, RET, ["TR"], 1))
    assert out == {"code": "CX", "name": "Cathay Pacific", "stops": 0,
                   "via": None, "price": 600}
    assert calls[0]["sort_by"] == "CHEAPEST"
    assert calls[0]["exclude_airlines"] == ["TR"] and calls[0]["max_stops"] == 1


def test_identify_rejects_excluded_return_leg():
    rows = [_rt_row(500, _CX_OUT, [_leg("SQ", "HKG", "SIN", "2027-01-20T09:00:00")]),
            _rt_row(700, [_leg("MU", "SIN", "HKG", "2027-01-10T06:00:00")],
                    [_leg("MU", "HKG", "SIN", "2027-01-20T09:00:00")])]
    p, _ = _ident_provider([rows])
    out = _run(p.identify("HKG", "ECONOMY", DEP, RET, ["SQ"], 1))
    assert out["code"] == "MU" and out["price"] == 700


def test_identify_rejects_two_stop_outbound_when_max_stops_one():
    two_stop = [_leg("CX", "SIN", "BKK", "2027-01-10T06:00:00"),
                _leg("CX", "BKK", "KUL", "2027-01-10T10:00:00"),
                _leg("CX", "KUL", "HKG", "2027-01-10T14:00:00")]
    rows = [_rt_row(500, two_stop, _CX_RET),
            _rt_row(800, _CX_OUT, _CX_RET)]
    p, _ = _ident_provider([rows])
    out = _run(p.identify("HKG", "ECONOMY", DEP, RET, [], 1))
    assert out["price"] == 800 and out["stops"] == 0
    # max_stops=2 accepts the two-stop row: stops = max(out, return) = 2
    p2, _ = _ident_provider([[rows[0]]])
    assert _run(p2.identify("HKG", "ECONOMY", DEP, RET, [], 2))["stops"] == 2


def test_identify_mixed_airlines_names_both_and_via_is_outbound_only():
    out = [_leg("CX", "SIN", "KUL", "2027-01-10T06:00:00"),
           _leg("CX", "KUL", "HKG", "2027-01-10T10:00:00")]
    ret = [_leg("SQ", "HKG", "CAN", "2027-01-20T09:00:00"),
           _leg("SQ", "CAN", "SIN", "2027-01-20T13:00:00")]
    p, _ = _ident_provider([[_rt_row(900, out, ret)]])
    result = _run(p.identify("HKG", "ECONOMY", DEP, RET, [], 1))
    assert result["code"] == "CX"
    assert result["name"] == "Cathay Pacific + Singapore Airlines"
    assert result["stops"] == 1
    assert result["via"] == "KUL"      # outbound connections only


def test_identify_empty_round_trip_falls_back_to_one_way_with_no_price():
    oneway = [{"price": 900, "currency": "SGD", "legs": _CX_OUT}]
    p, calls = _ident_provider([[], oneway])
    out = _run(p.identify("HKG", "ECONOMY", DEP, RET, ["TR"], 1))
    assert out == {"code": "CX", "name": "Cathay Pacific", "stops": 0,
                   "via": None, "price": None}
    assert len(calls) == 2 and "return_date" not in calls[1]


def test_identify_nothing_usable_returns_none():
    rows = [_rt_row(500, _CX_OUT, _CX_RET)]
    p, calls = _ident_provider([rows, []])
    assert _run(p.identify("HKG", "ECONOMY", DEP, RET, ["CX"], 1)) is None
    assert len(calls) == 2  # tried the one-way fallback too


# ------------------------------------------- A4: all-airlines scan (mock)

class _RecordingMock(MockProvider):
    """MockProvider counting grid and identify calls."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.grid_calls = []
        self.identify_calls = []

    async def fetch_range_any(self, route, cabin, start, end, stay_days,
                              exclude, max_stops):
        self.grid_calls.append((route, cabin, start, end, stay_days,
                                tuple(exclude), max_stops))
        return await super().fetch_range_any(route, cabin, start, end,
                                             stay_days, exclude, max_stops)

    async def identify(self, route, cabin, dep, ret, exclude, max_stops,
                       target_price=None):
        self.identify_calls.append((route, cabin, dep, ret, max_stops,
                                    target_price))
        return await super().identify(route, cabin, dep, ret, exclude,
                                      max_stops, target_price=target_price)


@pytest.fixture()
def conn(tmp_path):
    c = db.get_connection(tmp_path / "t.db")
    db.init_db(c)
    yield c
    c.close()


def _two_route_all_airlines_config(**overrides):
    """Run A behaviour (one 'any' grid per window): prefer_nonstop False.
    Run C tests pass prefer_nonstop=True explicitly."""
    vals = dict(mode="all_airlines", max_stops=1, identify_cheapest=2,
                prefer_nonstop=False)
    vals.update(overrides)
    return load_config("tests/fixtures/config_3city.yaml").model_copy(update={
        "destinations": {"HKG": ["HKG"], "PVG": ["PVG", "SHA"]},
        "range_scan": RangeScanConfig(**vals),
    })


def test_all_airlines_scan_counts_calls_and_labels_cheapest_dates(conn):
    cfg = _two_route_all_airlines_config()
    provider = _RecordingMock()
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleeper()))
    routes, cabins = 2, 2
    assert provider.grid_calls and len(provider.grid_calls) == \
        routes * cabins * len(WINDOWS)
    assert result["calls"] == (routes * cabins * len(WINDOWS)
                               + routes * cabins * 2)
    assert result["status"] == "SUCCESS" and result["errors"] == []
    # grid calls carry the excluded carriers and the configured max_stops
    assert all("TR" in gc[5] and "ZG" in gc[5] for gc in provider.grid_calls)
    assert {gc[6] for gc in provider.grid_calls} == {1}
    # every row is stored as ANY until labelled
    for route in ("HKG", "PVG"):
        for cabin in ("ECONOMY", "BUSINESS"):
            rows = conn.execute(
                "SELECT * FROM range_quotes WHERE route=? AND cabin=?"
                " ORDER BY price_sgd, departure_date",
                (route, cabin)).fetchall()
            assert len(rows) == 300  # 5 windows x 60 days
            labelled = [r for r in rows if r["carrier_code"] != "ANY"]
            rest = [r for r in rows if r["carrier_code"] == "ANY"]
            assert len(labelled) == 2 and len({r["departure_date"]
                                               for r in labelled}) == 2
            # exactly the two cheapest distinct dates (ties: earlier date)
            cheapest = sorted(rows, key=lambda r: (r["price_sgd"],
                                                   r["departure_date"]))[:2]
            assert {r["departure_date"] for r in labelled} == \
                {r["departure_date"] for r in cheapest}
            for r in labelled:
                assert r["carrier_name"] != "Full-service airline"
                assert r["stops"] is not None
                # labelling never changed the grid price
                dep = date.fromisoformat(r["departure_date"])
                assert r["price_sgd"] == provider._price(
                    route, cabin, r["carrier_code"], dep)
                assert r["provider"] == "fli"
            for r in rest:
                assert r["carrier_name"] == "Full-service airline"
                assert r["stops"] is None and r["via"] is None


def test_all_airlines_identify_error_is_recorded_not_fatal(conn):
    cfg = _two_route_all_airlines_config()

    class _Broken(MockProvider):
        async def identify(self, *a, **k):
            raise ProviderUnavailable("identify boom")

    result = _run(run_range_scan(conn, cfg, _Broken(), today=TODAY,
                                 sleep=_sleeper()))
    assert result["status"] == "PARTIAL"
    assert result["errors"] and all("identify" in e for e in result["errors"])
    assert result["rows"] == 2 * 2 * 300
    # nothing labelled: every row is still ANY
    n = conn.execute("SELECT COUNT(*) FROM range_quotes"
                     " WHERE carrier_code<>'ANY'").fetchone()[0]
    assert n == 0


# ------------------------------------------------------- A3: db migration

def test_init_db_migrates_old_range_quotes_idempotently(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE range_quotes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scan_id INTEGER, captured_at TEXT, route TEXT, cabin TEXT,
        carrier_code TEXT, carrier_name TEXT, departure_date TEXT,
        return_date TEXT, price_sgd INTEGER, provider TEXT)""")
    old.commit()
    old.close()
    conn = db.get_connection(path)
    db.init_db(conn)
    db.init_db(conn)  # second run must be a no-op, not an error
    cols = {r[1] for r in conn.execute("PRAGMA table_info(range_quotes)")}
    assert {"stops", "via"} <= cols
    # 10-tuple inserts still work, 12-tuple inserts carry stops/via
    scan_id = db.insert_range_scan(conn)
    db.insert_range_quotes(conn, [(scan_id, "t", "HKG", "ECONOMY", "CX",
                                   "Cathay Pacific", "2027-01-10",
                                   "2027-01-20", 600, "fli")])
    db.insert_range_quotes_any(conn, [(scan_id, "t", "HKG", "ECONOMY", "ANY",
                                       "Full-service airline", "2027-01-11",
                                       "2027-01-21", 500, "fli", 1, "KUL")])
    # label updates every row of scan/route/cabin/departure_date
    assert db.label_range_quote(conn, scan_id, "HKG", "ECONOMY", "2027-01-11",
                                "CX", "Cathay Pacific", 0, None) == 1
    row = conn.execute("SELECT * FROM range_quotes WHERE departure_date=?"
                       " AND carrier_code='ANY'", ("2027-01-11",)).fetchone()
    assert row is None  # re-labelled
    row = conn.execute("SELECT * FROM range_quotes"
                       " WHERE departure_date='2027-01-11'").fetchone()
    assert row["carrier_code"] == "CX" and row["stops"] == 0 and row["via"] is None
    assert row["price_sgd"] == 500  # price untouched by labelling
    conn.close()

# --------------------------------------- FT-J8 Run C: C1-C6 tests

def test_shipped_config_lists_run_c_keys():
    rs = load_config("config.yaml").range_scan
    assert rs.prefer_nonstop is True
    assert rs.nonstop_min_saving_sgd == 50
    assert rs.nonstop_min_saving_pct == 10
    assert rs.empty_retry_passes == 2
    assert rs.empty_retry_pause_s == 60
    d = RangeScanConfig()  # defaults match the spec table
    assert (d.prefer_nonstop, d.nonstop_min_saving_sgd,
            d.nonstop_min_saving_pct, d.empty_retry_passes,
            d.empty_retry_pause_s) == (True, 50, 10, 2, 60)


# ------------------------------------------------------------ C3: choose rule

def test_pick_fare_rule_table():
    cfg = RangeScanConfig(prefer_nonstop=True)
    assert _pick_fare(cfg, None, 400) == (400, None)    # no nonstop: any
    assert _pick_fare(cfg, 500, None) == (500, 0)       # nonstop only
    assert _pick_fare(cfg, 500, 500) == (500, 0)        # tie: nonstop
    assert _pick_fare(cfg, 500, 470) == (500, 0)        # S$30 < S$50
    assert _pick_fare(cfg, 500, 445) == (445, None)     # S$55 AND 11 %
    assert _pick_fare(cfg, 2000, 1950) == (2000, 0)     # S$50 but 2.5 %
    off = RangeScanConfig(prefer_nonstop=False)
    assert _pick_fare(off, 500, 470) == (470, None)     # Run A behaviour
    assert _pick_fare(off, 500, None) == (None, None)


# ------------------------------------------- C2/C3: two grids + choose rule

class _GridSpy(MockProvider):
    """Records grid and identify calls; the nonstop grid (max_stops 0)
    prices S$`nonstop_delta` above the 'any' grid."""

    def __init__(self, *a, nonstop_delta=0, **k):
        super().__init__(*a, **k)
        self.nonstop_delta = nonstop_delta
        self.grid_calls = []
        self.identify_calls = []

    async def fetch_range_any(self, route, cabin, start, end, stay_days,
                              exclude, max_stops):
        self.grid_calls.append((route, cabin, start, end, max_stops))
        rows = await super().fetch_range_any(route, cabin, start, end,
                                             stay_days, exclude, max_stops)
        if max_stops == 0 and self.nonstop_delta:
            rows = [(d, r, p + self.nonstop_delta) for d, r, p in rows]
        return rows

    async def identify(self, route, cabin, dep, ret, exclude, max_stops,
                       target_price=None):
        self.identify_calls.append((route, cabin, dep, ret, max_stops,
                                    target_price))
        return await super().identify(route, cabin, dep, ret, exclude,
                                      max_stops, target_price=target_price)


def test_prefer_nonstop_one_stop_wins_when_saving_big_enough(conn):
    provider = _GridSpy(nonstop_delta=600)  # nonstop S$600 dearer: any wins
    cfg = _two_route_all_airlines_config(prefer_nonstop=True)
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleeper()))
    assert result["status"] == "SUCCESS" and result["errors"] == []
    # both grid kinds over every window of every route/cabin
    assert len(provider.grid_calls) == 2 * 2 * len(WINDOWS) * 2
    assert {c[4] for c in provider.grid_calls} == {0, 1}
    rows = conn.execute("SELECT * FROM range_quotes"
                        " WHERE route='HKG' AND cabin='ECONOMY'").fetchall()
    assert len(rows) == 300  # one row per date, no duplicates
    for r in rows:
        assert r["nonstop_price"] == r["any_price"] + 600
        assert r["price_sgd"] == r["any_price"]  # saving wins both bars
        if r["carrier_code"] == "ANY":  # unlabelled: stops unknown
            assert r["stops"] is None
    # 'any' rows identified with the configured max_stops, grid price target
    for route, cabin, dep, ret, ms, tp in provider.identify_calls:
        assert ms == 1
        assert tp is not None


def test_prefer_nonstop_tie_takes_nonstop_and_identifies_nonstop_only(conn):
    provider = _GridSpy(nonstop_delta=0)  # grids equal: an >= ns -> nonstop
    cfg = _two_route_all_airlines_config(prefer_nonstop=True)
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleeper()))
    assert result["status"] == "SUCCESS"
    rows = conn.execute("SELECT * FROM range_quotes").fetchall()
    assert len(rows) == 2 * 2 * 300
    for r in rows:
        assert r["price_sgd"] == r["nonstop_price"] == r["any_price"]
        if r["carrier_code"] == "ANY":  # unlabelled: nonstop chosen
            assert r["stops"] == 0
    # only the identify_cheapest cheapest dates get named, stops 0 search
    assert len(provider.identify_calls) == 2 * 2 * 2
    for ms, tp in ((c[4], c[5]) for c in provider.identify_calls):
        assert ms == 0 and tp is not None


# ------------------------------------------------------- C2: empty retries

def _window_of(start: date) -> int:
    return (start - TODAY).days // 60


class _EmptyFirstGrid(MockProvider):
    """(kind, window) combos in `targets` return [] on their FIRST call,
    rows from every later call on."""

    def __init__(self, *a, targets=(), **k):
        super().__init__(*a, **k)
        self.targets = set(targets)
        self.calls = []
        self._seen = set()

    async def fetch_range_any(self, route, cabin, start, end, stay_days,
                              exclude, max_stops):
        kind = "nonstop" if max_stops == 0 else "any"
        window = _window_of(start)
        self.calls.append((route, cabin, kind, window))
        rows = await super().fetch_range_any(route, cabin, start, end,
                                             stay_days, exclude, max_stops)
        key = (route, cabin, kind, window)
        if (kind, window) in self.targets and key not in self._seen:
            self._seen.add(key)
            return []
        return rows


class _DeadGrid(MockProvider):
    """One specific (route, cabin, kind, window) combo always fails: empty,
    or raising `exc` when given."""

    def __init__(self, *a, dead=None, exc=None, **k):
        super().__init__(*a, **k)
        self.dead = dead
        self.exc = exc
        self.calls = 0

    async def fetch_range_any(self, route, cabin, start, end, stay_days,
                              exclude, max_stops):
        kind = "nonstop" if max_stops == 0 else "any"
        if (route, cabin, kind, _window_of(start)) == self.dead:
            self.calls += 1
            if self.exc:
                raise ProviderUnavailable(self.exc)
            return []
        return await super().fetch_range_any(route, cabin, start, end,
                                             stay_days, exclude, max_stops)


def _sleep_recorder():
    sleeps: list[float] = []

    async def _sleep(seconds):
        sleeps.append(seconds)
    return sleeps, _sleep


def test_empty_window_filled_by_retry_pass(conn):
    provider = _EmptyFirstGrid(targets={("any", 0)})
    sleeps, _sleep = _sleep_recorder()
    cfg = _two_route_all_airlines_config(prefer_nonstop=True,
                                         empty_retry_pause_s=7)
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleep))
    assert result["status"] == "SUCCESS" and result["errors"] == []
    # 40 grid slots + one retry each for the 4 route/cabin "any" win-0s
    assert len(provider.calls) == 2 * 2 * len(WINDOWS) * 2 + 4
    assert result["calls"] == len(provider.calls) + 2 * 2 * 2  # + identify
    assert result["rows"] == 2 * 2 * 300
    assert 7 in sleeps  # empty_retry_pause_s before the extra pass
    n = conn.execute("SELECT COUNT(*) FROM range_quotes"
                     " WHERE cabin='ECONOMY'").fetchone()[0]
    assert n == 2 * 300  # the retried window's dates are present


def test_window_empty_on_every_pass_is_recorded_and_partial(conn):
    # A still-empty "any" grid means throttling: error + PARTIAL.
    provider = _DeadGrid(dead=("PVG", "BUSINESS", "any", 2))
    sleeps, _sleep = _sleep_recorder()
    cfg = _two_route_all_airlines_config(prefer_nonstop=True,
                                         empty_retry_pause_s=5)
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleep))
    assert result["status"] == "PARTIAL"
    assert result["errors"] == ["PVG/BUSINESS/any window 3: empty"]
    assert provider.calls == 3  # pass 1 + the 2 retry passes
    assert result["rows"] == 2 * 2 * 300  # the nonstop grid still filled in
    assert sleeps.count(5) == 2  # one pause before each extra pass


def test_nonstop_window_empty_on_every_pass_is_not_an_error(conn):
    # No nonstop service (or past the horizon) is genuine: SUCCESS, so push
    # alerts can still re-arm; the any grid alone fills those dates.
    provider = _DeadGrid(dead=("PVG", "BUSINESS", "nonstop", 2))
    sleeps, _sleep = _sleep_recorder()
    cfg = _two_route_all_airlines_config(prefer_nonstop=True,
                                         empty_retry_pause_s=5)
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleep))
    assert result["status"] == "SUCCESS"
    assert result["errors"] == []
    assert provider.calls == 3
    assert result["rows"] == 2 * 2 * 300


def test_no_retry_pause_when_nothing_is_pending(conn):
    provider = _DeadGrid(dead=("NONE", "NONE", "any", 99))
    sleeps, _sleep = _sleep_recorder()
    cfg = _two_route_all_airlines_config(prefer_nonstop=True,
                                         empty_retry_pause_s=5)
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleep))
    assert result["status"] == "SUCCESS"
    assert sleeps.count(5) == 0


def test_failed_window_retried_then_recorded_with_reason(conn):
    provider = _DeadGrid(dead=("HKG", "ECONOMY", "any", 1),
                         exc="google said no")
    sleeps, _sleep = _sleep_recorder()
    cfg = _two_route_all_airlines_config(prefer_nonstop=True,
                                         empty_retry_pause_s=5)
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleep))
    assert result["status"] == "PARTIAL"
    assert result["errors"] == ["HKG/ECONOMY/any window 2: google said no"]
    assert provider.calls == 3


# ------------------------------------------- C4: identify target matching

_MU_OUT = [_leg("MU", "SIN", "PVG", "2027-01-10T06:00:00")]
_MU_RET = [_leg("MU", "PVG", "SIN", "2027-01-20T09:00:00")]


def test_identify_target_picks_closest_not_cheapest():
    rows = [_rt_row(2758, _CX_OUT, _CX_RET),
            _rt_row(2010, _MU_OUT, _MU_RET)]
    p, _ = _ident_provider([rows])
    out = _run(p.identify("HKG", "BUSINESS", DEP, RET, [], 1,
                          target_price=2002))
    assert out["code"] == "MU" and out["price"] == 2010


def test_identify_target_tie_prefers_cheaper():
    rows = [_rt_row(2102, _CX_OUT, _CX_RET),
            _rt_row(1902, _MU_OUT, _MU_RET)]
    p, _ = _ident_provider([rows])
    out = _run(p.identify("HKG", "ECONOMY", DEP, RET, [], 1,
                          target_price=2002))
    assert out["price"] == 1902


def test_identify_round_trip_over_5pct_falls_back_to_one_way():
    rows = [_rt_row(2758, _CX_OUT, _CX_RET)]
    oneway = [{"price": 2700, "currency": "SGD", "legs": _CX_OUT}]
    p, calls = _ident_provider([rows, oneway])
    out = _run(p.identify("HKG", "BUSINESS", DEP, RET, [], 1,
                          target_price=2002))
    assert out == {"code": "CX", "name": "Cathay Pacific", "stops": 0,
                   "via": None, "price": None}
    assert len(calls) == 2 and "return_date" not in calls[1]


def test_identify_without_target_is_cheapest():
    rows = [_rt_row(2758, _CX_OUT, _CX_RET),
            _rt_row(2010, _MU_OUT, _MU_RET)]
    p, _ = _ident_provider([rows])
    out = _run(p.identify("HKG", "BUSINESS", DEP, RET, [], 1))
    assert out["code"] == "MU" and out["price"] == 2010


def test_labelling_walks_past_none_identifies_up_to_the_cap(conn):
    cfg = _two_route_all_airlines_config()  # identify_cheapest=2 -> cap 4

    class _Skipper(MockProvider):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.calls = []

        async def identify(self, route, cabin, dep, ret, exclude, max_stops,
                           target_price=None):
            self.calls.append((route, cabin, dep))
            return None

    provider = _Skipper()
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleeper()))
    assert result["status"] == "SUCCESS"
    # 2*identify_cheapest attempts per route/cabin (grid calls not recorded)
    assert len(provider.calls) == 2 * 2 * 4
    assert result["calls"] == 2 * 2 * len(WINDOWS) + len(provider.calls)
    assert conn.execute("SELECT COUNT(*) FROM range_quotes"
                        " WHERE carrier_code<>'ANY'").fetchone()[0] == 0


def test_labelling_continues_until_identify_cheapest_labels(conn):
    cfg = _two_route_all_airlines_config()

    class _FirstNone(MockProvider):
        """Names nothing on the first two dates of each route/cabin, then
        labels: the walk must carry on past the unnameable dates."""

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.calls = []

        async def identify(self, route, cabin, dep, ret, exclude, max_stops,
                           target_price=None):
            self.calls.append((route, cabin, dep))
            n = sum(1 for c in self.calls if c[:2] == (route, cabin))
            if n <= 2:
                return None
            return await super().identify(route, cabin, dep, ret, exclude,
                                          max_stops, target_price=target_price)

    provider = _FirstNone()
    result = _run(run_range_scan(conn, cfg, provider, today=TODAY,
                                 sleep=_sleeper()))
    assert result["status"] == "SUCCESS"
    # 2 None + 2 labels = 4 attempts per route/cabin (grid not recorded)
    assert len(provider.calls) == 2 * 2 * 4
    labelled = conn.execute(
        "SELECT route, cabin, COUNT(*) AS n FROM range_quotes"
        " WHERE carrier_code<>'ANY' GROUP BY route, cabin").fetchall()
    assert {(r["route"], r["cabin"], r["n"]) for r in labelled} == {
        ("HKG", "ECONOMY", 2), ("HKG", "BUSINESS", 2),
        ("PVG", "ECONOMY", 2), ("PVG", "BUSINESS", 2)}


def test_labels_carry_forward_from_previous_scan_without_searching(conn):
    """Scan 1 labels normally; scan 2 sees the same grid prices but every
    identify fails (end-of-scan throttling): the labels of scan 1 carry
    over for the same date + price, and no identify call is spent."""
    cfg = _two_route_all_airlines_config()
    _run(run_range_scan(conn, cfg, MockProvider(), today=TODAY,
                        sleep=_sleeper()))

    class _Dead(MockProvider):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.calls = []

        async def identify(self, route, cabin, dep, ret, exclude, max_stops,
                           target_price=None):
            self.calls.append((route, cabin, dep))
            return None

    provider = _Dead()
    _run(run_range_scan(conn, cfg, provider, today=TODAY, sleep=_sleeper()))
    first, second = [r[0] for r in conn.execute(
        "SELECT id FROM range_scans ORDER BY id")]
    def labels(scan):
        return {(r["route"], r["cabin"], r["departure_date"],
                 r["carrier_code"], r["price_sgd"]) for r in conn.execute(
            "SELECT * FROM range_quotes WHERE scan_id=? AND carrier_code<>'ANY'",
            (scan,))}
    assert labels(second) == labels(first) and len(labels(first)) == 2 * 2 * 2
    assert provider.calls == []


def test_label_not_carried_forward_when_price_changed(conn):
    cfg = _two_route_all_airlines_config()
    _run(run_range_scan(conn, cfg, MockProvider(), today=TODAY,
                        sleep=_sleeper()))
    conn.execute("UPDATE range_quotes SET price_sgd = price_sgd + 1")
    conn.commit()

    class _Dead(MockProvider):
        async def identify(self, *a, **k):
            return None

    _run(run_range_scan(conn, cfg, _Dead(), today=TODAY, sleep=_sleeper()))
    last = conn.execute("SELECT MAX(id) FROM range_scans").fetchone()[0]
    assert conn.execute(
        "SELECT COUNT(*) FROM range_quotes WHERE scan_id=? AND carrier_code<>'ANY'",
        (last,)).fetchone()[0] == 0


# ------------------------------------------- C5: headline tie prefers label

def test_best_ahead_tie_prefers_labelled_row(conn):
    from app.api.summary import _best_ahead
    scan_id = db.insert_range_scan(conn)
    db.insert_range_quotes_any(conn, [
        (scan_id, "t", "HKG", "ECONOMY", "ANY", "Full-service airline",
         "2027-01-10", "2027-01-20", 500, "fli", None, None, 600, 500),
        (scan_id, "t", "HKG", "ECONOMY", "CX", "Cathay Pacific",
         "2027-01-11", "2027-01-21", 500, "fli", 0, None, 500, 500)])
    ahead = _best_ahead(conn, "HKG", "ECONOMY")
    assert ahead["code"] == "CX" and ahead["name"] == "Cathay Pacific"
    assert ahead["nonstop_price"] == 500 and ahead["any_price"] == 500


# ------------------------------------------ C3: db columns migrate idempotently

def test_init_db_migrates_nonstop_and_any_price_idempotently(tmp_path):
    path = tmp_path / "mid.db"
    mid = sqlite3.connect(path)
    mid.execute("""CREATE TABLE range_quotes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scan_id INTEGER, captured_at TEXT, route TEXT, cabin TEXT,
        carrier_code TEXT, carrier_name TEXT, departure_date TEXT,
        return_date TEXT, price_sgd INTEGER, provider TEXT,
        stops INTEGER, via TEXT)""")
    mid.commit()
    mid.close()
    conn = db.get_connection(path)
    db.init_db(conn)
    db.init_db(conn)  # idempotent
    cols = {r[1] for r in conn.execute("PRAGMA table_info(range_quotes)")}
    assert {"nonstop_price", "any_price"} <= cols
    scan_id = db.insert_range_scan(conn)
    db.insert_range_quotes_any(conn, [(scan_id, "t", "HKG", "ECONOMY", "ANY",
                                       "Full-service airline", "2027-01-10",
                                       "2027-01-21", 500, "fli", 0, None,
                                       600, 500)])
    row = conn.execute("SELECT * FROM range_quotes").fetchone()
    assert row["nonstop_price"] == 600 and row["any_price"] == 500
    # 12-tuples (Run A shape) still insert
    db.insert_range_quotes_any(conn, [(scan_id, "t", "PVG", "ECONOMY", "ANY",
                                       "Full-service airline", "2027-02-10",
                                       "2027-02-21", 400, "fli", 1, "KUL")])
    conn.close()
