"""Google Flights via the `flights` library (import name `fli`), in-process.

Pure Python since 2026-12-09: no Node, no subprocess. `_call(tool, args)`
is the internal seam — it builds the same request objects the fli MCP server
builds from those tool arguments (fli.core parsers/builders -> fli.models
filters -> fli.search.SearchDates / SearchFlights), runs the blocking search
in a worker thread, and returns a dict shaped like the MCP tool output
(`{"dates": [...]}` / `{"flights": [...]}`) so all parsing above it is
unchanged.

Behaviour kept from the 2026-12-07 rewrite, verified by hand:

- `search_dates` needs `sort_by_price: true` or it returns nothing. Its
  `dates[].date` is a LIST: [departure, return] for round trips, a
  1-element list for one-way. Fixture: tests/fixtures/fli_dates_real.json.
- Per-airline round-trip PRICE comes from a single-day search_dates call
  (start == end == departure date, is_round_trip true, trip_duration = stay,
  airlines [code]).
- `search_flights` one-way works; round-trip currently returns 0 rows, so
  round-trip fares are best-effort (business) and one-way legs are used
  only for routing DETAILS. One-way prices are NEVER summed into a round
  trip: that would be two tickets, not one fare.
- Empty results (no error) are the normal fli failure mode for every tool.
"""
from __future__ import annotations

import asyncio
import logging
import urllib.parse
from datetime import date, datetime, timedelta
from typing import Any

from fli.core import (
    build_date_search_segments,
    build_flight_segments,
    parse_airlines,
    parse_cabin_class,
    parse_currency,
    parse_max_stops,
    parse_sort_by,
    resolve_airport,
)
from fli.core.parsers import ParseError
from fli.models import (
    Airline,
    DateSearchFilters,
    FlightSearchFilters,
    PassengerInfo,
    TripType,
)
from fli.models.airline import AIRLINE_NAMES
from fli.search import SearchDates, SearchFlights, SearchHTTPError

from ..models import CalendarPoint, Cabin, FareQuote
from .base import FlightProvider, ProviderUnavailable, RateLimited

RETRYABLE_HINTS = ("1015", "429", "rate limit", "500", "502", "503")

log = logging.getLogger(__name__)


def _resolve_airports(codes: str) -> list:
    airports = [resolve_airport(c.strip()) for c in codes.split(",") if c.strip()]
    if not airports:
        raise ParseError(f"No valid airport codes found in: '{codes}'")
    return airports


def _airline_code(airline: Any) -> str:
    return getattr(airline, "name", str(airline)).lstrip("_")


def _iso(value: Any) -> Any:
    """The MCP tool's JSON output carries datetimes as ISO strings; match it
    so downstream parsing sees exactly the shapes it sees in production."""
    return value.isoformat() if isinstance(value, datetime) else value


def _serialize_leg(leg: Any) -> dict:
    """Same leg shape as the fli MCP server's search_flights tool output."""
    return {
        "departure_airport": leg.departure_airport,
        "arrival_airport": leg.arrival_airport,
        "departure_time": _iso(leg.departure_datetime),
        "arrival_time": _iso(leg.arrival_datetime),
        "duration": leg.duration,
        "airline": leg.airline,
        "airline_code": _airline_code(leg.airline),
        "flight_number": leg.flight_number,
    }


def _serialize_flight(flight: Any, is_round_trip: bool) -> dict:
    """Round-trip results are (outbound, return) tuples: the round-trip
    price rides on the outbound and both journeys' legs are listed."""
    if not isinstance(flight, tuple):
        return {
            "price": flight.price,
            "currency": flight.currency or "USD",
            "legs": [_serialize_leg(leg) for leg in flight.legs],
        }
    segments = list(flight)
    if len(segments) == 2 and is_round_trip:
        outbound, return_flight = segments
        return {
            "price": outbound.price,
            "currency": outbound.currency or "USD",
            "legs": ([_serialize_leg(l) for l in outbound.legs]
                     + [_serialize_leg(l) for l in return_flight.legs]),
        }
    price_segment = segments[-1] if len(segments) > 2 else segments[0]
    return {
        "price": price_segment.price,
        "currency": price_segment.currency or "USD",
        "legs": [_serialize_leg(leg) for seg in segments for leg in seg.legs],
    }


def _serialize_date_result(d: Any) -> dict:
    """`date` is a tuple of datetimes -> list of ISO strings, exactly the
    shape the MCP tool serializes (and what the parsers below expect)."""
    raw = d.date
    if isinstance(raw, (list, tuple)):
        raw = [v.isoformat() if isinstance(v, datetime) else v for v in raw]
    elif isinstance(raw, datetime):
        raw = raw.isoformat()
    return {
        "date": raw,
        "price": d.price,
        "currency": d.currency or "USD",
        "return_date": getattr(d, "return_date", None),
    }


def _outbound(legs, return_date: date):
    """Round-trip legs include the return; keep only legs departing before
    the return date so stops/duration describe the outbound journey."""
    if not legs:
        return legs
    cut = return_date.isoformat()
    return [l for l in legs if str(l.get("departure_time", ""))[:10] < cut]


def _known_airlines(codes: list[str] | None) -> list | None:
    """Airline enum members for `codes`, SKIPPING (with ONE warning) every
    code fli does not know. None/empty -> None. Never raises for unknowns.

    Digit-leading codes resolve under an underscore-prefixed enum member
    ("3K" -> Airline._3K), the same rule as fli.core.parsers.parse_airlines.
    """
    if not codes:
        return None
    known: list = []
    skipped: list[str] = []
    for raw in codes:
        code = str(raw).strip().upper()
        if not code:
            continue
        member = getattr(
            Airline,
            f"_{code}" if code[0].isdigit() else code,
            None)
        if member is None:
            skipped.append(code)
        else:
            known.append(member)
    if skipped:
        log.warning("fli: skipped unknown airline codes: %s",
                    ", ".join(skipped))
    return known or None


def _parse_range_rows(rows: list | None,
                      stay_days: int) -> list[tuple[date, date, int]]:
    """search_dates `dates[]` rows -> (dep, ret, price). `date` is
    [departure, return]; a row without its return falls back to departure
    + stay_days. Shared by fetch_range and fetch_range_any (FT-J8)."""
    out: list[tuple[date, date, int]] = []
    for row in rows or []:
        price = row.get("price")
        raw = row.get("date")
        if price is None or not raw or not isinstance(raw, list) or not raw[0]:
            continue
        dep = date.fromisoformat(str(raw[0])[:10])
        if len(raw) > 1 and raw[1]:
            ret = date.fromisoformat(str(raw[1])[:10])
        else:
            ret = dep + timedelta(days=stay_days)
        out.append((dep, ret, int(price)))
    return out


def _airport_code(value: Any) -> str:
    """Airport enum member or bare string -> its code."""
    return str(getattr(value, "name", value))


def _label_key(info: dict, target_price: int | None) -> tuple:
    """Sort key picking the label to return: closest to the grid price
    when a target is known (ties: cheaper), else cheapest outright."""
    if not target_price:
        return (0, info["price"])
    return (abs(info["price"] - target_price), info["price"])


def _itinerary_info(row: dict, ret: date | None, excl: set[str],
                    max_stops: int, names: dict) -> dict | None:
    """Label dict {code, name, stops, via, price} for one serialized flight
    row, or None when the row is unusable (no price, an excluded airline on
    any leg, or more than `max_stops` stops in a journey). `ret` None =
    one-way row (outbound legs only)."""
    if not row or row.get("price") is None:
        return None
    legs = row.get("legs") or []
    if not legs:
        return None
    if ret is not None:
        out_legs = _outbound(legs, ret)
        ret_legs = legs[len(out_legs):]
        if not out_legs or not ret_legs:
            return None
    else:
        out_legs, ret_legs = legs, []
    codes = [(leg.get("airline_code") or "").upper() for leg in legs]
    if any(code in excl for code in codes):
        return None
    out_stops = max(len(out_legs) - 1, 0)
    ret_stops = max(len(ret_legs) - 1, 0)
    if out_stops > max_stops or ret_stops > max_stops:
        return None
    ordered: list[str] = []
    for code in codes:
        name = names.get(code) or AIRLINE_NAMES.get(code, code)
        if name not in ordered:
            ordered.append(name)
    name = (" + ".join(ordered[:2]) + " + others") if len(ordered) > 2 \
        else " + ".join(ordered)
    via = [_airport_code(leg["departure_airport"]) for leg in out_legs[1:]]
    return {
        "code": legs[0].get("airline_code") or "",
        "name": name,
        "stops": max(out_stops, ret_stops),
        "via": ",".join(via) if via else None,
        "price": int(row["price"]),
    }


class FliProvider(FlightProvider):
    name = "fli"

    def __init__(
        self,
        origin: str = "SIN",
        destinations: dict[str, list[str]] | None = None,
        carrier_names: dict[str, str] | None = None,
        lcc_carriers: list[str] | None = None,
        subprocess_timeout: float = 120,
        max_retries: int = 3,
        checked_bags: int = 0,
        # Tests set both to 0; live polls keep the spacing so the free
        # Google-backed tier is not hammered.
        retry_delay: float = 5.0,
        call_spacing: float = 8.0,
        # Accepts and ignores the retired Node-CLI binary kwarg (compat):
        # callers may still pass it; there is no subprocess anymore.
        **_legacy: object,
    ):
        self.origin = origin
        self.destinations = destinations or {}
        self.carrier_names = carrier_names or {}
        self.lccs = set(lcc_carriers or [])
        self.timeout = subprocess_timeout
        self.max_retries = max_retries
        self.checked_bags = checked_bags
        self.retry_delay = retry_delay
        self.call_spacing = call_spacing
        # Carrier codes the last fetch_route_fares could NOT price, so the
        # poller can surface the gap instead of hiding it.
        self.last_misses: list[str] = []

    # ------------------------------------------------------------------ low level

    async def _call(self, tool: str, args: dict) -> dict:
        if tool not in ("search_dates", "search_flights"):
            raise ProviderUnavailable(f"fli: unknown tool {tool}")
        last_err = "unknown"
        for attempt in range(self.max_retries + 1):
            try:
                data = await asyncio.wait_for(
                    asyncio.to_thread(self._run_tool, tool, args),
                    timeout=self.timeout)
                return _normalize(data)
            except asyncio.TimeoutError as exc:
                raise ProviderUnavailable("fli timed out") from exc
            except Exception as exc:
                text = str(exc)
                last_err = text[:300]
                status = getattr(exc, "status_code", None)
                retryable = (status in (429, 500, 502, 503)
                             or any(h in text.lower() for h in RETRYABLE_HINTS))
                if retryable and attempt < self.max_retries:
                    await asyncio.sleep(2 ** attempt)
                    continue
                if status == 429 or "1015" in text \
                        or "rate limit" in text.lower():
                    raise RateLimited(f"fli rate limited: {last_err}") from exc
                raise ProviderUnavailable(f"fli search failed: {last_err}") \
                    from exc
        raise ProviderUnavailable(f"fli failed after retries: {last_err}")

    # Synchronous: runs in a worker thread via `asyncio.to_thread`.
    def _run_tool(self, tool: str, args: dict) -> dict:
        if tool == "search_dates":
            return self._run_search_dates(args)
        return self._run_search_flights(args)

    @staticmethod
    def _run_search_dates(args: dict) -> dict:
        origins = _resolve_airports(args["origin"])
        destinations = _resolve_airports(args["destination"])
        segments, trip_type = build_date_search_segments(
            origin=origins,
            destination=destinations,
            start_date=args["start_date"],
            trip_duration=args.get("trip_duration"),
            is_round_trip=args.get("is_round_trip", False),
        )
        filters = DateSearchFilters(
            trip_type=trip_type,
            passenger_info=PassengerInfo(adults=args.get("passengers", 1)),
            flight_segments=segments,
            stops=parse_max_stops(args.get("max_stops", "ANY")),
            seat_type=parse_cabin_class(args.get("cabin_class", "ECONOMY")),
            airlines=parse_airlines(args.get("airlines")),
            airlines_exclude=_known_airlines(args.get("exclude_airlines")),
            from_date=args["start_date"],
            to_date=args["end_date"],
            duration=(args.get("trip_duration")
                      if args.get("is_round_trip") else None),
        )
        dates = SearchDates().search(
            filters, currency=parse_currency(args.get("currency")))
        if not dates:
            return {"success": True, "dates": [], "count": 0}
        dates = list(dates)
        if args.get("sort_by_price"):
            dates.sort(key=lambda d: d.price)
        results = [_serialize_date_result(d) for d in dates]
        return {"success": True, "dates": results, "count": len(results)}

    @staticmethod
    def _run_search_flights(args: dict) -> dict:
        origins = _resolve_airports(args["origin"])
        destinations = _resolve_airports(args["destination"])
        segments, trip_type = build_flight_segments(
            origin=origins,
            destination=destinations,
            departure_date=args["departure_date"],
            return_date=args.get("return_date"),
        )
        filters = FlightSearchFilters(
            trip_type=trip_type,
            passenger_info=PassengerInfo(adults=args.get("passengers", 1)),
            flight_segments=segments,
            stops=parse_max_stops(args.get("max_stops", "ANY")),
            seat_type=parse_cabin_class(args.get("cabin_class", "ECONOMY")),
            airlines=parse_airlines(args.get("airlines")),
            airlines_exclude=_known_airlines(args.get("exclude_airlines")),
            sort_by=parse_sort_by(args.get("sort_by", "CHEAPEST")),
        )
        flights = SearchFlights().search(
            filters, currency=parse_currency(args.get("currency")))
        if not flights:
            return {"success": True, "flights": [], "count": 0,
                    "trip_type": trip_type.name}
        is_rt = trip_type == TripType.ROUND_TRIP
        results = [_serialize_flight(f, is_rt) for f in flights]
        return {"success": True, "flights": results, "count": len(results),
                "trip_type": trip_type.name}

    async def _call_spaced(self, tool: str, args: dict) -> dict:
        """`_call` with the inter-call spacing between fli requests."""
        if self.call_spacing > 0:
            await asyncio.sleep(self.call_spacing)
        return await self._call(tool, args)

    async def _call_retry_empty(self, tool: str, args: dict, key: str) -> dict:
        """Call once; an empty (but successful) result waits `retry_delay`
        seconds and is retried exactly once. Still empty: return as-is —
        empty results are the normal fli failure mode, not an exception."""
        data = await self._call_spaced(tool, args)
        if data.get(key):
            return data
        if self.retry_delay > 0:
            await asyncio.sleep(self.retry_delay)
        data = await self._call_spaced(tool, args)
        return data

    # ------------------------------------------------------------------- helpers

    def _dests(self, route: str) -> list[str]:
        return self.destinations.get(route) or [route]

    def _search_dates_args(self, route: str, cabin: Cabin,
                           start: date, end: date, trip_duration: int,
                           airlines: list[str] | None) -> dict:
        # sort_by_price is mandatory: without it search_dates returns [].
        args = {
            "origin": self.origin,
            "destination": ",".join(self._dests(route)),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "trip_duration": int(trip_duration),
            "is_round_trip": True,
            "cabin_class": cabin,
            "sort_by_price": True,
            "currency": "SGD",
        }
        if airlines:
            args["airlines"] = list(airlines)
        return args

    @staticmethod
    def _rows_all_carrier(rows: list, code: str) -> list:
        """Rows whose legs ALL carry `code` (mixed-carrier rows rejected),
        with a price, cheapest first."""
        out = []
        for f in rows or []:
            if f.get("price") is None:
                continue
            legs = f.get("legs") or []
            if not legs or any(
                    (leg.get("airline_code") or "").upper() != code.upper()
                    for leg in legs):
                continue
            out.append(f)
        out.sort(key=lambda f: f["price"])
        return out

    @staticmethod
    def _detail_fields(legs: list) -> tuple[int, int, str]:
        """(stops, duration_minutes, layover_summary) from one-way legs.

        duration = last arrival - first departure when both parse (the true
        door-to-door span incl. layovers), else the sum of leg durations.
        """
        stops = len(legs) - 1
        dur: int | None = None
        try:
            t0 = datetime.fromisoformat(str(legs[0]["departure_time"]))
            t1 = datetime.fromisoformat(str(legs[-1]["arrival_time"]))
            dur = int((t1 - t0).total_seconds() // 60)
        except (KeyError, ValueError, TypeError):
            pass
        if dur is None:
            dur = 0
            for leg in legs:
                try:
                    dur += int(leg["duration"])
                except (KeyError, ValueError, TypeError):
                    pass
        if stops < 0:
            return -1, 0, "Unknown routing"
        return stops, dur, "Nonstop" if stops == 0 else f"{stops} stop"

    # ----------------------------------------------------------------- public API

    async def fetch_calendar(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        stay_days: int = 12,
    ) -> list[CalendarPoint]:
        data = await self._call_retry_empty("search_dates", self._search_dates_args(
            route, cabin, departure_date,
            departure_date + timedelta(days=60), stay_days, None), "dates")
        out: list[CalendarPoint] = []
        for row in data.get("dates", []):
            price = row.get("price")
            raw = row.get("date")
            if price is None or not raw:
                continue
            # Real shape: date is [departure, return?] — a LIST, not a string.
            dates = raw if isinstance(raw, list) else [raw]
            if not dates[0]:
                continue
            dep = date.fromisoformat(str(dates[0])[:10])
            ret = None
            if len(dates) > 1 and dates[1]:
                ret = date.fromisoformat(str(dates[1])[:10])
            out.append(CalendarPoint(
                departure_date=dep,
                return_date=ret or dep + timedelta(days=stay_days),
                price_sgd=int(price), carrier_code=None, is_market_low=True,
                provider=self.name,
            ))
        if not out:
            raise ProviderUnavailable("fli calendar empty")
        return out

    async def fetch_range(
        self, route: str, cabin: Cabin, code: str, start: date, end: date,
        stay_days: int,
    ) -> list[tuple[date, date, int]]:
        """(departure, return, price) rows for one carrier across a window.

        One single-airline round-trip search_dates call (start..end, fixed
        stay). `dates[].date` is [departure, return]; a row without its
        return falls back to departure + stay_days. Empty results are the
        normal far-out fli answer, so [] is not an error. Exceptions
        (ProviderError) propagate for the caller to record.
        """
        data = await self._call_retry_empty("search_dates",
                                            self._search_dates_args(
                                                route, cabin, start, end,
                                                stay_days, [code]), "dates")
        return _parse_range_rows(data.get("dates"), stay_days)

    # ------------------------------------------------- all-airlines scan (FT-J8)

    async def fetch_range_any(
        self, route: str, cabin: Cabin, start: date, end: date,
        stay_days: int, exclude: list[str], max_stops: int,
    ) -> list[tuple[date, date, int]]:
        """Cheapest (dep, ret, price) per date across all airlines except
        `exclude`, <= max_stops stops each way. Same row parsing as
        fetch_range."""
        args = self._search_dates_args(route, cabin, start, end, stay_days,
                                       None)
        args["exclude_airlines"] = list(exclude or [])
        args["max_stops"] = max_stops
        data = await self._call_retry_empty("search_dates", args, "dates")
        return _parse_range_rows(data.get("dates"), stay_days)

    async def identify(
        self, route: str, cabin: Cabin, dep: date, ret: date,
        exclude: list[str], max_stops: int,
        target_price: int | None = None,
    ) -> dict | None:
        """Name the airline behind a grid price: round-trip search_flights
        with the same exclusions/stops, sorted CHEAPEST. Without
        `target_price` the cheapest usable itinerary (no excluded leg on
        either journey, <= max_stops stops each way) wins. With it, the
        itinerary whose price is CLOSEST to the target wins (exact match
        wins; ties: cheaper) and is accepted only within 5 % of the
        target — a farther one is the wrong airline and is rejected.
        Returns {code, name, stops, via, price} or None. Round-trip
        search_flights has returned 0 rows before, so a rejected/empty
        round trip falls back to a ONE-WAY search on `dep` (routing
        truth only): `price` is then None."""
        args = {
            "origin": self.origin,
            "destination": ",".join(self._dests(route)),
            "departure_date": dep.isoformat(),
            "return_date": ret.isoformat(),
            "cabin_class": cabin,
            "exclude_airlines": list(exclude or []),
            "max_stops": max_stops,
            "sort_by": "CHEAPEST",
            "passengers": 1,
            "currency": "SGD",
        }
        data = await self._call_spaced("search_flights", args)
        best = self._label_candidate(data.get("flights"), ret, exclude,
                                     max_stops, target_price)
        if best is not None:
            return best
        one_way = {k: v for k, v in args.items() if k != "return_date"}
        data = await self._call_spaced("search_flights", one_way)
        best = self._label_candidate(data.get("flights"), None, exclude,
                                     max_stops)
        if best is not None:
            best["price"] = None
        return best

    def _label_candidate(self, rows: list | None, ret: date | None,
                         exclude: list[str], max_stops: int,
                         target_price: int | None = None) -> dict | None:
        """Usable itinerary label among `rows`: the cheapest one, or — with
        `target_price` — the one closest to the target (exact match wins,
        ties: cheaper), accepted only within 5 % of the target. None when
        nothing usable (or nothing close enough) came back."""
        excl = {str(c).strip().upper() for c in (exclude or []) if str(c).strip()}
        best: dict | None = None
        for row in rows or []:
            info = _itinerary_info(row, ret, excl, max_stops,
                                   self.carrier_names)
            if info is None:
                continue
            if best is None or _label_key(info, target_price) \
                    < _label_key(best, target_price):
                best = info
        if best is not None and target_price \
                and abs(best["price"] - target_price) > target_price * 0.05:
            return None  # farther than 5 %: this is not the grid airline
        return best

    async def fetch_route_fares(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        airlines: list[str] | None = None,
    ) -> list[FareQuote]:
        self.last_misses = []
        codes = list(airlines) if airlines else sorted(self.carrier_names)
        dests = self._dests(route)
        stay = (return_date - departure_date).days
        quotes: list[FareQuote] = []
        for code in codes:
            price = await self._airline_price(route, cabin, departure_date,
                                              stay, code)
            priced_legs = None
            if price is None and cabin == "BUSINESS":
                # Best effort only: round-trip search_flights currently
                # returns 0 rows, so this may not find anything either.
                price, priced_legs = await self._best_effort_rt_price(
                    route, cabin, departure_date, return_date, code)
            if price is None:
                self.last_misses.append(code)
                continue
            legs = await self._routing_detail(route, cabin,
                                              departure_date, code)
            # Routing comes from the one-way search when it works; otherwise
            # the legs that carried the price are the best available truth.
            quotes.append(self._quote(route, dests, code, cabin,
                                      departure_date, return_date, price,
                                      legs or _outbound(priced_legs,
                                                        return_date)))
        if codes and not quotes:
            raise ProviderUnavailable(f"fli: no fares for {codes}")
        return quotes

    # ----------------------------------------------------- per-carrier steps

    async def _airline_price(self, route: str, cabin: Cabin,
                             departure_date: date, stay: int,
                             code: str) -> int | None:
        """Per-airline single-day round-trip calendar price.

        start == end == departure_date, trip_duration = stay. Only a row
        departing exactly on departure_date counts. Empty -> wait -> retry
        once.
        """
        data = await self._call_retry_empty("search_dates", self._search_dates_args(
            route, cabin, departure_date, departure_date, stay, [code]), "dates")
        dep = departure_date.isoformat()
        rows = [r for r in data.get("dates", [])
                if r.get("price") is not None
                and isinstance(r.get("date"), list) and r["date"]
                and str(r["date"][0]).startswith(dep)]
        if not rows:
            return None
        return int(min(rows, key=lambda r: r["price"])["price"])

    async def _best_effort_rt_price(self, route: str, cabin: Cabin,
                                    dep: date, ret: date,
                                    code: str) -> int | None:
        """Round-trip search_flights for one carrier: 0 rows today, but when
        fli starts returning them this prices the round trip honestly."""
        data = await self._call_spaced("search_flights", {
            "origin": self.origin,
            "destination": ",".join(self._dests(route)),
            "departure_date": dep.isoformat(),
            "return_date": ret.isoformat(),
            "airlines": [code],
            "cabin_class": cabin,
            "sort_by": "CHEAPEST",
            "passengers": 1,
            "currency": "SGD",
        })
        rows = self._rows_all_carrier(data.get("flights"), code)
        if not rows:
            return None, None
        return int(rows[0]["price"]), rows[0].get("legs")

    async def _routing_detail(self, route: str, cabin: Cabin,
                              dep: date, code: str):
        """One-way outbound legs for routing info only — never priced into a
        round trip. None when nothing usable came back."""
        data = await self._call_spaced("search_flights", {
            "origin": self.origin,
            "destination": ",".join(self._dests(route)),
            "departure_date": dep.isoformat(),
            "airlines": [code],
            "cabin_class": cabin,
            "sort_by": "CHEAPEST",
            "passengers": 1,
            "currency": "SGD",
        })
        rows = self._rows_all_carrier(data.get("flights"), code)
        if not rows:
            return None
        return rows[0].get("legs") or []

    def _quote(self, route: str, dests: list[str], code: str, cabin: Cabin,
               dep: date, ret: date, price: int,
               legs: list | None) -> FareQuote:
        if legs:
            stops, dur, lay = self._detail_fields(legs)
        else:
            stops, dur, lay = -1, 0, "Unknown routing"
        query = (f"Flights from {self.origin} to {dests[0]} on "
                 f"{dep.isoformat()} through {ret.isoformat()} "
                 f"{cabin.lower()} {code}")
        return FareQuote(
            route=route, origin=self.origin, destination=dests[0],
            carrier_code=code,
            carrier_name=self.carrier_names.get(code, code),
            is_full_service=code not in self.lccs,
            cabin=cabin,
            departure_date=dep, return_date=ret,
            stops=stops, duration_minutes=dur, layover_summary=lay,
            price_sgd=int(price),
            booking_url="https://www.google.com/travel/flights?q="
                        + urllib.parse.quote(query),
            bag_fee_verified=False if code in self.lccs else True,
            provider=self.name,
        )


def _normalize(data: dict) -> dict:
    """Guarantee the dict the parsers above expect: serialized datetimes
    become ISO strings and `date` lists stay lists."""
    if not isinstance(data, dict):
        raise ProviderUnavailable("fli returned a non-dict result")
    return data