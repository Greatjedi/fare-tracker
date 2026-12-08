"""GET /api/carriers — carrier benchmark rows from DB month buckets (A4/A7)."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from .. import db
from ..config import AppConfig
from .deps import get_config, get_db

router = APIRouter()

NO_DATA = JSONResponse(status_code=503, content={"detail": "no data yet"})


def _routing(row: sqlite3.Row) -> str:
    if row["stops"] < 0:
        # Unknown routing is rendered honestly, never as a guess.
        return "Routing unknown"
    h, m = divmod(row["duration_minutes"], 60)
    dur = f"{h}h {m:02d}m"
    if row["stops"] == 0:
        return f"Nonstop • {dur}"
    return f"{row['stops']} stop{'s' if row['stops'] > 1 else ''} • {dur}"


def _row(conn: sqlite3.Connection, route: str, code: str,
         config: AppConfig) -> dict:
    bench = db.carrier_benchmark(conn, route, code)
    latest = bench["latest"]
    eco = bench["eco_buckets"][:3]
    eco_low = eco[0][1] if eco else None
    biz = bench["biz_min"]
    bag = latest["bag_addon_sgd"] if latest else 0
    try:
        carrier = config.carrier(code)
        airline, is_fsc = f"{carrier.name} ({code})", carrier.is_full_service
    except KeyError:
        airline, is_fsc = code, bool(latest and latest["is_full_service"])
    if latest is not None:
        is_fsc = bool(latest["is_full_service"])
    return {
        "id": f"{code.lower()}-{route.lower()}",
        "dest": route,
        "routeLabel": f"{config.origin} ↔ {config.destinations.get(route, [route])[0]}",
        "airline": airline,
        "code": code,
        "isPrimary": code == config.primary_carrier,
        "isFSC": is_fsc,
        "isNonstop": bool(latest and latest["stops"] == 0),
        "routing": _routing(latest) if latest else None,
        "ecoLow": eco_low,
        "ecoShoulder": eco[1][1] if len(eco) > 1 else None,
        "ecoPeak": eco[2][1] if len(eco) > 2 else None,
        "bizPrice": biz,
        "bizEcoMultiplier": round(biz / eco_low, 1) if biz and eco_low else None,
        "bagAddonSgd": bag,
        "bagFeeVerified": bool(latest and latest["bag_fee_verified"]),
        "effectiveEco": eco_low + bag if eco_low is not None else None,
        "effectiveBiz": biz + bag if biz is not None else None,
        "notes": config.strategy.get(route),
        "url": latest["booking_url"] if latest else None,
    }


@router.get("/carriers")
def carriers(
    dest: str = "ALL",
    type: str = "ALL",
    q: str = "",
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
):
    try:
        if not db.has_snapshots(conn):
            return NO_DATA
        routes = [dest] if dest != "ALL" else list(config.destinations)
        rows = [_row(conn, route, code, config)
                for route, code in db.carrier_pairs(conn, routes)]
        t = type.upper()
        if t == "CX":
            rows = [r for r in rows if r["isPrimary"]]
        elif t == "FSC":
            rows = [r for r in rows if r["isFSC"]]
        elif t == "NONSTOP":
            rows = [r for r in rows if r["isNonstop"]]
        if q:
            needle = q.lower()
            rows = [r for r in rows
                    if needle in r["airline"].lower()
                    or needle in (r["routing"] or "").lower()
                    or needle in r["dest"].lower()]
        return {"rows": rows}
    except sqlite3.Error:
        return NO_DATA
