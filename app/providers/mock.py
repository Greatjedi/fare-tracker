"""Deterministic offline provider for tests and the default checkout.

Seeded by route+cabin+carrier+date (crc32) — stable across runs, no clock,
no network. Carriers are injected; nothing here is hard-coded.
"""
from __future__ import annotations

import zlib
from datetime import date, timedelta

from ..models import CalendarPoint, Cabin, FareQuote
from .base import FlightProvider

# Baseline round-trip SGD per route/cabin (spec §4 reference ranges).
_BASE = {
    ("HKG", "ECONOMY"): 520, ("HKG", "BUSINESS"): 2400,
    ("PVG", "ECONOMY"): 560, ("PVG", "BUSINESS"): 3900,
    ("TYO", "ECONOMY"): 850, ("TYO", "BUSINESS"): 3400,
}
_FSC_FACTORS = {"CX": 1.0, "SQ": 1.12, "KE": 1.18, "JL": 1.22, "NH": 1.25}
_LCC_FACTOR = 0.68
_ROUTE_FSC = {"HKG": ("SQ", "KE"), "PVG": ("MU", "SQ"), "TYO": ("JL", "NH")}
_ROUTE_LCC = {"HKG": "TR", "PVG": "TR", "TYO": "ZG"}


def _seed(*parts: str) -> int:
    return zlib.crc32("|".join(parts).encode())


def _rng(*parts: str):
    import random
    return random.Random(_seed(*parts))


class MockProvider(FlightProvider):
    name = "mock"

    def __init__(
        self,
        origin: str = "SIN",
        primary_carrier: str = "CX",
        lcc_carriers: list[str] | None = None,
        carrier_names: dict[str, str] | None = None,
        destinations: dict[str, list[str]] | None = None,
    ):
        self.origin = origin
        self.primary = primary_carrier
        self.lccs = lcc_carriers or ["TR", "ZG", "9C"]
        self.names = carrier_names or {}

    def _dest(self, route: str) -> str:
        return route

    def _name(self, code: str) -> str:
        return self.names.get(code, f"Carrier {code}")

    def _price(self, route: str, cabin: Cabin, carrier: str, dep: date) -> int:
        # Routes beyond the bundled three get a stable made-up baseline.
        base = _BASE.get((route, cabin)) or (
            400 + _seed(route) % 600 if cabin == "ECONOMY"
            else 1800 + _seed(route) % 2200)
        rng = _rng(route, cabin, carrier, dep.isoformat())
        factor = _FSC_FACTORS.get(carrier, 1.15) if carrier not in self.lccs \
            else _LCC_FACTOR
        # occasional 2-5% dip so drop-detection has something to find
        if rng.random() < 0.10:
            factor *= 1.0 - rng.uniform(0.02, 0.05)
        return int(round(base * factor * rng.uniform(0.94, 1.06)))

    async def fetch_calendar(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        stay_days: int = 12,
    ) -> list[CalendarPoint]:
        out: list[CalendarPoint] = []
        for i in range(60):
            dep = departure_date + timedelta(days=i)
            ret = dep + timedelta(days=stay_days)
            out.append(CalendarPoint(
                departure_date=dep, return_date=ret,
                price_sgd=self._price(route, cabin, "MARKET", dep),
                carrier_code=None, is_market_low=True,
                provider=self.name,
            ))
        return out

    async def fetch_route_fares(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        airlines: list[str] | None = None,
    ) -> list[FareQuote]:
        wanted = airlines or [self.primary, *_ROUTE_FSC.get(route, ("SQ",)),
                                _ROUTE_LCC.get(route, "TR")]
        quotes: list[FareQuote] = []
        for code in wanted:
            dep_rng = _rng(route, cabin, code, departure_date.isoformat())
            price = self._price(route, cabin, code, departure_date)
            is_lcc = code in self.lccs
            quotes.append(FareQuote(
                route=route, origin=self.origin, destination=self._dest(route),
                carrier_code=code, carrier_name=self._name(code),
                is_full_service=not is_lcc, cabin=cabin,
                departure_date=departure_date, return_date=return_date,
                stops=0 if code == self.primary else 1,
                duration_minutes=dep_rng.randint(150, 260) if code == self.primary
                else dep_rng.randint(420, 600),
                layover_summary="Nonstop" if code == self.primary
                else f"1 stop via {route} ({dep_rng.randint(1, 3)}h {dep_rng.randint(10, 50)}m)",
                price_sgd=price,
                booking_url=f"https://example.invalid/book/{route.lower()}/{code}",
                bag_addon_sgd=80 if is_lcc else 0,
                bag_fee_verified=False if is_lcc else True,
                provider=self.name,
            ))
        return quotes
