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
