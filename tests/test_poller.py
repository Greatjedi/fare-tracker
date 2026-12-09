"""Poller: M2 acceptance — one mock poll populates runs + snapshots."""
from datetime import date, datetime, timezone

import pytest

from app import db
from app.config import Settings, load_config, seed_rows
from app.models import CalendarPoint, FareQuote
from app.providers.base import FlightProvider, ProviderUnavailable
from app.providers.mock import MockProvider
from app.services import poller as poller_mod
from app.services.poller import run_poll


@pytest.fixture(autouse=True)
def _instant_empty_retry(monkeypatch):
    """The empty-route retry pause is 90 s live; offline tests run it at 0."""
    monkeypatch.setattr(poller_mod, "EMPTY_RETRY_PAUSE", 0.0)


def _quote(provider, carrier, price, route, cabin):
    return FareQuote(
        route=route, origin="SIN", destination=route, carrier_code=carrier,
        carrier_name=carrier, is_full_service=True, cabin=cabin,
        departure_date=D0, return_date=D1, stops=0, duration_minutes=280,
        layover_summary="Nonstop", price_sgd=price, provider=provider)

NOW = datetime(2027, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
D0, D1 = date(2027, 1, 13), date(2027, 1, 25)


@pytest.fixture()
def conn(tmp_path):
    c = db.get_connection(tmp_path / "t.db")
    db.init_db(c, seed_rows(load_config("tests/fixtures/config_3city.yaml")))
    yield c
    c.close()


def _mock(app):
    return MockProvider(primary_carrier=app.primary_carrier,
                        carrier_names={c.code: c.name for c in app.carriers})


def test_mock_poll_full_success(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    result = _run(run_poll(conn, app, _mock(app), settings=Settings(),
                           now=NOW, departure_date=D0))
    assert result["status"] == "SUCCESS"
    assert result["queries"] == 12  # 3 routes x 2 cabins x (cal + fares)
    run = conn.execute("SELECT * FROM poll_runs WHERE id=?",
                       (result["run_id"],)).fetchone()
    assert run["status"] == "SUCCESS" and run["completed_at"]

    rows = conn.execute(
        "SELECT route, cabin, COUNT(*) n FROM fare_snapshots"
        " GROUP BY route, cabin").fetchall()
    assert {(r["route"], r["cabin"]) for r in rows} == {
        ("HKG", "ECONOMY"), ("HKG", "BUSINESS"),
        ("PVG", "ECONOMY"), ("PVG", "BUSINESS"),
        ("TYO", "ECONOMY"), ("TYO", "BUSINESS")}
    assert all(r["n"] >= 4 for r in rows)

    # stay_days 12 everywhere; LCC rows carry a non-zero bag add-on
    bad = conn.execute(
        "SELECT COUNT(*) FROM fare_snapshots WHERE stay_days != 12"
    ).fetchone()[0]
    assert bad == 0
    lcc = conn.execute(
        "SELECT COUNT(*) FROM fare_snapshots WHERE is_full_service=0"
        " AND carrier_code != 'MKT'").fetchone()[0]
    assert lcc > 0
    zero = conn.execute(
        "SELECT COUNT(*) FROM fare_snapshots WHERE is_full_service=0"
        " AND bag_addon_sgd = 0 AND carrier_code != 'MKT'").fetchone()[0]
    assert zero == 0


class _Broken:
    name = "broken"

    async def fetch_calendar(self, *a, **k):
        raise ProviderUnavailable("down")

    async def fetch_route_fares(self, *a, **k):
        raise ProviderUnavailable("down")


def test_route_failure_marks_partial(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    result = _run(run_poll(conn, app, _Broken(), settings=Settings(),
                           now=NOW, departure_date=D0))
    assert result["status"] == "FAILED"  # no route succeeded at all
    # calendar and route failures are now recorded separately (a calendar
    # failure no longer kills the route), so both surfaces report per
    # route/cabin: 6 pairs x 2 errors.
    assert len(result["errors"]) == 12
    assert sum("calendar unavailable" in e for e in result["errors"]) == 6


class _Flaky(MockProvider):
    """Fails only PVG; the rest succeed."""

    async def fetch_calendar(self, route, cabin, dep, ret, stay_days=12):
        if route == "PVG":
            raise ProviderUnavailable("pvg down")
        return await super().fetch_calendar(route, cabin, dep, ret, stay_days)

    async def fetch_route_fares(self, route, cabin, dep, ret, airlines=None):
        if route == "PVG":
            raise ProviderUnavailable("pvg down")
        return await super().fetch_route_fares(route, cabin, dep, ret, airlines)


def test_partial_when_one_route_fails(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    result = _run(run_poll(conn, app, _Flaky(primary_carrier="CX",
                                             carrier_names={c.code: c.name
                                                            for c in app.carriers}),
                           settings=Settings(), now=NOW, departure_date=D0))
    assert result["status"] == "PARTIAL"
    routes = {r["route"] for r in conn.execute(
        "SELECT DISTINCT route FROM fare_snapshots")}
    assert "PVG" not in routes and {"HKG", "TYO"} <= routes


def test_search_budget_enforced(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    result = _run(run_poll(conn, app, _mock(app),
                           settings=Settings(max_searches_per_poll=4),
                           now=NOW, departure_date=D0))
    assert result["status"] == "PARTIAL"
    assert result["queries"] == 4
    run = conn.execute("SELECT error_message FROM poll_runs WHERE id=?",
                       (result["run_id"],)).fetchone()
    assert "aborting" in run["error_message"]


def _run(coro):
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()



class _NoQuotes(MockProvider):
    """Calendar works, the carrier search returns nothing."""

    async def fetch_route_fares(self, route, cabin, dep, ret, airlines=None):
        return []


def test_calendar_only_poll_is_not_success(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    result = _run(run_poll(conn, app, _NoQuotes(), settings=Settings(),
                           now=NOW, departure_date=D0))
    assert result["status"] == "FAILED"          # nothing usable was priced
    assert any("no carrier quotes" in e for e in result["errors"])


def test_rate_limit_is_retried_within_the_poll(monkeypatch):
    """One ProviderError must not discard the remaining routes."""
    import asyncio
    from app.providers.base import RateLimited
    from app.services.poller import _with_rate_limit_retry

    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RateLimited("429")
        return "ok"

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    assert asyncio.run(_with_rate_limit_retry(flaky, 0)) == "ok"
    assert calls["n"] == 2


class _Misses(FlightProvider):
    """Answers with one quote but reports a per-carrier miss (fli-style)."""
    name = "missy"

    def __init__(self):
        self.last_misses = ["TR"]
        self.seen_airlines = []

    async def fetch_calendar(self, route, cabin, dep, ret, stay_days=12):
        return [CalendarPoint(departure_date=dep, return_date=ret,
                              price_sgd=500, is_market_low=True)]

    async def fetch_route_fares(self, route, cabin, dep, ret, airlines=None):
        self.seen_airlines.append(airlines)
        return [_quote("missy", carrier="CX", price=500, route=route,
                       cabin=cabin)]


def test_last_misses_make_the_poll_partial(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    prov = _Misses()
    result = _run(run_poll(conn, app, prov, settings=Settings(), now=NOW,
                           departure_date=D0, routes=("HKG",),
                           cabins=("ECONOMY",)))
    assert result["status"] == "PARTIAL"  # quotes exist, but a gap is known
    assert "HKG/ECONOMY: no TR fare" in result["errors"]


def test_rivals_config_replaces_lcc_reference_list(conn):
    """config.yaml rivals: HKG ECONOMY = [TR] only, BUSINESS = []; routes
    without an entry for the cabin keep the LCC reference list."""
    app = load_config("tests/fixtures/config_3city.yaml")
    assert app.rivals["HKG"]["ECONOMY"] == ["TR"]
    assert app.rivals["HKG"]["BUSINESS"] == []
    prov = _Misses()
    _run(run_poll(conn, app, prov, settings=Settings(), now=NOW,
                  departure_date=D0, routes=("HKG", "PVG", "TYO"),
                  cabins=("ECONOMY", "BUSINESS")))
    seen = prov.seen_airlines  # order: HKG-E, HKG-B, PVG-E, PVG-B, TYO-E, ...
    # full_service set first, then the rival list, de-duplicated in order
    assert seen[0] == ["CX", "SQ", "TR"]     # HKG ECONOMY
    assert seen[1] == ["CX", "SQ"]           # HKG BUSINESS: rivals []
    assert seen[2] == ["SQ", "MU", "HO", "CX", "TR", "9C"]  # PVG ECONOMY
    assert seen[4] == ["SQ", "JL", "NH", "CX", "TR", "ZG"]  # TYO ECONOMY


def test_full_service_falls_back_to_primary_when_route_missing(conn):
    """A route with no full_service entry prices only the primary carrier
    (plus the rival list), exactly like the pre-full_service behaviour."""
    app = load_config("tests/fixtures/config_3city.yaml").model_copy(
        update={"full_service": {}})
    prov = _Misses()
    _run(run_poll(conn, app, prov, settings=Settings(), now=NOW,
                  departure_date=D0, routes=("HKG",), cabins=("ECONOMY",)))
    assert prov.seen_airlines[0] == ["CX", "TR"]


def test_full_service_rivals_merge_dedupes_keeping_order(conn):
    """A code in both the full-service set and the rival list appears once,
    at its first position."""
    app = load_config("tests/fixtures/config_3city.yaml").model_copy(update={
        "full_service": {"HKG": ["CX", "TR"]},
    })
    prov = _Misses()
    _run(run_poll(conn, app, prov, settings=Settings(), now=NOW,
                  departure_date=D0, routes=("HKG",), cabins=("ECONOMY",)))
    assert prov.seen_airlines[0] == ["CX", "TR"]  # TR not duplicated


def test_rivals_falls_back_to_lcc_reference_list(conn):
    """No rivals entry for the route -> lcc_reference_carriers, appended to
    the configured full-service set."""
    app = load_config("tests/fixtures/config_3city.yaml").model_copy(update={
        "full_service": {"HKG": ["CX"]}, "rivals": {},
    })
    prov = _Misses()
    _run(run_poll(conn, app, prov, settings=Settings(), now=NOW,
                  departure_date=D0, routes=("HKG",), cabins=("ECONOMY",)))
    assert prov.seen_airlines[0] == ["CX", "TR", "ZG", "9C"]


# ------------------------------------------- empty-route retry (one shot) --


class _EmptyThenQuotes(FlightProvider):
    """First fares call per route/cabin is empty; the retry returns quotes."""
    name = "emptythen"

    def __init__(self):
        self.calls = 0

    async def fetch_calendar(self, route, cabin, dep, ret, stay_days=12):
        return []

    async def fetch_route_fares(self, route, cabin, dep, ret, airlines=None):
        self.calls += 1
        if self.calls <= 6:  # first pass: every pair empty
            return []
        return [_quote(self.name, carrier="CX", price=450, route=route,
                       cabin=cabin)]


def test_empty_route_retry_recovers_to_success(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    prov = _EmptyThenQuotes()
    result = _run(run_poll(conn, app, prov, settings=Settings(), now=NOW,
                           departure_date=D0))
    # 6 empty first-pass calls + 6 retry calls, all recovered
    assert prov.calls == 12
    assert result["status"] == "SUCCESS"
    assert result["errors"] == []
    rows = conn.execute(
        "SELECT COUNT(*) FROM fare_snapshots"
        " WHERE carrier_code='CX' AND provider='emptythen'").fetchone()[0]
    assert rows == 6


class _AlwaysEmpty(FlightProvider):
    name = "alwaysempty"

    def __init__(self):
        self.calls = 0

    async def fetch_calendar(self, route, cabin, dep, ret, stay_days=12):
        return [CalendarPoint(departure_date=dep, return_date=ret,
                              price_sgd=500, is_market_low=True)]

    async def fetch_route_fares(self, route, cabin, dep, ret, airlines=None):
        self.calls += 1
        return []


def test_empty_route_retry_still_empty_keeps_errors(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    prov = _AlwaysEmpty()
    result = _run(run_poll(conn, app, prov, settings=Settings(), now=NOW,
                           departure_date=D0, routes=("HKG",),
                           cabins=("ECONOMY",)))
    assert prov.calls == 2  # original + exactly one retry
    assert result["status"] == "FAILED"
    assert any(e == "HKG/ECONOMY: no carrier quotes returned"
               for e in result["errors"])
