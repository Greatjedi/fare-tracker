"""GET /api/trends — aligned per-destination price series (amendment A7)."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from .. import db
from ..config import AppConfig
from .deps import get_config, get_db

router = APIRouter()

NO_DATA = JSONResponse(status_code=503, content={"detail": "no data yet"})
CABINS = ("ECONOMY", "BUSINESS")


def _dest_name(route: str, config: AppConfig) -> str:
    info = config.destination_info.get(route)
    city = info.name if info and info.name else route
    return f"{city} ({'/'.join(config.destinations.get(route, [route]))})"


def _series_for(route: str, cabin: str, conn: sqlite3.Connection,
                config: AppConfig) -> dict[str, tuple]:
    return {d: (p, b, e) for d, p, b, e in
            db.trend_points(conn, route, cabin, config.primary_carrier)}


@router.get("/trends")
def trends(
    dest: str = "ALL",
    cabin: str = "COMPARE",
    month: str = "ALL",
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
):
    try:
        if not db.has_snapshots(conn):
            return NO_DATA
        cabin_u = cabin.upper()
        cabins = CABINS if cabin_u == "COMPARE" else (cabin_u,)
        routes = [dest] if dest != "ALL" else list(config.destinations)
        destinations: dict[str, dict] = {}
        for route in routes:
            series = {c: _series_for(route, c, conn, config) for c in cabins}
            dates = sorted({d for s in series.values() for d in s})
            if month != "ALL":
                dates = [d for d in dates if d.startswith(month)]
            entry: dict = {"name": _dest_name(route, config), "dates": dates}
            for c in cabins:
                s = series[c]
                entry[c.lower()] = {
                    "primary": [s.get(d, (None, None, None))[0] for d in dates],
                    "marketLowBare": [s.get(d, (None, None, None))[1]
                                      for d in dates],
                    "marketLow20kg": [s.get(d, (None, None, None))[2]
                                      for d in dates],
                }
            destinations[route] = entry
        return {"destinations": destinations}
    except sqlite3.Error:
        return NO_DATA
