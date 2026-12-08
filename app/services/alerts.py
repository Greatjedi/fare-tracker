"""Alert engine: threshold breach, promo drop, 72h dedupe (spec §4).

Clock is injected — no sleeping, no freezegun needed.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from .. import db
from ..models import Alert, FareQuote

_CABIN_LABEL = {"ECONOMY": "Economy", "BUSINESS": "Business"}


def dedupe_key(route: str, cabin: str, q: FareQuote) -> str:
    return f"{route}:{cabin}:{q.carrier_code}:{q.departure_date}:{q.return_date}"


def _iso(now: datetime) -> str:
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _dedupe_allows(
    conn: sqlite3.Connection, key: str, new_price: int, min_drop: int, since: str,
) -> bool:
    prior = db.find_recent_alert(conn, key, since)
    if prior is None:
        return True
    # Fire only if the price fell at least min_drop below the last alert.
    return new_price <= prior["new_price_sgd"] - min_drop


def _cheapest_competitor(
    quotes: list[FareQuote], alert_carrier: str,
) -> FareQuote | None:
    rivals = [q for q in quotes if q.carrier_code != alert_carrier]
    if not rivals:
        return None
    return min(rivals, key=lambda q: q.price_sgd)


def _summary(comp: FareQuote, alert_price_sgd: int) -> str:
    """'SQ Nonstop S$667 (-S$211 saved)' — or the dearer direction.

    Both sides are effective prices (fare + 20kg bag add-on) so an LCC's
    baggage fee is never hidden. The direction is computed, never assumed: a
    "saving" that is actually a premium would be a lie in the alert body.
    """
    comp_eff = comp.price_sgd + comp.bag_addon_sgd
    diff = comp_eff - alert_price_sgd
    if diff > 0:
        tail = f"(-S${diff} saved)"
    elif diff < 0:
        tail = f"(+S${abs(diff)} dearer)"
    else:
        tail = "(same price)"
    lay = comp.layover_summary or ""
    return f"{comp.carrier_code} {lay} S${comp_eff} {tail}".strip()


def evaluate_alerts(
    conn: sqlite3.Connection,
    quotes: list[FareQuote],
    primary: str,
    thresholds: dict[tuple[str, str], dict],
    prior_run_id: int | None,
    now: datetime,
    cooldown_hours: int = 72,
) -> list[Alert]:
    by_rc: dict[tuple[str, str], list[FareQuote]] = {}
    for q in quotes:
        by_rc.setdefault((q.route, q.cabin), []).append(q)
    prior_lows = db.run_min_prices(conn, prior_run_id) if prior_run_id else {}
    since = (now - timedelta(hours=cooldown_hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    alerts: list[Alert] = []

    for (route, cabin), qs in sorted(by_rc.items()):
        th = thresholds.get((route, cabin))
        if not th:
            continue
        target, min_drop = th["target_price_sgd"], th["min_drop_sgd"]

        # 1) Threshold breach on the cheapest FULL-SERVICE quote, any
        #    carrier (basis BARE). `primary` stays in the signature for
        #    callers but no longer limits which carrier can breach.
        fs_qs = [q for q in qs if q.is_full_service]
        if fs_qs:
            best = min(fs_qs, key=lambda q: q.price_sgd)
            key = dedupe_key(route, cabin, best)
            if best.price_sgd < target and _dedupe_allows(
                    conn, key, best.price_sgd, min_drop, since):
                non_fs = [q for q in qs if not q.is_full_service]
                comp = min(non_fs, key=lambda q: q.price_sgd) if non_fs \
                    else None
                prev = db.prior_snapshot_price(
                    conn, prior_run_id, route, cabin, best.carrier_code,
                    best.departure_date, best.return_date,
                    provider=best.provider)
                alerts.append(Alert(
                    triggered_at=_iso(now), route=route, cabin=cabin,
                    carrier_code=best.carrier_code,
                    carrier_name=best.carrier_name,
                    departure_date=best.departure_date,
                    return_date=best.return_date,
                    prev_price_sgd=prev, new_price_sgd=best.price_sgd,
                    delta_sgd=(best.price_sgd - prev) if prev is not None
                    else None,
                    reason="THRESHOLD_BREACH", basis="BARE",
                    competitor_summary=(_summary(
                        comp, best.price_sgd + best.bag_addon_sgd)
                        if comp else None),
                    dedupe_key=key,
                    bag_addon_sgd=best.bag_addon_sgd))

        # 2) Promo drop vs the prior completed run (effective floor),
        #    compared WITHIN each provider only. A provider switch between
        #    polls (skiplagged 403 -> fli fallback) changes the price basis:
        #    it must neither fire a fake drop nor mask a real one.
        if not prior_lows:
            continue
        by_provider: dict[str | None, list[FareQuote]] = {}
        for q in qs:
            by_provider.setdefault(q.provider, []).append(q)
        for prov, pqs in sorted(by_provider.items(), key=str):
            prior_low = prior_lows.get((route, cabin, prov))
            if prior_low is None:
                continue  # no same-provider baseline: cannot judge a drop
            low_q = min(pqs, key=lambda q: q.price_sgd + q.bag_addon_sgd)
            new_low = low_q.price_sgd + low_q.bag_addon_sgd
            if prior_low - new_low < min_drop:  # also the FX-noise floor
                continue
            key = dedupe_key(route, cabin, low_q)
            if not _dedupe_allows(conn, key, new_low, min_drop, since):
                continue
            comp = _cheapest_competitor(pqs, low_q.carrier_code)
            alerts.append(Alert(
                triggered_at=_iso(now), route=route, cabin=cabin,
                carrier_code=low_q.carrier_code,
                carrier_name=low_q.carrier_name,
                departure_date=low_q.departure_date,
                return_date=low_q.return_date,
                prev_price_sgd=prior_low, new_price_sgd=new_low,
                delta_sgd=new_low - prior_low, reason="PROMO_DROP",
                basis="EFFECTIVE" if low_q.bag_addon_sgd else "BARE",
                competitor_summary=_summary(comp, new_low) if comp else None,
                dedupe_key=key, bag_addon_sgd=low_q.bag_addon_sgd))
    return alerts
