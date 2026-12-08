"""POST /api/poll/trigger — 5-minute cooldown, poll in a background task."""
from __future__ import annotations

import math
import time

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse

from .. import db
from ..cli import build_notifiers, build_provider
from ..config import AppConfig, Settings
from ..services.poller import run_poll
from .deps import get_config, get_settings

router = APIRouter()

COOLDOWN_SECONDS = 300  # protects provider credits (spec §6)


async def _run_poll(run_id: int, settings: Settings, config: AppConfig,
                    provider) -> None:
    conn = db.get_connection(settings.database_path)
    try:
        await run_poll(conn, config, provider, settings=settings,
                       notifiers=build_notifiers(settings), run_id=run_id)
    finally:
        conn.close()


@router.post("/poll/trigger", status_code=202)
async def trigger_poll(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Settings = Depends(get_settings),
):
    now = time.monotonic()
    last = getattr(request.app.state, "last_poll_trigger", None)
    if last is not None:
        wait = COOLDOWN_SECONDS - (now - last)
        if wait > 0:
            return JSONResponse(status_code=429, content={
                "detail": "poll already triggered within the last 5 minutes",
                "retryAfterSeconds": math.ceil(wait)})
    request.app.state.last_poll_trigger = now
    config: AppConfig = get_config(request)
    conn = db.get_connection(settings.database_path)
    try:
        run_id = db.insert_poll_run(conn)
    finally:
        conn.close()
    provider = build_provider(settings, config, settings.flight_provider)
    background_tasks.add_task(_run_poll, run_id, settings, config, provider)
    return {"runId": run_id}
