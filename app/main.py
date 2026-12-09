"""Flight-tracker API: /api routers plus the static frontend mount at /."""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .api import (alerts, carriers, dashboard, health, history, poll, push,
                  summary, thresholds, trends)
from .cli import build_notifiers, build_provider
from .config import Settings, default_config_path, load_config, seed_rows
from .services.poller import run_poll
from .services.range_scan import run_range_scan

logging.basicConfig(level=logging.INFO,
                    format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("flight-tracker")

# FLIGHT_TRACKER_FRONTEND_DIR lets an instance serve a frozen copy of the
# frontend (e.g. while the working tree is mid-edit).
FRONTEND_DIR = Path(os.environ.get("FLIGHT_TRACKER_FRONTEND_DIR")
                    or Path(__file__).resolve().parent.parent / "frontend")


def _scheduler_enabled() -> bool:
    """Off under pytest and when FLIGHT_TRACKER_NO_SCHEDULER is set."""
    if os.environ.get("FLIGHT_TRACKER_NO_SCHEDULER"):
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    return True


async def _scheduled_poll(app: FastAPI) -> None:
    settings: Settings = app.state.settings
    config = app.state.config
    provider = build_provider(settings, config, settings.flight_provider)
    conn = db.get_connection(settings.database_path)
    try:
        result = await run_poll(
            conn, config, provider, settings=settings,
            notifiers=build_notifiers(settings))
        log.info("scheduled poll finished: %s (%d queries)",
                 result.get("status"), result.get("queries", 0))
        # Daily range scan runs right after the poll, in the same job.
        # A crash here is logged and never raised out of the job: the
        # near-date poll already succeeded and must stay that way.
        try:
            scan = await run_range_scan(
                conn, config,
                build_provider(settings, config, "fli"))
            log.info("scheduled range scan finished: %s (%d rows, %d calls)",
                     scan.get("status"), scan.get("rows", 0),
                     scan.get("calls", 0))
        except Exception:
            log.exception("scheduled range scan crashed")
        # Web push alerts run after the range scan, in their own try/except:
        # a push failure never fails the job.
        if settings.push_enabled:
            try:
                from .services.push import send_push_alerts
                counts = await send_push_alerts(conn, config, settings)
                log.info("push alerts: %s", counts)
            except Exception:
                log.exception("scheduled push alerts crashed")
    finally:
        conn.close()


def _start_scheduler(app: FastAPI) -> AsyncIOScheduler:
    settings: Settings = app.state.settings
    cron = settings.poll_cron_expression
    if settings.poll_cron_hours is not None and settings.poll_cron is None:
        log.warning("POLL_CRON_HOURS is deprecated; use POLL_CRON "
                    "(accepted %r)", cron)
    scheduler = AsyncIOScheduler(timezone=settings.timezone)
    scheduler.add_job(_scheduled_poll,
                      CronTrigger.from_crontab(cron, timezone=settings.timezone),
                      args=[app], id="poll", max_instances=1, coalesce=True)
    scheduler.start()
    next_run = scheduler.get_job("poll").next_run_time
    log.info("scheduler started: poll cron %r in %s, next run %s",
             cron, settings.timezone, next_run)
    return scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    app.state.settings = settings
    app.state.config = load_config(default_config_path())
    conn = db.get_connection(settings.database_path)
    db.init_db(conn, seed_rows(app.state.config))  # idempotent, seeds thresholds
    conn.close()
    scheduler = _start_scheduler(app) if _scheduler_enabled() else None
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)
            log.info("scheduler stopped")


def create_app() -> FastAPI:
    app = FastAPI(title="flight-tracker", version="0.1.0", lifespan=lifespan)

    # HTML pages are served through here (registered BEFORE the static
    # mount) so {{SITE_URL}} placeholders resolve per deployment: with
    # SITE_URL set they are substituted (trailing slash stripped); with it
    # unset the lines carrying the placeholder are removed entirely.
    def serve_page(name: str) -> HTMLResponse:
        settings = getattr(app.state, "settings", None)
        site_url = settings.site_url if settings is not None \
            else Settings().site_url
        html = (FRONTEND_DIR / name).read_text(encoding="utf-8")
        if site_url:
            html = html.replace("{{SITE_URL}}", site_url.rstrip("/"))
        else:
            html = "".join(line for line in html.splitlines(keepends=True)
                           if "{{SITE_URL}}" not in line)
        return HTMLResponse(html,
                            headers={"Cache-Control": "no-cache"})

    # methods include HEAD explicitly (FastAPI's GET decorator does not add
    # it), so HEAD never falls through to StaticFiles' raw copy.
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/index.html", methods=["GET", "HEAD"],
                   include_in_schema=False)
    async def index_page() -> HTMLResponse:
        return serve_page("index.html")

    @app.api_route("/details.html", methods=["GET", "HEAD"],
                   include_in_schema=False)
    async def details_page() -> HTMLResponse:
        return serve_page("details.html")

    app.include_router(health.router, prefix="/api")
    app.include_router(alerts.router, prefix="/api")
    app.include_router(thresholds.router, prefix="/api")
    app.include_router(trends.router, prefix="/api")
    app.include_router(history.router, prefix="/api")
    app.include_router(push.router, prefix="/api")
    app.include_router(carriers.router, prefix="/api")
    app.include_router(dashboard.router, prefix="/api")
    app.include_router(poll.router, prefix="/api")
    app.include_router(summary.router, prefix="/api")
    if FRONTEND_DIR.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True),
                  name="frontend")
    return app


app = create_app()
