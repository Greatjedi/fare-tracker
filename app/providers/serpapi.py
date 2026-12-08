"""SerpApi Google Flights adapter (amendments A1).

Full implementation, but inert unless SERPAPI_API_KEY is set. Never the
default. 15s timeout, 3 retries with exponential backoff on 429/5xx.
"""
from __future__ import annotations

import re
from datetime import date

import httpx

from ..models import CalendarPoint, Cabin, FareQuote
from .base import FlightProvider, ProviderUnavailable, RateLimited

API_URL = "https://serpapi.com/search.json"
_TRAVEL_CLASS = {"ECONOMY": 1, "BUSINESS": 3}
_PRICE_RE = re.compile(r"([\d,]+(?:\.\d+)?)")


class SerpApiProvider(FlightProvider):
    name = "serpapi"

    def __init__(
        self,
        origin: str = "SIN",
        destinations: dict[str, list[str]] | None = None,
        carrier_names: dict[str, str] | None = None,
        lcc_carriers: list[str] | None = None,
        api_key: str | None = None,
        timeout: float = 15,
        max_retries: int = 3,
    ):
        self.origin = origin
        self.destinations = destinations or {}
        self.carrier_names = carrier_names or {}
        self.lccs = set(lcc_carriers or [])
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries

    async def _get(self, client: httpx.AsyncClient, params: dict) -> dict:
        if not self.api_key:
            raise ProviderUnavailable("SERPAPI_API_KEY is not set; adapter inert")
        params = {**params, "engine": "google_flights",
                  "api_key": self.api_key}
        last_err = "unknown"
        for attempt in range(self.max_retries + 1):
            try:
                r = await client.get(API_URL, params=params, timeout=self.timeout)
            except httpx.HTTPError as exc:
                raise ProviderUnavailable(f"serpapi network error: {exc}") from exc
            if r.status_code == 200:
                return r.json()
            last_err = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code in (429, 500, 502, 503) \
                    and attempt < self.max_retries:
                import asyncio
                await asyncio.sleep(2 ** attempt)
                continue
            if r.status_code == 429:
                raise RateLimited("serpapi rate limited",
                                  retry_after=None)
            raise ProviderUnavailable(f"serpapi failed: {last_err}")
        raise ProviderUnavailable(f"serpapi failed after retries: {last_err}")

    def _quote(self, route: str, cabin: Cabin, f: dict,
               departure_date: date, return_date: date) -> FareQuote | None:
        price_m = _PRICE_RE.search(f.get("price", ""))
        if not price_m:
            return None
        air = f.get("airline") or {}
        code = air.get("code", "??")
        return FareQuote(
            route=route, origin=self.origin,
            destination=self.destinations.get(route, [route])[0],
            carrier_code=code, carrier_name=air.get("name", code),
            is_full_service=code not in self.lccs, cabin=cabin,
            departure_date=departure_date, return_date=return_date,
            stops=len(f.get("segments", [])) - 1, duration_minutes=0,
            layover_summary="Nonstop" if len(f.get("segments", [])) <= 1
            else f"{len(f.get('segments', [])) - 1} stop",
            price_sgd=int(float(price_m.group(1).replace(",", ""))),
            booking_url=None,
            bag_fee_verified=False if code in self.lccs else True,
            provider=self.name,
        )

    async def fetch_route_fares(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        airlines: list[str] | None = None,
    ) -> list[FareQuote]:
        dests = self.destinations.get(route) or [route]
        params = {
            "departure_id": self.origin, "arrival_id": dests[0],
            "departure_date": departure_date.isoformat(),
            "arrival_date": return_date.isoformat(),
            "currency": "SGD", "travel_class": _TRAVEL_CLASS[cabin],
        }
        if airlines:
            params["include_airlines"] = ",".join(airlines)
        async with httpx.AsyncClient() as client:
            data = await self._get(client, params)
        out: list[FareQuote] = []
        for key in ("best_flights", "other_flights"):
            for f in data.get(key, []):
                q = self._quote(route, cabin, f, departure_date, return_date)
                if q:
                    out.append(q)
        return out

    async def fetch_calendar(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        stay_days: int = 12,
    ) -> list[CalendarPoint]:
        # No true calendar mode; sample a window of departure dates.
        from datetime import timedelta
        points: list[CalendarPoint] = []
        for i in range(0, 60, 7):
            dep = departure_date + timedelta(days=i)
            dests = self.destinations.get(route) or [route]
            params = {
                "departure_id": self.origin, "arrival_id": dests[0],
                "departure_date": dep.isoformat(),
                "arrival_date": (dep + timedelta(days=stay_days)).isoformat(),
                "currency": "SGD", "travel_class": _TRAVEL_CLASS[cabin],
            }
            async with httpx.AsyncClient() as client:
                data = await self._get(client, params)
            best = data.get("best_flights") or []
            if not best:
                continue
            q = self._quote(route, cabin, best[0], dep,
                            dep + timedelta(days=stay_days))
            if q:
                points.append(CalendarPoint(
                    departure_date=dep,
                    return_date=dep + timedelta(days=stay_days),
                    price_sgd=q.price_sgd, carrier_code=None,
                    is_market_low=True))
        return points
