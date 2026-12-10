"""Provider ABC and shared types (amendments A1)."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

from ..models import CalendarPoint, Cabin, FareQuote


class ProviderError(Exception):
    """Base for provider failures that must not crash the poll."""


class ProviderUnavailable(ProviderError):
    """Binary missing, no key, service down — treat the route as PARTIAL."""


class RateLimited(ProviderError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class FlightProvider(ABC):
    name: str = "base"

    @abstractmethod
    async def fetch_route_fares(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        airlines: list[str] | None = None,
    ) -> list[FareQuote]:
        """Targeted search, optionally filtered to carrier codes."""

    @abstractmethod
    async def fetch_calendar(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        stay_days: int = 12,
    ) -> list[CalendarPoint]:
        """Fixed-stay-length price curve across ~60 departure dates.

        Market-lowest series: the flexible calendar ignores airline filters,
        so points carry carrier_code=None, is_market_low=True.
        """

    # ------------------------------------------------ all-airlines scan (FT-J8)
    # Non-abstract: providers that do not support the all-airlines range
    # scan stay valid; run_range_scan only calls these in all_airlines mode.

    async def fetch_range_any(
        self, route: str, cabin: Cabin, start: date, end: date,
        stay_days: int, exclude: list[str], max_stops: int,
    ) -> list[tuple[date, date, int]]:
        """Cheapest (dep, ret, price) per date across all airlines except
        `exclude`, <= max_stops stops each way."""
        raise NotImplementedError(
            f"{type(self).__name__} does not support all-airlines scans")

    async def identify(
        self, route: str, cabin: Cabin, dep: date, ret: date,
        exclude: list[str], max_stops: int,
    ) -> dict | None:
        """Name the airline behind a grid price: {code, name, stops, via,
        price} or None."""
        raise NotImplementedError(
            f"{type(self).__name__} does not support all-airlines scans")
