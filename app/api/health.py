"""GET /api/health — service state plus the last completed poll run."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from .. import db
from ..config import Settings
from .deps import get_db, get_settings

router = APIRouter()

NO_DATA = JSONResponse(status_code=503, content={"detail": "no data yet"})


@router.get("/health")
def health(
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    try:
        latest = db.last_poll_run(conn)
    except sqlite3.Error:
        return NO_DATA
    if latest is None:
        return NO_DATA
    return {
        # A FAILED run must read as degraded: a health check that stays "ok"
        # while every poll fails is worse than no check.
        "status": "degraded" if latest["status"] in ("PARTIAL", "FAILED")
                  else "ok",
        "scheduler_next_run": None,  # scheduler arrives in J6
        "last_poll": {
            "status": latest["status"],
            "completed_at": latest["completed_at"],
            "queries_executed": latest["queries_executed"],
            "alerts_triggered": latest["alerts_triggered"],
        },
        "provider": settings.flight_provider,
        "version": "0.1.0",
    }
