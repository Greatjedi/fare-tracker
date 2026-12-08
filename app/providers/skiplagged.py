"""Skiplagged via the Streamable-HTTP MCP endpoint (pure httpx).

No subprocess, no Node: the provider speaks MCP directly over
`MCP_URL`. The handshake per call is:

1. POST JSON-RPC `initialize` (read the `Mcp-Session-Id` response header),
2. POST `notifications/initialized` with that session id,
3. POST `tools/call` {name, arguments}.

Responses may be `application/json` or `text/event-stream` (the JSON-RPC
answer is on a `data:` line). Never called live in tests — httpx is
mocked via `httpx.MockTransport` (or `_call` itself).
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import date, timedelta
from itertools import count

import httpx

from ..models import CalendarPoint, Cabin, FareQuote
from .base import FlightProvider, ProviderUnavailable, RateLimited

MCP_URL = "https://mcp.skiplagged.com/mcp"
PROTOCOL_VERSION = "2025-06-18"
_CLIENT_INFO = {"name": "fare-tracker", "version": "1"}
_FARE_CLASS = {"ECONOMY": "economy", "BUSINESS": "business"}
_RETRYABLE_HINTS = ("1015", "429", "rate limit", "500", "502", "503")


class SkiplaggedProvider(FlightProvider):
    name = "skiplagged"

    def __init__(
        self,
        origin: str = "SIN",
        destinations: dict[str, list[str]] | None = None,
        carrier_names: dict[str, str] | None = None,
        lcc_carriers: list[str] | None = None,
        subprocess_timeout: float = 120,
        max_retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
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
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.timeout,
                                 transport=self._transport)

    # ------------------------------------------------------------------ low level

    async def _call(self, tool: str, args: dict) -> dict:
        last_err, rate_limited = "unknown error", False
        for attempt in range(self.max_retries + 1):
            try:
                return await self._mcp_call(tool, args)
            except _McpRateLimited as exc:
                last_err, rate_limited = str(exc)[:300], True
            except _McpServerError as exc:
                last_err, rate_limited = str(exc)[:300], True
            except ProviderUnavailable:
                raise
            except Exception as exc:  # transport errors, bad JSON, ...
                last_err = str(exc)[:300]
            if (rate_limited or _is_server_err(last_err)) \
                    and attempt < self.max_retries:
                await asyncio.sleep(2 ** attempt)  # exponential backoff
                continue
            break
        if rate_limited:
            raise RateLimited(f"skiplagged rate limited: {last_err}")
        raise ProviderUnavailable(f"skiplagged failed: {last_err}")

    async def _mcp_call(self, tool: str, args: dict) -> dict:
        """Full MCP handshake + tools/call; returns the tool result JSON."""
        ids = count(1)
        async with self._client() as client:
            headers = {"Content-Type": "application/json",
                       "Accept": "application/json, text/event-stream"}
            init = await self._post(client, headers, {
                "jsonrpc": "2.0", "id": next(ids), "method": "initialize",
                "params": {"protocolVersion": PROTOCOL_VERSION,
                           "clientInfo": _CLIENT_INFO}})
            session = init.headers.get("Mcp-Session-Id") or init.headers.get(
                "mcp-session-id")
            if session:
                headers["Mcp-Session-Id"] = session
            # notifications/initialized: fire-and-forget (202 Accepted).
            await self._post(client, headers, {
                "jsonrpc": "2.0", "method": "notifications/initialized"})
            call_id = next(ids)
            resp = await self._post(client, headers, {
                "jsonrpc": "2.0", "id": call_id, "method": "tools/call",
                "params": {"name": tool, "arguments": args}})
            return _result_json(_rpc_message(resp, call_id))

    async def _post(self, client: httpx.AsyncClient, headers: dict,
                    body: dict) -> httpx.Response:
        try:
            resp = await client.post(MCP_URL, headers=headers, json=body)
        except httpx.TimeoutException as exc:
            raise ProviderUnavailable("skiplagged timed out") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"skiplagged transport error: {exc}"
                                      ) from exc
        if resp.status_code == 429:
            raise _McpRateLimited(f"HTTP 429: {resp.text[:200]}")
        if resp.status_code == 403:
            raise ProviderUnavailable(
                f"skiplagged HTTP 403: {resp.text[:200]}")
        if resp.status_code >= 500:
            raise _McpServerError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        if resp.status_code >= 400:
            raise ProviderUnavailable(
                f"skiplagged HTTP {resp.status_code}: {resp.text[:200]}")
        return resp

    # ----------------------------------------------------------------- public API

    async def fetch_calendar(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        stay_days: int = 12,
    ) -> list[CalendarPoint]:
        dests = self.destinations.get(route) or [route]
        data = await self._call("sk_flex_departure_calendar", {
            "origin": self.origin, "destination": dests[0],
            "departureDate": departure_date.isoformat(),
            "returnDate": return_date.isoformat(),
            "currency": "SGD", "adults": 1,
            # NO preferredAirlines here: the flex calendar ignores it and it
            # would mislead. Market-lowest series only.
        })
        points = []
        for p in data.get("chart", {}).get("points", []):
            # Real payload: {"departure": "...", "return": "...", "price": 597.41}
            dep_raw = p.get("departure") or p.get("date")
            if not dep_raw or p.get("price") is None:
                continue
            dep = date.fromisoformat(dep_raw)
            ret_raw = p.get("return")
            ret = (date.fromisoformat(ret_raw) if ret_raw
                   else dep + timedelta(days=stay_days))
            points.append(CalendarPoint(
                departure_date=dep, return_date=ret,
                price_sgd=int(round(float(p["price"]))),
                carrier_code=None, is_market_low=True,
                provider=self.name,
            ))
        return points

    async def fetch_route_fares(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        airlines: list[str] | None = None,
    ) -> list[FareQuote]:
        dests = self.destinations.get(route) or [route]
        args = {
            "origin": self.origin,
            "destination": dests[0],
            "additionalDestinations": dests[1:2],
            "departureDate": departure_date.isoformat(),
            "returnDate": return_date.isoformat(),
            "adults": 1, "children": 0,
            "currency": "SGD", "sort": "price",
            "includeHiddenCity": False, "limit": 40,
            # Two-ticket combos are not a single fare; the service still
            # returns them, so they are also filtered on attributes below.
            "includeVirtualInterlining": False,
            "fareClass": _FARE_CLASS[cabin],
        }
        if airlines:
            args["preferredAirlines"] = airlines
        data = await self._call("sk_flights_search", args)
        wanted = {c.upper() for c in airlines} if airlines else None
        out: list[FareQuote] = []
        for f in data.get("flights", []):
            attrs = f.get("attributes") or []
            # A "virtual interline" is two separate tickets stitched together:
            # if the first leg is late the second will not wait.
            if "virtual-interline" in attrs:
                continue
            codes = _trip_codes(f)
            if not codes:
                continue
            # Never present a mixed itinerary as the carrier that was asked
            # for: preferredAirlines is a preference, not a hard filter, and
            # a "standard" row can carry a DIFFERENT carrier on the return
            # (e.g. id "...trip=CX714,AK236-TR455" is CX outbound but
            # AK/TR return). The filter must check ALL codes from BOTH
            # directions, not just the outbound part.
            if wanted and not set(_all_trip_codes(f)).issubset(wanted):
                continue
            code = codes[0]  # the outbound's first code names the fare
            lay = int(f.get("layovers", 0) or 0)
            price = (f.get("price") or {}).get("amount")
            if price is None:
                continue
            names = _airline_names(f)
            out.append(FareQuote(
                route=route, origin=self.origin, destination=dests[0],
                carrier_code=code,
                carrier_name=self.carrier_names.get(code)
                or (names[0] if names else code),
                is_full_service=code not in self.lccs,
                cabin=cabin,
                departure_date=departure_date, return_date=return_date,
                stops=lay, duration_minutes=_minutes(f.get("duration")),
                layover_summary="Nonstop" if lay == 0 else f"{lay} stop",
                price_sgd=int(round(float(price))),
                booking_url=f.get("deepLink"),
                bag_fee_verified=False if code in self.lccs else True,
                provider=self.name,
            ))
        return out


class _McpRateLimited(Exception):
    """429 / 1015 / rate-limit: retryable, ends as RateLimited."""


class _McpServerError(Exception):
    """HTTP 5xx: retryable, ends as ProviderUnavailable."""


def _is_server_err(text: str) -> bool:
    low = text.lower()
    return any(h in low for h in ("500", "502", "503"))


def _rpc_message(resp: httpx.Response, call_id: int) -> dict:
    """Pick the JSON-RPC response object out of an application/json or
    text/event-stream (SSE `data:` line) body."""
    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in resp.text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                obj = json.loads(line[len("data:"):].strip())
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("id") == call_id:
                return obj
        raise ProviderUnavailable(f"no JSON-RPC response in SSE stream")
    try:
        obj = resp.json()
    except ValueError:
        raise ProviderUnavailable(f"non-JSON MCP response: {resp.text[:200]}")
    if isinstance(obj, dict) and obj.get("id") not in (None, call_id):
        raise ProviderUnavailable("unexpected JSON-RPC id in MCP response")
    return obj


def _result_json(msg: dict) -> dict:
    """Tool result -> the same dict `_extract_json` would have produced."""
    if not isinstance(msg, dict):
        raise ProviderUnavailable("MCP response is not an object")
    if "error" in msg and msg["error"]:
        err = msg["error"]
        text = json.dumps(err) if not isinstance(err, str) else err
        _raise_for_error_text(text)
        raise ProviderUnavailable(f"skiplagged MCP error: {text[:300]}")
    result = msg.get("result")
    if not isinstance(result, dict):
        raise ProviderUnavailable(f"no MCP tool result: {str(msg)[:300]}")
    if result.get("isError"):
        text = _result_text(result)
        _raise_for_error_text(text)
        raise ProviderUnavailable(f"skiplagged tool error: {text[:300]}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    text = _result_text(result)
    if not text.strip():
        raise ProviderUnavailable("empty MCP tool result")
    return _extract_json(text)


def _result_text(result: dict) -> str:
    parts = [c.get("text", "") for c in result.get("content", [])
             if isinstance(c, dict) and c.get("type") == "text"]
    return "\n".join(parts)


def _raise_for_error_text(text: str) -> None:
    """An error payload mentioning rate-limit hints becomes RateLimited at
    the caller; 403 stays a hard ProviderUnavailable."""
    low = text.lower()
    if "429" in text or "1015" in text or "rate limit" in low:
        raise _McpRateLimited(text[:300])


def _all_trip_codes(flight: dict) -> list[str]:
    """Carrier codes for the WHOLE trip: outbound AND return legs.

    id "...trip=CX714,AK236-TR455" -> ["CX714", "AK236", "TR455"].
    Used for airline filtering so a mixed return is never sold as the
    carrier that was asked for; `_trip_codes` (outbound only) still names
    the fare's carrier.
    """
    src = str(flight.get("id") or flight.get("deepLink") or "")
    if "trip=" in src:
        src = src.split("trip=", 1)[1]
    return re.findall(r"([A-Z0-9]{2})\d{1,4}", src)


def _trip_codes(flight: dict) -> list[str]:
    """Carrier codes for the OUTBOUND legs, read from the trip id.

    Real payload example:
      id = "SIN-HKG-2026-12-16-2026-12-28-trip=TR892-CX495,CX938-TR121"
    The part before the comma is the outbound. `airlines` is a display string
    ("Tiger Airways, Cathay Pacific"), not codes, so it cannot be used here.
    """
    src = str(flight.get("id") or flight.get("deepLink") or "")
    if "trip=" in src:
        src = src.split("trip=", 1)[1]
    outbound = src.split(",", 1)[0]
    return re.findall(r"([A-Z0-9]{2})\d{1,4}", outbound)


def _airline_names(flight: dict) -> list[str]:
    raw = flight.get("airlines")
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [n.strip() for n in str(raw or "").split(",") if n.strip()]


def _minutes(raw) -> int:
    """'9h 15m' -> 555. Real payload gives a string, not minutes."""
    if isinstance(raw, (int, float)):
        return int(raw)
    m = re.match(r"\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", str(raw or "").lower())
    if not m or (m.group(1) is None and m.group(2) is None):
        return 0
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


def _extract_json(text: str) -> dict:
    """The payload is the first JSON object in `text`."""
    start = text.find("{")
    if start < 0:
        raise ProviderUnavailable(f"no JSON in MCP output: {text[:200]}")
    dec = json.JSONDecoder()
    obj, _ = dec.raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ProviderUnavailable("MCP output is not an object")
    return obj