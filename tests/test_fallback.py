"""Provider-independence run (2026-12-07, upstream 403 on every Skiplagged
call): fallback wrapper, calendar-failure isolation, mixed-return filter,
provider-scoped price comparisons, and the cabin-blind business calendar.

Offline only: HTTP is mocked with httpx.MockTransport, providers are stubs.
No live calls.
"""
import asyncio
import json
from datetime import date, datetime, timezone

import httpx
import pytest

from app import db
from app.config import Settings, load_config, seed_rows
from app.models import Alert, CalendarPoint, FareQuote
from app.providers.base import (FlightProvider, ProviderUnavailable,
                                RateLimited)
from app.providers.fallback import FallbackProvider
from app.providers.skiplagged import SkiplaggedProvider, _all_trip_codes
from app.services.alerts import evaluate_alerts
from app.services.poller import run_poll

NOW = datetime(2027, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
D0, D1 = date(2027, 1, 13), date(2027, 1, 25)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture()
def conn(tmp_path):
    c = db.get_connection(tmp_path / "t.db")
    db.init_db(c, seed_rows(load_config("tests/fixtures/config_3city.yaml")))
    yield c
    c.close()


def _quote(provider: str, carrier="CX", price=500, route="HKG",
           cabin="ECONOMY", addon=0, full=True) -> FareQuote:
    return FareQuote(
        route=route, origin="SIN", destination=route, carrier_code=carrier,
        carrier_name=f"Air {carrier}", is_full_service=full, cabin=cabin,
        departure_date=D0, return_date=D1, stops=0, duration_minutes=280,
        layover_summary="Nonstop", price_sgd=price, bag_addon_sgd=addon,
        provider=provider)


class _Stub(FlightProvider):
    """Programmable provider: fail N times, then answer with its own name."""

    def __init__(self, name: str, fail_times: int = 0, cal_fail_times: int = 0,
                 cal_provider: str | None = None):
        self.name = name
        self.fail_times = fail_times
        self.cal_fail_times = cal_fail_times
        self.cal_provider = cal_provider
        self.fare_calls = 0
        self.cal_calls = 0

    def _maybe_fail(self, kind: str) -> None:
        if kind == "fare":
            self.fare_calls += 1
            if self.fare_calls <= self.fail_times:
                raise ProviderUnavailable(f"{self.name} down")
        else:
            self.cal_calls += 1
            if self.cal_calls <= self.cal_fail_times:
                raise ProviderUnavailable(f"{self.name} calendar down")

    async def fetch_route_fares(self, route, cabin, dep, ret, airlines=None):
        self._maybe_fail("fare")
        return [_quote(self.name, carrier="CX", price=500, route=route,
                       cabin=cabin)]

    async def fetch_calendar(self, route, cabin, dep, ret, stay_days=12):
        self._maybe_fail("cal")
        return [CalendarPoint(departure_date=dep, return_date=ret,
                              price_sgd=600, is_market_low=True,
                              provider=self.cal_provider or self.name)]


# ------------------------------------------------------- 1) fallback wrapper --

def test_fallback_switches_to_secondary_on_unavailable():
    primary, secondary = _Stub("primary", fail_times=99), _Stub("secondary")
    fb = FallbackProvider(primary, secondary)
    qs = _run(fb.fetch_route_fares("HKG", "ECONOMY", D0, D1))
    assert all(q.provider == "secondary" for q in qs)
    assert primary.fare_calls == 1 and secondary.fare_calls == 1
    # Flag set: the rest of the poll skips the dead primary entirely.
    assert fb._primary_down is True
    qs2 = _run(fb.fetch_route_fares("PVG", "ECONOMY", D0, D1))
    assert all(q.provider == "secondary" for q in qs2)
    assert primary.fare_calls == 1  # never retried within the poll


def test_fallback_reset_clears_flag_and_retries_primary():
    primary = _Stub("primary", fail_times=1)  # fails once, then works
    fb = FallbackProvider(primary, _Stub("secondary"))
    assert all(q.provider == "secondary"
               for q in _run(fb.fetch_route_fares("HKG", "ECONOMY", D0, D1)))
    fb.reset()
    assert fb._primary_down is False
    assert all(q.provider == "primary"
               for q in _run(fb.fetch_route_fares("HKG", "ECONOMY", D0, D1)))
    assert primary.fare_calls == 2


class _EmptyFares(FlightProvider):
    """Answers every fare call with an empty list (no exception)."""

    def __init__(self, name: str = "empty"):
        self.name = name
        self.fare_calls = 0
        self.last_misses = []

    async def fetch_route_fares(self, route, cabin, dep, ret,
                                airlines=None):
        self.fare_calls += 1
        return []

    async def fetch_calendar(self, route, cabin, dep, ret, stay_days=12):
        return []


def test_fallback_empty_primary_uses_secondary_without_benching():
    """An empty list is not an outage: the secondary covers the call, the
    primary-down flag stays unset, and the next call tries the primary
    again."""
    primary = _EmptyFares()
    secondary = _Stub("secondary")
    secondary.last_misses = ["TR"]
    fb = FallbackProvider(primary, secondary)
    qs = _run(fb.fetch_route_fares("HKG", "ECONOMY", D0, D1))
    assert qs and all(q.provider == "secondary" for q in qs)
    assert fb._primary_down is False
    # last_misses describes whoever answered: the secondary
    assert fb.last_misses == ["TR"]
    # next call: the primary is retried (still empty), secondary again
    _run(fb.fetch_route_fares("PVG", "ECONOMY", D0, D1))
    assert primary.fare_calls == 2 and secondary.fare_calls == 2
    assert fb._primary_down is False


def test_fallback_empty_both_returns_empty_list():
    fb = FallbackProvider(_EmptyFares("p"), _EmptyFares("s"))
    assert _run(fb.fetch_route_fares("HKG", "ECONOMY", D0, D1)) == []
    assert fb._primary_down is False


def test_fallback_reraises_rate_limited_and_keeps_primary():
    class _RL(FlightProvider):
        name = "rl"

        async def fetch_route_fares(self, *a, **k):
            raise RateLimited("429", retry_after=60)

        async def fetch_calendar(self, *a, **k):
            raise RateLimited("429", retry_after=60)

    secondary = _Stub("secondary")
    fb = FallbackProvider(_RL(), secondary)
    with pytest.raises(RateLimited):
        _run(fb.fetch_route_fares("HKG", "ECONOMY", D0, D1))
    # A rate limit is not a outage: the secondary is NOT consulted and the
    # primary is NOT benched — the poller's back-off retry owns this.
    assert secondary.fare_calls == 0
    assert fb._primary_down is False


def test_run_poll_resets_fallback_between_polls(conn):
    """The app builds ONE provider at startup; run_poll must reset() it or a
    recovered primary stays benched forever."""
    app = load_config("tests/fixtures/config_3city.yaml")
    primary = _Stub("skiplaggedish", fail_times=99, cal_fail_times=99)  # down poll #1
    fb = FallbackProvider(primary, _Stub("fli"))
    r1 = _run(run_poll(conn, app, fb, settings=Settings(), now=NOW,
                       departure_date=D0, routes=("HKG",),
                       cabins=("ECONOMY",)))
    assert r1["status"] == "SUCCESS"  # fallback answered, no route errors
    provs = {r["provider"] for r in conn.execute(
        "SELECT DISTINCT provider FROM fare_snapshots"
        " WHERE poll_run_id=?", (r1["run_id"],))}
    assert provs == {"fli"}  # stored provider names whoever answered
    primary.fail_times = primary.cal_fail_times = 0  # primary recovers
    r2 = _run(run_poll(conn, app, fb, settings=Settings(), now=NOW,
                       departure_date=D0, routes=("HKG",),
                       cabins=("ECONOMY",)))
    assert r2["status"] == "SUCCESS"
    # Poll #1 benched the primary after one failed calendar call; poll #2
    # had to try it again thanks to the reset() at poll start.
    assert primary.cal_calls == 2 and primary.fare_calls == 1
    provs2 = {r["provider"] for r in conn.execute(
        "SELECT DISTINCT provider FROM fare_snapshots"
        " WHERE poll_run_id=?", (r2["run_id"],))}
    assert "skiplaggedish" in provs2


# --------------------------------------- 2) calendar failure spares the route --

def test_calendar_failure_does_not_kill_the_route(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    p = _Stub("stub", cal_fail_times=99)  # calendar always down, fares fine
    result = _run(run_poll(conn, app, p, settings=Settings(), now=NOW,
                           departure_date=D0, routes=("HKG",),
                           cabins=("ECONOMY",)))
    assert result["status"] == "PARTIAL"  # quotes exist, errors exist
    assert any("HKG/ECONOMY: calendar unavailable" in e
               for e in result["errors"])
    mkt = conn.execute(
        "SELECT COUNT(*) FROM fare_snapshots WHERE poll_run_id=?"
        " AND carrier_code='MKT'", (result["run_id"],)).fetchone()[0]
    quotes = conn.execute(
        "SELECT COUNT(*) FROM fare_snapshots WHERE poll_run_id=?"
        " AND carrier_code='CX'", (result["run_id"],)).fetchone()[0]
    assert mkt == 0 and quotes == 1


# ------------------------------------------- 3) mixed-return airline filter --

def _flight(fid: str, amount: float, airlines: str = "Cathay Pacific") -> dict:
    return {"id": fid, "price": {"amount": amount}, "airlines": airlines,
            "attributes": ["standard"], "layovers": 0, "duration": "5h",
            "deepLink": "https://example.invalid/dl"}


def test_all_trip_codes_reads_outbound_and_return():
    f = {"id": "SIN-HKG-2027-01-13-2027-01-25-trip=CX714,AK236-TR455"}
    assert _all_trip_codes(f) == ["CX", "AK", "TR"]  # codes, flight numbers dropped


def test_mixed_return_row_is_dropped_under_airline_filter():
    payload = {"flights": [
        _flight("SIN-HKG-2027-01-13-2027-01-25-trip=CX714,AK236-TR455", 500),
        _flight("SIN-HKG-2027-01-13-2027-01-25-trip=CX716,CX938", 600),
    ]}
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0",
                                             "id": body.get("id"),
                                             "result": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body.get("id"),
                       "result": {"content": [{"type": "text",
                                               "text": json.dumps(payload)}]}})

    p = SkiplaggedProvider(destinations={"HKG": ["HKG"]},
                           transport=httpx.MockTransport(handler))
    # CX filter: the CX714/AK236-TR455 row is CX outbound but AK/TR return —
    # it must be dropped, the pure-CX row kept.
    qs = _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1, airlines=["CX"]))
    assert [q.carrier_code for q in qs] == ["CX"]
    assert qs[0].price_sgd == 600
    # With every code of both legs wanted, both rows stay and the fare is
    # still named by the OUTBOUND's first code (CX, not AK).
    qs2 = _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1,
                                   airlines=["CX", "AK", "TR"]))
    assert [q.carrier_code for q in qs2] == ["CX", "CX"]
    assert [q.price_sgd for q in qs2] == [500, 600]


# ------------------------------------- 5) never compare prices across providers --

def test_prior_snapshot_price_filters_on_provider(conn):
    rid = db.insert_poll_run(conn)
    db.insert_snapshots(conn, [(rid, "2027-01-10T04:00:00Z", "HKG", "SIN",
                                "HKG", "CX", "Cathay", 1, "ECONOMY",
                                D0.isoformat(), D1.isoformat(), 12, 0, 280,
                                "Nonstop", 1000, 0, 1, None, "skiplagged")])
    got = db.prior_snapshot_price(conn, rid, "HKG", "ECONOMY", "CX",
                                  D0.isoformat(), D1.isoformat())
    assert got == 1000  # no provider given: unfiltered, as before
    assert db.prior_snapshot_price(conn, rid, "HKG", "ECONOMY", "CX",
                                   D0.isoformat(), D1.isoformat(),
                                   provider="skiplagged") == 1000
    assert db.prior_snapshot_price(conn, rid, "HKG", "ECONOMY", "CX",
                                   D0.isoformat(), D1.isoformat(),
                                   provider="fli") is None


def test_provider_switch_neither_fires_nor_masks_a_drop(tmp_path):
    """Prior run: skiplagged CX 1000. New run: fli CX 800. The S$200 'drop'
    is a price-basis change, not a promo: no PROMO_DROP may fire."""
    conn = db.get_connection(tmp_path / "t.db")
    db.init_db(conn, seed_rows(load_config("tests/fixtures/config_3city.yaml")))
    th = db.get_thresholds(conn)
    prior = db.insert_poll_run(conn)
    db.insert_snapshots(conn, [(prior, "2027-01-10T04:00:00Z", "HKG", "SIN",
                                "HKG", "CX", "Cathay", 1, "ECONOMY",
                                D0.isoformat(), D1.isoformat(), 12, 0, 280,
                                "Nonstop", 1000, 0, 1, None, "skiplagged")])
    db.finish_poll_run(conn, prior, "SUCCESS")
    fired = evaluate_alerts(conn, [_quote("fli", price=800)], "CX", th,
                            prior_run_id=prior, now=NOW)
    assert fired == []  # 800 is above the S$400 target and no fli baseline
    conn.close()


def test_same_provider_drop_still_fires(tmp_path):
    conn = db.get_connection(tmp_path / "t.db")
    db.init_db(conn, seed_rows(load_config("tests/fixtures/config_3city.yaml")))
    th = db.get_thresholds(conn)
    prior = db.insert_poll_run(conn)
    db.insert_snapshots(conn, [(prior, "2027-01-10T04:00:00Z", "HKG", "SIN",
                                "HKG", "CX", "Cathay", 1, "ECONOMY",
                                D0.isoformat(), D1.isoformat(), 12, 0, 280,
                                "Nonstop", 1000, 0, 1, None, "skiplagged")])
    db.finish_poll_run(conn, prior, "SUCCESS")
    fired = evaluate_alerts(conn, [_quote("skiplagged", price=800)], "CX", th,
                            prior_run_id=prior, now=NOW)
    promo = [a for a in fired if a.reason == "PROMO_DROP"]
    assert len(promo) == 1
    assert promo[0].prev_price_sgd == 1000 and promo[0].new_price_sgd == 800
    conn.close()


# ------------------------- 6) skiplagged BUSINESS calendar is the economy curve --

def test_business_skiplagged_calendar_points_are_not_stored(conn):
    app = load_config("tests/fixtures/config_3city.yaml")
    # A provider that answers calendars as skiplagged would: cabin-blind,
    # provider tagged "skiplagged". Fares are fine.
    p = _Stub("auto", cal_provider="skiplagged")
    result = _run(run_poll(conn, app, p, settings=Settings(), now=NOW,
                           departure_date=D0, routes=("HKG",),
                           cabins=("ECONOMY", "BUSINESS")))
    assert result["status"] == "SUCCESS"
    rows = conn.execute(
        "SELECT cabin, COUNT(*) n FROM fare_snapshots"
        " WHERE poll_run_id=? AND carrier_code='MKT' GROUP BY cabin",
        (result["run_id"],)).fetchall()
    by_cabin = {r["cabin"]: r["n"] for r in rows}
    assert by_cabin == {"ECONOMY": 1}  # BUSINESS curve dropped, ECONOMY kept