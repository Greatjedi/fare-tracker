"""GET /api/alerts — newest first, optional route filter."""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from .. import db
from ..config import AppConfig
from .deps import get_config, get_db

router = APIRouter()

NO_DATA = JSONResponse(status_code=503, content={"detail": "no data yet"})


def _carrier_name(config: AppConfig, code: str) -> str:
    try:
        return config.carrier(code).name
    except KeyError:
        return code


@router.get("/alerts")
def alerts(
    limit: int = 20,
    route: str | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
) -> dict:
    try:
        if db.last_completed_poll(conn) is None:
            return NO_DATA
        rows = db.recent_alerts(conn, limit)
    except sqlite3.Error:
        return NO_DATA
    out = []
    for r in rows:
        if route is not None and r["route"] != route:
            continue
        delivered = r["delivered_channels"]
        out.append({
            "id": r["id"],
            "triggeredAt": r["triggered_at"],
            "route": r["route"],
            "cabin": r["cabin"],
            "carrier": r["carrier_code"],
            "carrierName": _carrier_name(config, r["carrier_code"]),
            "departureDate": r["departure_date"],
            "returnDate": r["return_date"],
            "prevPrice": r["prev_price_sgd"],
            "newPrice": r["new_price_sgd"],
            "delta": r["delta_sgd"],
            "reason": r["reason"],
            "basis": r["basis"],
            "routing": None,  # alert_history has no routing column (Build A)
            "competitorSummary": r["competitor_summary"],
            "deliveredTo": json.loads(delivered) if delivered else [],
        })
    return {"alerts": out}
