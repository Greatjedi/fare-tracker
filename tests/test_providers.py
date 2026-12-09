"""M2: providers. Mock is deterministic; HTTP is always mocked (no network)."""
import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

from app.providers.base import ProviderUnavailable, RateLimited
from app.providers.fli import FliProvider
from app.providers.mock import MockProvider
from app.providers.serpapi import SerpApiProvider
from app.providers.skiplagged import SkiplaggedProvider

FIX = Path(__file__).parent / "fixtures"
D0, D1 = date(2027, 1, 13), date(2027, 1, 25)


def _run(coro):
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_mock_deterministic():
    p1, p2 = MockProvider(), MockProvider()
    q1 = _run(p1.fetch_route_fares("HKG", "ECONOMY", D0, D1))
    q2 = _run(p2.fetch_route_fares("HKG", "ECONOMY", D0, D1))
    assert [q.model_dump() for q in q1] == [q.model_dump() for q in q2]


def test_mock_shape_and_lcc_bags():
    p = MockProvider()
    qs = _run(p.fetch_route_fares("TYO", "BUSINESS", D0, D1))
    assert 3 <= len(qs) <= 5
    codes = {q.carrier_code for q in qs}
    assert "CX" in codes
    lcc = [q for q in qs if not q.is_full_service]
    assert lcc and all(q.bag_addon_sgd > 0 for q in lcc)
    assert all(q.provider == "mock" for q in qs)


def test_mock_calendar_curve():
    p = MockProvider()
    cal = _run(p.fetch_calendar("HKG", "ECONOMY", D0, D1))
    assert len(cal) == 60
    assert all(c.is_market_low and c.carrier_code is None for c in cal)
    assert cal[0].return_date == date(2027, 1, 25)  # stay_days 12
    assert len({c.price_sgd for c in cal}) > 1  # not a flat line


# ------------------------------------------------------- mock MCP endpoint --

def _mcp_transport(payload=None, *, status=200, sse=False,
                   tool_error_text=None, session_id="sess-123", seen=None):
    """httpx.MockTransport that speaks the Streamable-HTTP MCP handshake:
    initialize (echoes a session id), notifications/initialized, tools/call
    answering with `payload` as the tool's text content — or `tool_error_text`
    as an isError result, or an HTTP `status` for every call."""
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if seen is not None:
            seen.append((method, dict(request.headers)))
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json",
                         "Mcp-Session-Id": session_id},
                json={"jsonrpc": "2.0", "id": body.get("id"),
                      "result": {"protocolVersion": "2025-06-18"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            if status != 200:
                return httpx.Response(status, text="upstream failure")
            if tool_error_text is not None:
                result = {"isError": True,
                          "content": [{"type": "text",
                                       "text": tool_error_text}]}
            else:
                result = {"content": [{"type": "text",
                                       "text": json.dumps(payload)}]}
            msg = {"jsonrpc": "2.0", "id": body.get("id"), "result": result}
            if sse:
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    text=f"event: message\ndata: {json.dumps(msg)}\n\n")
            return httpx.Response(200, headers={"Content-Type":
                                                "application/json"}, json=msg)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_skiplagged_search_parses_real_payload():
    """The fixture is a real captured payload: `airlines` is a display string,
    `duration` is '3h 55m', and a virtual interline shows CX in the display
    name while being two separate tickets."""
    payload = json.loads((FIX / "skiplagged_search.json").read_text())
    p = SkiplaggedProvider(destinations={"HKG": ["HKG"]},
                           carrier_names={"CX": "Cathay Pacific", "TR": "Scoot"},
                           lcc_carriers=["TR"],
                           transport=_mcp_transport(payload))
    # The airline filter checks ALL codes on BOTH legs, and every kept row
    # here carries TR121 on the return, so TR must be in the wanted set.
    qs = _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1,
                                  airlines=["CX", "TR"]))
    # The TR892-CX495 and SL105-CX752 combos are virtual interlines: dropped.
    assert [q.carrier_code for q in qs] == ["CX", "CX"]
    first = qs[0]
    assert first.is_full_service and first.stops == 0
    assert first.duration_minutes == 235          # "3h 55m"
    assert first.price_sgd == 899                 # 899.34 rounded
    assert first.carrier_name == "Cathay Pacific"
    assert first.booking_url


def test_skiplagged_search_without_airline_filter_keeps_single_carrier_only():
    payload = json.loads((FIX / "skiplagged_search.json").read_text())
    p = SkiplaggedProvider(destinations={"HKG": ["HKG"]},
                           transport=_mcp_transport(payload))
    qs = _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1))
    assert {q.carrier_code for q in qs} == {"CX"}   # interlines still excluded


def test_skiplagged_calendar_parses_fixture():
    payload = json.loads((FIX / "skiplagged_calendar.json").read_text())
    p = SkiplaggedProvider(destinations={"HKG": ["HKG"]},
                           transport=_mcp_transport(payload))
    cal = _run(p.fetch_calendar("HKG", "ECONOMY", D0, D1))
    assert [c.price_sgd for c in cal] == [388, 391, 363, 477]
    assert all(c.is_market_low and c.carrier_code is None for c in cal)
    # the payload's own return date is used, not departure + stay_days
    assert cal[0].departure_date == date(2027, 1, 10)
    assert cal[0].return_date == date(2027, 1, 22)


def test_skiplagged_rate_limit():
    """isError result carrying the Cloudflare 1015 text -> RateLimited."""
    p = SkiplaggedProvider(
        transport=_mcp_transport(
            tool_error_text="Error 1015: You are being rate limited"),
        max_retries=0)
    with pytest.raises(RateLimited):
        _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1))


def test_skiplagged_http_429_is_rate_limited():
    p = SkiplaggedProvider(transport=_mcp_transport(status=429),
                           max_retries=0)
    with pytest.raises(RateLimited):
        _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1))


def test_skiplagged_http_403_is_provider_unavailable():
    p = SkiplaggedProvider(transport=_mcp_transport(status=403),
                           max_retries=0)
    with pytest.raises(ProviderUnavailable):
        _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1))


def test_skiplagged_tool_error_403_is_provider_unavailable():
    p = SkiplaggedProvider(
        transport=_mcp_transport(tool_error_text="HTTP 403 forbidden"),
        max_retries=0)
    with pytest.raises(ProviderUnavailable):
        _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1))


def test_skiplagged_sse_response_parsed():
    """The endpoint answers text/event-stream: the JSON-RPC response is on a
    data: line and must still be parsed."""
    payload = json.loads((FIX / "skiplagged_calendar.json").read_text())
    p = SkiplaggedProvider(destinations={"HKG": ["HKG"]},
                           transport=_mcp_transport(payload, sse=True))
    cal = _run(p.fetch_calendar("HKG", "ECONOMY", D0, D1))
    assert [c.price_sgd for c in cal] == [388, 391, 363, 477]


def test_skiplagged_forwards_session_id_header():
    seen: list = []
    payload = {"chart": {"points": []}}
    p = SkiplaggedProvider(
        destinations={"HKG": ["HKG"]},
        transport=_mcp_transport(payload, session_id="sess-abc", seen=seen))
    _run(p.fetch_calendar("HKG", "ECONOMY", D0, D1))
    calls = [(m, h) for m, h in seen if m != "initialize"]
    assert calls, "handshake did not run"
    assert all(h.get("mcp-session-id") == "sess-abc" for _, h in calls)
    methods = [m for m, _ in seen]
    assert methods[:3] == ["initialize", "notifications/initialized",
                           "tools/call"]


def test_fli_calendar_parses_date_list_and_retry():
    """Real shape: dates[].date is a [departure, return] LIST; sort_by_price
    must be sent. First call empty, retry succeeds."""
    dates = json.loads((FIX / "fli_dates_real.json").read_text())
    calls = []

    async def _fake(tool, args):
        calls.append((tool, args))
        return dates if len(calls) > 1 else {"success": True, "dates": []}

    p = FliProvider(destinations={"HKG": ["HKG"]},
                    retry_delay=0, call_spacing=0)
    p._call = _fake
    cal = _run(p.fetch_calendar("HKG", "ECONOMY", date(2026, 12, 20),
                                date(2027, 1, 1), stay_days=12))
    assert len(calls) == 2 and calls[0][0] == "search_dates"
    args = calls[0][1]
    assert args["sort_by_price"] is True and args["is_round_trip"] is True
    assert args["trip_duration"] == 12 and args["cabin_class"] == "ECONOMY"
    assert args["currency"] == "SGD" and args["start_date"] == "2026-12-20"
    # Real rows: date[0] is the departure, date[1] the return (12 days apart).
    assert cal[0].departure_date == date(2027, 1, 11)
    assert cal[0].return_date == date(2027, 1, 23)
    assert cal[0].price_sgd == 353 and cal[0].provider == "fli"
    assert all(c.is_market_low and c.carrier_code is None for c in cal)


def test_fli_calendar_empty_twice_raises():
    async def _fake(tool, args):
        return {"success": True, "dates": []}

    p = FliProvider(retry_delay=0, call_spacing=0)
    p._call = _fake
    with pytest.raises(ProviderUnavailable, match="fli calendar empty"):
        _run(p.fetch_calendar("HKG", "ECONOMY", D0, D1))


def test_fli_per_airline_single_day_price_and_one_way_details():
    """ECONOMY, carriers CX then SQ: one single-day search_dates each (only
    the departure-date row counts), then one one-way search_flights each for
    routing. One-way prices are NEVER summed into the round trip."""
    dep, ret = "2026-12-21", "2027-01-02"
    calls = []

    async def _fake(tool, args):
        calls.append((tool, args))
        if tool == "search_dates":
            code = args["airlines"][0]
            rows = [{"date": ["2026-12-20T00:00:00", "2027-01-01T00:00:00"],
                     "price": 100, "currency": "SGD"},   # wrong day: ignored
                    {"date": [f"{dep}T00:00:00", f"{ret}T00:00:00"],
                     "price": 500 if code == "CX" else 620,
                     "currency": "SGD"}]
            return {"success": True, "dates": rows}
        code = args["airlines"][0]
        return {"success": True, "flights": _oneway_rows(code)}

    p = FliProvider(destinations={"HKG": ["HKG"]},
                    carrier_names={"CX": "Cathay Pacific", "TR": "Scoot"},
                    lcc_carriers=["TR"], call_spacing=0)
    p._call = _fake
    qs = _run(p.fetch_route_fares("HKG", "ECONOMY", date(2026, 12, 21),
                                  date(2027, 1, 2), airlines=["CX", "TR"]))
    # One search_dates (single-day) + one search_flights (one-way) per code.
    assert [(t, a["airlines"]) for t, a in calls] == [
        ("search_dates", ["CX"]), ("search_flights", ["CX"]),
        ("search_dates", ["TR"]), ("search_flights", ["TR"])]
    assert calls[0][1]["start_date"] == calls[0][1]["end_date"] == dep
    assert calls[0][1]["trip_duration"] == 12
    assert calls[1][1].get("return_date") is None  # one-way details call
    assert [q.price_sgd for q in qs] == [500, 620]  # calendar prices, not legs
    assert [q.carrier_code for q in qs] == ["CX", "TR"]
    cx = qs[0]
    assert cx.carrier_name == "Cathay Pacific" and cx.is_full_service
    assert not qs[1].is_full_service  # TR is an LCC
    # Cheapest clean one-way row (480) is the single leg 06:00 -> 07:10:
    # nonstop, 70 minutes. The 1-stop 900-minute row is dearer.
    assert qs[1].stops == 0 and qs[1].duration_minutes == 70
    assert qs[1].layover_summary == "Nonstop"
    assert qs[1].booking_url.startswith(
        "https://www.google.com/travel/flights?q=") and "TR" in qs[1].booking_url
    assert all(q.provider == "fli" for q in qs)
    assert p.last_misses == []


def _oneway_rows(code, prices=(620, 480)):
    """Two clean one-way rows for `code` plus a mixed-carrier row that must
    be rejected by the all-legs filter."""
    def leg(a0, t0, t1, c=code):
        return {"departure_airport": "A", "arrival_airport": "B",
                "departure_time": t0, "arrival_time": t1, "duration": 70,
                "airline": c, "airline_code": c, "flight_number": "1"}
    mixed = {"price": 10, "currency": "SGD", "legs": [
        leg("A", "2026-12-21T08:00:00", "2026-12-21T09:10:00", code),
        leg("B", "2026-12-21T10:00:00", "2026-12-21T11:10:00", "AK")]}
    return [
        {"price": prices[0], "currency": "SGD",
         "legs": [leg("A", "2026-12-21T20:15:00", "2026-12-21T21:25:00")]},
        mixed,
        {"price": prices[1], "currency": "SGD",
         "legs": [leg("A", "2026-12-21T06:00:00", "2026-12-21T07:10:00")]},
    ]


def test_fli_business_best_effort_round_trip():
    """No calendar price; BUSINESS falls back to one round-trip
    search_flights and accepts the cheapest row whose legs are ALL that
    carrier. ECONOMY gets no such fallback."""
    dep, ret = date(2026, 12, 21), date(2027, 1, 2)
    calls = []

    async def _fake(tool, args):
        calls.append((tool, args))
        if tool == "search_dates":
            return {"success": True, "dates": []}
        if args.get("return_date"):
            return {"success": True, "flights": [
                {"price": 3000, "currency": "SGD",
                 "legs": [{"airline_code": "CX", "departure_time": "2026-12-21T10:00:00",
                           "arrival_time": "2026-12-21T14:00:00"},
                          {"airline_code": "CX", "departure_time": "2027-01-02T18:00:00",
                           "arrival_time": "2027-01-02T23:00:00"}]},
                {"price": 10, "currency": "SGD", "legs": [  # mixed: rejected
                    {"airline_code": "CX", "departure_time": "2026-12-21T10:00:00",
                     "arrival_time": "2026-12-21T14:00:00"},
                    {"airline_code": "TR", "departure_time": "2027-01-02T18:00:00",
                     "arrival_time": "2027-01-03T00:00:00"}]},
                {"price": 3500, "currency": "SGD",
                 "legs": [{"airline_code": "CX", "departure_time": "2026-12-21T09:00:00",
                           "arrival_time": "2026-12-21T15:00:00"}]},
            ]}
        # One-way details call: two clean CX legs (1-stop routing).
        return {"success": True, "flights": _oneway_rows("CX")}

    p = FliProvider(destinations={"HKG": ["HKG"]},
                    carrier_names={"CX": "Cathay Pacific"}, retry_delay=0,
                    call_spacing=0)
    p._call = _fake
    qs = _run(p.fetch_route_fares("HKG", "BUSINESS", dep, ret,
                                  airlines=["CX"]))
    assert len(qs) == 1 and qs[0].price_sgd == 3000  # cheapest all-CX row
    # Routing comes from the one-way details call (cheapest clean CX row =
    # 2 legs); the round-trip legs are only the fallback when details are
    # empty.
    assert qs[0].stops == 0 and qs[0].layover_summary == "Nonstop"
    rt_calls = [a for t, a in calls if t == "search_flights"
                and a.get("return_date")]
    assert rt_calls and rt_calls[0]["airlines"] == ["CX"]
    assert p.last_misses == []


def test_fli_business_rt_legs_used_when_details_empty():
    """One-way details come back empty: the round-trip row's own legs are
    the best available routing truth, not 'Unknown'."""
    async def _fake(tool, args):
        if tool == "search_dates":
            return {"success": True, "dates": []}
        if args.get("return_date"):
            return {"success": True, "flights": [
                {"price": 3000, "currency": "SGD",
                 "legs": [{"airline_code": "CX",
                           "departure_time": "2026-12-21T10:00:00",
                           "arrival_time": "2026-12-21T14:00:00"},
                          {"airline_code": "CX",
                           "departure_time": "2027-01-02T18:00:00",
                           "arrival_time": "2027-01-02T23:00:00"}]}]}
        return {"success": True, "flights": []}

    p = FliProvider(destinations={"HKG": ["HKG"]},
                    carrier_names={"CX": "Cathay Pacific"}, retry_delay=0,
                    call_spacing=0)
    p._call = _fake
    q = _run(p.fetch_route_fares("HKG", "BUSINESS", date(2026, 12, 21),
                                 date(2027, 1, 2), airlines=["CX"]))[0]
    # Round-trip legs include the return: only the outbound counts, so a
    # nonstop out + nonstop back is Nonstop (not "1 stop"), 4h outbound.
    assert q.stops == 0 and q.layover_summary == "Nonstop"
    assert q.duration_minutes == 240


def test_fli_empty_twice_records_miss_and_raises_when_all_miss():
    calls = []

    async def _fake(tool, args):
        calls.append(tool)
        return {"success": True, "dates": [], "flights": []}

    p = FliProvider(destinations={"HKG": ["HKG"]},
                    carrier_names={"CX": "Cathay Pacific"}, retry_delay=0,
                    call_spacing=0)
    p._call = _fake
    with pytest.raises(ProviderUnavailable) as exc:
        _run(p.fetch_route_fares("HKG", "ECONOMY", date(2026, 12, 21),
                                  date(2027, 1, 2), airlines=["TR"]))
    assert "TR" in str(exc.value)
    assert p.last_misses == ["TR"]


def test_fli_one_way_only_carrier_never_makes_a_round_trip_quote():
    """A carrier with only one-way search_flights data and no calendar price
    produces NO quote: two one-ways are not a round-trip fare."""
    calls = []

    async def _fake(tool, args):
        calls.append((tool, args))
        if tool == "search_dates":
            return {"success": True, "dates": []}
        return {"success": True, "flights": _oneway_rows("9C")}

    p = FliProvider(destinations={"PVG": ["PVG", "SHA"]},
                    carrier_names={"9C": "Spring Airlines"},
                    lcc_carriers=["9C"], retry_delay=0, call_spacing=0)
    p._call = _fake
    with pytest.raises(ProviderUnavailable):
        _run(p.fetch_route_fares("PVG", "ECONOMY", date(2026, 12, 21),
                                  date(2027, 1, 2), airlines=["9C"]))
    assert p.last_misses == ["9C"]


def test_fli_unknown_routing_when_details_empty():
    async def _fake(tool, args):
        if tool == "search_dates":
            return {"success": True, "dates": [
                {"date": ["2026-12-21T00:00:00", "2027-01-02T00:00:00"],
                 "price": 400, "currency": "SGD"}]}
        return {"success": True, "flights": []}

    p = FliProvider(destinations={"HKG": ["HKG"]},
                    carrier_names={"TR": "Scoot"}, lcc_carriers=["TR"],
                    call_spacing=0)
    p._call = _fake
    q = _run(p.fetch_route_fares("HKG", "ECONOMY", date(2026, 12, 21),
                                 date(2027, 1, 2), airlines=["TR"]))[0]
    assert q.stops == -1 and q.duration_minutes == 0
    assert q.layover_summary == "Unknown routing"


class _FakeSearch:
    """Stands in for fli.search.SearchDates()/SearchFlights()."""

    def __init__(self, exc=None, results=None):
        self.exc, self.results = exc, results

    def search(self, *a, **k):
        if self.exc is not None:
            raise self.exc
        return self.results


def test_fli_maps_429_to_rate_limited(monkeypatch):
    from fli.search.exceptions import SearchHTTPError
    monkeypatch.setattr(
        "app.providers.fli.SearchDates",
        lambda: _FakeSearch(exc=SearchHTTPError("too many", status_code=429)))
    p = FliProvider(max_retries=0, call_spacing=0)
    with pytest.raises(RateLimited):
        _run(p.fetch_calendar("HKG", "ECONOMY", D0, D1))


def test_fli_maps_other_errors_to_provider_unavailable(monkeypatch):
    from fli.search.exceptions import SearchClientError, SearchHTTPError
    monkeypatch.setattr(
        "app.providers.fli.SearchDates",
        lambda: _FakeSearch(exc=SearchHTTPError("boom", status_code=503)))
    p = FliProvider(max_retries=0, call_spacing=0)
    with pytest.raises(ProviderUnavailable):
        _run(p.fetch_calendar("HKG", "ECONOMY", D0, D1))
    monkeypatch.setattr(
        "app.providers.fli.SearchDates",
        lambda: _FakeSearch(exc=SearchClientError("dns down")))
    p2 = FliProvider(max_retries=0, call_spacing=0)
    with pytest.raises(ProviderUnavailable):
        _run(p.fetch_range("HKG", "ECONOMY", "CX", D0, D1, 12))


def test_fli_run_search_dates_serializes_mcp_shape(monkeypatch):
    """_run_tool must return the MCP-tool dict shape: dates[].date is a list
    of ISO strings, price/currency carried through, sorted when asked."""
    class _DP:
        def __init__(self, dates, price):
            self.date = tuple(dates)
            self.price = price
            self.currency = "SGD"
            self.return_date = None

    rows = [_DP([datetime(2027, 1, 20), datetime(2027, 2, 1)], 500),
            _DP([datetime(2027, 1, 11), datetime(2027, 1, 23)], 353)]
    monkeypatch.setattr("app.providers.fli.SearchDates",
                        lambda: _FakeSearch(results=rows))
    p = FliProvider()
    data = _run(p._call("search_dates", {
        "origin": "SIN", "destination": "HKG", "start_date": "2027-01-01",
        "end_date": "2027-01-31", "trip_duration": 12, "is_round_trip": True,
        "cabin_class": "ECONOMY", "sort_by_price": True, "currency": "SGD"}))
    assert data["success"] is True and data["count"] == 2
    first = data["dates"][0]  # sorted by price
    assert first["date"] == ["2027-01-11T00:00:00", "2027-01-23T00:00:00"]
    assert first["price"] == 353 and first["currency"] == "SGD"


def test_fli_run_search_flights_serializes_legs(monkeypatch):
    class _Airline:
        name = "_CX"

    class _Leg:
        departure_airport = "SIN"
        arrival_airport = "HKG"
        departure_datetime = datetime(2026, 12, 21, 6, 0)
        arrival_datetime = datetime(2026, 12, 21, 7, 10)
        duration = 70
        airline = _Airline()
        flight_number = "CX601"

    class _Flight:
        price = 480
        currency = "SGD"
        legs = [_Leg()]

    monkeypatch.setattr("app.providers.fli.SearchFlights",
                        lambda: _FakeSearch(results=[_Flight()]))
    p = FliProvider()
    data = _run(p._call("search_flights", {
        "origin": "SIN", "destination": "HKG",
        "departure_date": "2026-12-21", "airlines": ["CX"],
        "cabin_class": "ECONOMY", "sort_by": "CHEAPEST", "passengers": 1,
        "currency": "SGD"}))
    assert data["success"] is True and data["count"] == 1
    row = data["flights"][0]
    assert row["price"] == 480
    leg = row["legs"][0]
    assert leg["airline_code"] == "CX"  # leading underscore stripped
    assert leg["departure_time"] == "2026-12-21T06:00:00"
    assert leg["arrival_time"] == "2026-12-21T07:10:00"
    assert leg["duration"] == 70


def test_fli_fetch_range_parses_rows_and_falls_back_to_stay():
    """One search_dates per carrier window; date[0]/date[1] parsed, a row
    without its return falls back to departure + stay_days. Empty -> []."""
    calls = []

    async def _fake(tool, args):
        calls.append((tool, args))
        return {"success": True, "dates": [
            {"date": ["2027-06-14T00:00:00", "2027-06-26T00:00:00"],
             "price": 342, "currency": "SGD"},
            {"date": ["2027-07-01T00:00:00"],  # no return -> stay fallback
             "price": 410},
            {"price": 99},                     # no date -> skipped
        ]}

    p = FliProvider(destinations={"TYO": ["NRT", "HND"]}, retry_delay=0,
                    call_spacing=0)
    p._call = _fake
    out = _run(p.fetch_range("TYO", "ECONOMY", "NH", date(2027, 6, 1),
                             date(2027, 7, 30), stay_days=12))
    assert out == [(date(2027, 6, 14), date(2027, 6, 26), 342),
                   (date(2027, 7, 1), date(2027, 7, 13), 410)]
    assert len(calls) == 1 and calls[0][0] == "search_dates"
    args = calls[0][1]
    assert args["airlines"] == ["NH"] and args["destination"] == "NRT,HND"
    assert args["start_date"] == "2027-06-01" and args["end_date"] == "2027-07-30"
    assert args["trip_duration"] == 12 and args["sort_by_price"] is True


def test_fli_fetch_range_empty_is_not_an_error():
    async def _fake(tool, args):
        return {"success": True, "dates": []}

    p = FliProvider(retry_delay=0, call_spacing=0)
    p._call = _fake
    assert _run(p.fetch_range("HKG", "ECONOMY", "CX", date(2027, 6, 1),
                              date(2027, 7, 30), 12)) == []


def test_fli_default_call_spacing_is_eight_seconds():
    assert FliProvider().call_spacing == 8.0


def test_settings_fli_spacing_default_and_env(monkeypatch):
    from app.config import Settings
    assert Settings().fli_call_spacing_seconds == 8.0
    monkeypatch.setenv("FLI_CALL_SPACING_SECONDS", "3")
    assert Settings().fli_call_spacing_seconds == 3.0


def test_build_provider_passes_fli_spacing():
    from app.cli import build_provider
    from app.config import Settings, load_config
    app = load_config("tests/fixtures/config_3city.yaml")
    settings = Settings(fli_call_spacing_seconds=2.5)
    fli = build_provider(settings, app, "fli")
    assert fli.call_spacing == 2.5
    auto = build_provider(settings, app, "auto")
    assert auto.secondary.call_spacing == 2.5


def test_serpapi_inert_without_key():
    p = SerpApiProvider(api_key=None)
    with pytest.raises(ProviderUnavailable):
        _run(p.fetch_route_fares("HKG", "ECONOMY", D0, D1))
