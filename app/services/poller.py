"""Poll orchestration (amendments A1): budget, PARTIAL on route failure."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

import sqlite3

from .. import db
from ..config import AppConfig, Settings
from ..models import Cabin, FareQuote
from ..notifiers.base import Notifier
from ..providers.base import FlightProvider, ProviderError, RateLimited
from . import alerts as alerts_mod
from .baggage import bag_addon_sgd

log = logging.getLogger(__name__)
CABINS: tuple[Cabin, ...] = ("ECONOMY", "BUSINESS")
LEAD_DAYS = 14  # first departure ~2 weeks out; calendar fans out from there
# Pause before the one-shot retry of route/cabins that ended with zero
# quotes: fli often drops a carrier on a single burst, and a second look
# 90 s later usually recovers it. Tests patch this to 0.
EMPTY_RETRY_PAUSE = 90.0


class SearchBudgetExceeded(RuntimeError):
    pass


def _fill_bag(quotes: list[FareQuote], app: AppConfig) -> None:
    """Compute bag add-ons from config when the provider left them unset."""
    for q in quotes:
        try:
            cfg = app.carrier(q.carrier_code)
        except KeyError:
            continue
        if not q.bag_addon_sgd:
            q.bag_addon_sgd = bag_addon_sgd(cfg, app.baggage_profile)
        q.bag_fee_verified = cfg.baggage.verified


def _snapshot_rows(run_id: int, at: str, route: str, origin: str,
                   dest: str, cabin: str, quotes: list[FareQuote],
                   calendar: list, stay_days: int, provider_name: str
                   ) -> list[tuple]:
    rows: list[tuple] = []
    for p in calendar:  # market-lowest curve, carrier unknown
        # Name whoever actually answered: with the fallback wrapper the
        # calendar may come from the secondary provider.
        rows.append((run_id, at, route, origin, dest, "MKT", "Market lowest",
                     0, cabin, p.departure_date.isoformat(),
                     p.return_date.isoformat(), stay_days, 0, 0, None,
                     p.price_sgd, 0, 0, None, p.provider or provider_name))
    for q in quotes:
        rows.append((run_id, at, route, origin, q.destination,
                     q.carrier_code, q.carrier_name,
                     1 if q.is_full_service else 0, cabin,
                     q.departure_date.isoformat(), q.return_date.isoformat(),
                     (q.return_date - q.departure_date).days, q.stops,
                     q.duration_minutes, q.layover_summary, q.price_sgd,
                     q.bag_addon_sgd, 1 if q.bag_fee_verified else 0,
                     q.booking_url, q.provider))
    return rows


async def _with_rate_limit_retry(call, interval: float, tries: int = 2):
    """Retry once after a longer back-off when the provider rate-limits.

    The free provider throttles the whole box, so a single 429 in the middle of
    a poll otherwise discards the remaining routes. Two minutes of waiting is
    cheaper than a poll with half its routes missing.
    """
    for attempt in range(tries):
        try:
            return await call()
        except RateLimited:
            if attempt == tries - 1:
                raise
            pause = max(interval * 4, 45.0)
            log.warning("rate limited; backing off %.0fs and retrying", pause)
            await asyncio.sleep(pause)


async def run_poll(
    conn: sqlite3.Connection,
    app: AppConfig,
    provider: FlightProvider,
    settings: Settings | None = None,
    notifiers: list[Notifier] | None = None,
    now: datetime | None = None,
    departure_date: date | None = None,
    routes: tuple[str, ...] | None = None,
    cabins: tuple[Cabin, ...] = CABINS,
    stay_days: int = 12,
    run_id: int | None = None,
) -> dict:
    routes = tuple(routes) if routes else tuple(app.destinations)
    settings = settings or Settings()
    notifiers = notifiers or []
    # The app builds ONE provider at startup, so a fallback wrapper must
    # re-enable its primary every poll or a recovered provider stays benched.
    reset = getattr(provider, "reset", None)
    if callable(reset):
        reset()
    now = now or datetime.now(timezone.utc)
    dep0 = departure_date or (date.today() + timedelta(days=LEAD_DAYS))
    ret0 = dep0 + timedelta(days=stay_days)
    max_searches = settings.max_searches_per_poll
    interval = float(getattr(settings, "search_interval_seconds", 0) or 0)
    run_id = run_id or db.insert_poll_run(conn, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    queries, errors = 0, []
    all_quotes: list[FareQuote] = []
    # route/cabin pairs that ended with zero real quotes, with the airlines
    # list and the error strings the fares step added for them (removed when
    # the retry succeeds).
    empty_pairs: list[tuple[str, Cabin, list, list[str]]] = []

    def _finish(status: str, alerts_n: int, err: str | None = None) -> dict:
        db.finish_poll_run(conn, run_id, status, queries, alerts_n, err)
        reported = list(errors)
        if err and not reported:
            # A crash outside the per-route handler (nothing was attempted)
            # must still be visible in the CLI output, not only in the log.
            # When per-route errors exist, `err` is their join: do not
            # duplicate them.
            reported.append(err)
        return {"run_id": run_id, "status": status, "queries": queries,
                "alerts": alerts_n, "errors": reported}

    try:
        first = True
        for route in routes:
            for cabin in cabins:
                if queries >= max_searches:
                    raise SearchBudgetExceeded(
                        f"{max_searches} searches reached; aborting remainder")
                # A 12-call burst trips Cloudflare (error 1015) mid-poll.
                # Spacing the calls keeps each poll inside the sliding window.
                if not first and interval > 0:
                    await asyncio.sleep(interval)
                first = False
                dests = app.destinations.get(route, [route])
                # A calendar failure must not kill the route: record it, carry
                # on with an empty curve, and still run the carrier search.
                calendar: list = []
                try:
                    calendar = await _with_rate_limit_retry(
                        lambda: provider.fetch_calendar(
                            route, cabin, dep0, ret0, stay_days=stay_days),
                        interval)
                    queries += 1
                except ProviderError as exc:
                    log.warning("route %s/%s calendar failed: %s",
                                route, cabin, exc)
                    errors.append(
                        f"{route}/{cabin}: calendar unavailable: {exc}")
                if (cabin == "BUSINESS"
                        and any(getattr(p, "provider", None) == "skiplagged"
                                for p in calendar)):
                    # The flex calendar ignores cabin: its BUSINESS curve is
                    # the economy curve relabelled. Storing it would put a
                    # fake business low in the dashboard and in comparisons.
                    log.info("route %s/BUSINESS: dropping skiplagged "
                             "calendar (economy prices, cabin-blind)", route)
                    calendar = []
                try:
                    # Per-route full-service set from config; a route with
                    # no entry prices only the primary carrier. Per-route
                    # rivals (route -> cabin -> codes) win over the generic
                    # LCC reference list when present. De-dup keeps order.
                    fs_codes = app.full_service.get(route)
                    if not fs_codes:
                        fs_codes = [app.primary_carrier]
                    rivals = app.rivals.get(route, {}).get(cabin)
                    airlines = list(dict.fromkeys(fs_codes + (
                        rivals if rivals is not None
                        else app.lcc_reference_carriers)))
                    err_before = len(errors)
                    quotes = await _with_rate_limit_retry(
                        lambda: provider.fetch_route_fares(
                            route, cabin, dep0, ret0, airlines), interval)
                    queries += 1
                    if not quotes:
                        # The calendar worked but no real carrier quote came
                        # back (rate limit, over-aggressive filter, empty
                        # result). Reporting SUCCESS here would show a green
                        # dashboard with no fares in it.
                        errors.append(
                            f"{route}/{cabin}: no carrier quotes returned")
                    if not quotes:
                        empty_pairs.append((route, cabin, airlines,
                                            errors[err_before:]))
                    _fill_bag(quotes, app)
                    all_quotes.extend(quotes)
                    # Per-carrier misses (e.g. fli could not price TR) make
                    # the poll PARTIAL instead of a silent gap.
                    for code in getattr(provider, "last_misses", []) or []:
                        errors.append(
                            f"{route}/{cabin}: no {code} fare")
                    db.insert_snapshots(conn, _snapshot_rows(
                        run_id, now.strftime("%Y-%m-%dT%H:%M:%SZ"), route,
                        app.origin, dests[0], cabin, quotes, calendar,
                        stay_days, provider.name))
                except ProviderError as exc:
                    log.warning("route %s/%s failed: %s", route, cabin, exc)
                    errors.append(f"{route}/{cabin}: {exc}")
                    empty_pairs.append((route, cabin, airlines,
                                        errors[-1:]))

        if empty_pairs:
            # One calm second look at everything that came back empty: a
            # single throttled call must not leave the dashboard blank for
            # a whole route/cabin for the rest of the cycle.
            await asyncio.sleep(EMPTY_RETRY_PAUSE)
            for route, cabin, airlines, pair_errors in empty_pairs:
                try:
                    quotes = await provider.fetch_route_fares(
                        route, cabin, dep0, ret0, airlines)
                except ProviderError as exc:
                    log.warning("route %s/%s retry failed: %s", route, cabin, exc)
                    continue
                queries += 1
                if not quotes:
                    continue  # keep the original errors
                _fill_bag(quotes, app)
                all_quotes.extend(quotes)
                dests = app.destinations.get(route, [route])
                db.insert_snapshots(conn, _snapshot_rows(
                    run_id, now.strftime("%Y-%m-%dT%H:%M:%SZ"), route,
                    app.origin, dests[0], cabin, quotes, [], stay_days,
                    provider.name))
                stale = set(pair_errors)
                errors = [e for e in errors if e not in stale]
                log.info("route %s/%s retry recovered %d quotes",
                         route, cabin, len(quotes))

        thresholds = db.get_thresholds(conn)
        prior = db.last_completed_poll(conn)
        fired = alerts_mod.evaluate_alerts(
            conn, all_quotes, app.primary_carrier, thresholds,
            prior["id"] if prior else None, now,
            cooldown_hours=settings.alert_cooldown_hours)
        for alert in fired:
            db.insert_alert(conn, alert.model_dump(mode="json"))
            delivered = []
            for n in notifiers:
                if await n.send(alert):
                    delivered.append(n.name)
            db.set_alert_channels(
                conn, alert.triggered_at, alert.dedupe_key, delivered)
        status = "SUCCESS" if not errors \
            else ("PARTIAL" if all_quotes else "FAILED")
        return _finish(status, len(fired), "; ".join(errors) or None)
    except SearchBudgetExceeded as exc:
        return _finish("PARTIAL", 0, str(exc))
    except Exception as exc:  # a poll must never crash the caller
        log.exception("poll run %s crashed", run_id)
        return _finish("FAILED", 0, str(exc))
