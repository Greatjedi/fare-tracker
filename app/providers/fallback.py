"""Skiplagged-primary / fli-secondary fallback wrapper (2026-12-07).

Skiplagged has returned an upstream 403 on every call since 2026-12-06.
This wrapper keeps the poller alive: on ProviderUnavailable it logs a
warning and serves the route from the secondary provider instead.

Rules:
- RateLimited is NEVER swallowed: the poller's back-off retry must see it.
- After the primary fails once with ProviderUnavailable it is skipped for
  the rest of the poll (instance flag) so a dead provider costs one call
  per route/cabin, not two. `reset()` clears the flag; the poller calls it
  at the start of every poll, so a provider that recovers is retried.
- The stored `provider` column names whoever actually answered: quotes
  already carry `provider`, calendar points now carry it too.
"""
from __future__ import annotations

import logging
from datetime import date

from ..models import CalendarPoint, Cabin, FareQuote
from .base import FlightProvider, ProviderError, ProviderUnavailable

log = logging.getLogger(__name__)


class FallbackProvider(FlightProvider):
    name = "auto"

    def __init__(self, primary: FlightProvider, secondary: FlightProvider):
        self.primary = primary
        self.secondary = secondary
        self._primary_down = False
        # Which provider answered the last fetch_route_fares, so the poller
        # can surface its misses.
        self._last_answerer = None

    @property
    def last_misses(self) -> list[str]:
        """Carrier codes the last fetch_route_fares could not price.

        The secondary (fli) records per-carrier misses; Skiplagged either
        answered with quotes or raised, so there are none to surface.
        """
        if self._last_answerer is self.secondary:
            return list(getattr(self.secondary, "last_misses", []))
        return []

    def reset(self) -> None:
        """Re-enable the primary; called by the poller at the start of
        every poll because the app builds ONE provider at startup."""
        self._primary_down = False

    async def _attempt(self, method: str, *args, **kwargs):
        """Run `method` on primary unless it is already flagged down.

        ProviderUnavailable -> warn, flag the primary, retry on secondary.
        Anything else (RateLimited included) propagates untouched.
        """
        if not self._primary_down:
            try:
                return await getattr(self.primary, method)(*args, **kwargs)
            except ProviderUnavailable as exc:
                self._primary_down = True
                log.warning(
                    "primary provider %s unavailable (%s); falling back to %s",
                    self.primary.name, exc, self.secondary.name)
            except ProviderError:
                # RateLimited and other poller-handled failures must reach
                # the poller's retry/back-off logic, never be papered over.
                raise
        return await getattr(self.secondary, method)(*args, **kwargs)

    async def fetch_route_fares(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        airlines: list[str] | None = None,
    ) -> list[FareQuote]:
        self._last_answerer = None
        if not self._primary_down:
            try:
                quotes = await self.primary.fetch_route_fares(
                    route, cabin, departure_date, return_date, airlines)
                if quotes:
                    self._last_answerer = self.primary
                    return quotes
                # An empty list is NOT an outage: the primary stays enabled
                # for the next call, but the secondary gets a chance at the
                # same route before we record "no quotes".
                log.warning(
                    "primary provider %s returned no quotes for %s/%s; "
                    "trying %s", self.primary.name, route, cabin,
                    self.secondary.name)
            except ProviderUnavailable as exc:
                self._primary_down = True
                log.warning(
                    "primary provider %s unavailable (%s); falling back to %s",
                    self.primary.name, exc, self.secondary.name)
            except ProviderError:
                raise
        quotes = await self.secondary.fetch_route_fares(
            route, cabin, departure_date, return_date, airlines)
        self._last_answerer = self.secondary
        return quotes

    async def fetch_calendar(
        self, route: str, cabin: Cabin, departure_date: date, return_date: date,
        stay_days: int = 12,
    ) -> list[CalendarPoint]:
        return await self._attempt("fetch_calendar", route, cabin,
                                   departure_date, return_date, stay_days)