"""CLI: init-db and one-shot poll. No scheduler here (Build B)."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import date

from . import db
from .config import Settings, default_config_path, load_config, seed_rows
from .models import Cabin
from .notifiers.ntfy import NtfyNotifier
from .notifiers.telegram import TelegramNotifier
from .providers.base import FlightProvider
from .providers.fallback import FallbackProvider
from .providers.fli import FliProvider
from .providers.mock import MockProvider
from .providers.serpapi import SerpApiProvider
from .providers.skiplagged import SkiplaggedProvider
from .services.poller import run_poll
from .services.range_scan import run_range_scan
from .services.push import send_push_alerts

log = logging.getLogger(__name__)

CABIN_VALUES = {"ECONOMY", "BUSINESS"}


def build_provider(settings: Settings, app, name: str) -> FlightProvider:
    names = {c.code: c.name for c in app.carriers}
    lccs = app.lcc_reference_carriers
    common = dict(origin=app.origin, destinations=app.destinations,
                  carrier_names=names, lcc_carriers=lccs)
    if name == "mock":
        return MockProvider(primary_carrier=app.primary_carrier, **common)
    if name == "auto":
        # Skiplagged 403s every call since 2026-12-06; fall back to Google
        # Flights instead of failing the poll outright.
        return FallbackProvider(SkiplaggedProvider(**common),
                                FliProvider(call_spacing=settings.fli_call_spacing_seconds,
                                            **common))
    if name == "skiplagged":
        return SkiplaggedProvider(**common)
    if name == "fli":
        return FliProvider(call_spacing=settings.fli_call_spacing_seconds,
                           **common)
    if name == "serpapi":
        return SerpApiProvider(api_key=settings.serpapi_api_key, **common)
    raise SystemExit(f"unknown provider {name!r}")


def build_notifiers(settings: Settings) -> list:
    out = []
    if settings.ntfy_topic_url:
        out.append(NtfyNotifier(settings.ntfy_topic_url))
    if settings.telegram_bot_token and settings.telegram_chat_id:
        out.append(TelegramNotifier(settings.telegram_bot_token,
                                   settings.telegram_chat_id))
    return out


def cmd_init_db(args: argparse.Namespace) -> None:
    settings = Settings()
    app = load_config(args.config)
    conn = db.get_connection(settings.database_path)
    db.init_db(conn, seed_rows(app))
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    n = conn.execute("SELECT COUNT(*) FROM threshold_config").fetchone()[0]
    print(json.dumps({"db": str(settings.database_path), "tables": tables,
                      "thresholds_seeded": n}))


def _pick_routes(app, wanted: list[str] | None) -> tuple[str, ...]:
    """Requested destination codes (validated against config.yaml), else all."""
    if not wanted:
        return tuple(app.destinations)
    unknown = [r for r in wanted if r not in app.destinations]
    if unknown:
        raise SystemExit(f"unknown route(s) {unknown}; config.yaml has "
                         f"{list(app.destinations)}")
    return tuple(wanted)


def cmd_poll(args: argparse.Namespace) -> None:
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    app = load_config(args.config)
    provider = build_provider(settings, app, args.provider)
    notifiers = [] if args.dry_run else build_notifiers(settings)
    routes = _pick_routes(app, args.routes)
    cabins = tuple(args.cabin) if args.cabin else ("ECONOMY", "BUSINESS")
    dep = date.fromisoformat(args.departure) if args.departure else None
    conn = db.get_connection(settings.database_path)
    result = asyncio.run(run_poll(
        conn, app, provider, settings=settings, notifiers=notifiers,
        routes=routes, cabins=cabins, departure_date=dep))
    print(json.dumps(result))


def cmd_push_alerts(args: argparse.Namespace) -> None:
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    app = load_config(args.config)
    conn = db.get_connection(settings.database_path)
    db.init_db(conn)  # idempotent: creates push_* tables on an older DB
    counts = asyncio.run(send_push_alerts(conn, app, settings,
                                          dry_run=args.dry_run))
    print(json.dumps(counts))


def cmd_scan_range(args: argparse.Namespace) -> None:
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    app = load_config(args.config)
    routes = _pick_routes(app, args.routes)
    if routes != tuple(app.destinations):
        # e.g. a newly added city: scan just it. Readers pick the newest scan
        # per route, so the other cities keep their last full scan.
        app = app.model_copy(update={
            "destinations": {r: app.destinations[r] for r in routes}})
    provider = build_provider(settings, app, "fli")
    conn = db.get_connection(settings.database_path)
    db.init_db(conn)  # idempotent: creates range_* tables on an older DB
    result = asyncio.run(run_range_scan(
        conn, app, provider, stay_days=args.stay_days))
    print(json.dumps(result))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("init-db", help="create data/fares.db and seed thresholds")
    i.add_argument("--config", default=default_config_path())
    i.set_defaults(func=cmd_init_db)

    q = sub.add_parser("poll", help="run one poll cycle")
    q.add_argument("--provider", default=None,
                   help="default: $FLIGHT_PROVIDER or mock")
    q.add_argument("--once", action="store_true",
                   help="one-shot (the only mode in Build A)")
    q.add_argument("--routes", nargs="+", help="destination codes from config.yaml (default: all)")
    q.add_argument("--cabin", nargs="+", choices=sorted(CABIN_VALUES))
    q.add_argument("--departure", default=None, help="YYYY-MM-DD")
    q.add_argument("--dry-run", action="store_true",
                   help="no notifications; snapshots are still stored")
    q.add_argument("--config", default=default_config_path())
    q.set_defaults(func=cmd_poll)

    s = sub.add_parser("scan-range",
                       help="one whole-range full-service scan (~10 months)")
    s.add_argument("--stay-days", type=int, default=12)
    s.add_argument("--routes", nargs="+",
                   help="destination codes from config.yaml (default: all)")
    s.add_argument("--config", default=default_config_path())
    s.set_defaults(func=cmd_scan_range)

    pa = sub.add_parser("push-alerts",
                        help="evaluate web push alerts against current fares")
    pa.add_argument("--dry-run", action="store_true",
                    help="print the counts and titles it would send; no "
                         "network, no state change")
    pa.add_argument("--config", default=default_config_path())
    pa.set_defaults(func=cmd_push_alerts)

    args = p.parse_args(argv)
    if args.cmd == "poll" and args.provider is None:
        args.provider = Settings().flight_provider
    args.func(args)


if __name__ == "__main__":
    main()
