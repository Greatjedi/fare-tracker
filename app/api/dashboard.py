"""GET /api/dashboard — one payload for first paint (KPIs, alerts, strategy)."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from .. import db
from ..config import AppConfig
from .alerts import alerts as _alerts_endpoint
from .deps import get_config, get_db

router = APIRouter()

NO_DATA = JSONResponse(status_code=503, content={"detail": "no data yet"})


def _routing(row: sqlite3.Row) -> str:
    h, m = divmod(row["duration_minutes"], 60)
    return f"Nonstop • {h}h {m:02d}m"


def _kpis(conn: sqlite3.Connection, config: AppConfig) -> dict:
    run = db.last_completed_poll(conn)
    rows = db.run_primary_lowest(conn, run["id"], config.primary_carrier)
    kpis: dict[str, dict] = {}
    best: tuple[str, str, int] | None = None
    for r in rows:
        cabin = r["cabin"].lower()
        k = kpis.setdefault(r["route"], {})
        k[cabin] = min(k.get(cabin, r["low"]), r["low"])
        if r["cabin"] == "ECONOMY" and (best is None or r["low"] < best[2]):
            best = (r["route"], r["departure_date"], r["low"])
    out = {}
    for route in config.destinations:
        eco = kpis.get(route, {}).get("economy")
        biz = kpis.get(route, {}).get("business")
        out[route] = {"economy": eco, "business": biz,
                      "multiplier": round(biz / eco, 1) if eco and biz else None}
    if best:
        out["bestWindow"] = {"route": best[0], "date": best[1], "price": best[2]}
    return out


def _rivals(conn: sqlite3.Connection, config: AppConfig) -> dict:
    run = db.last_completed_poll(conn)
    out: dict[str, dict] = {route: {} for route in config.destinations}
    for r in db.run_economy_rows(conn, run["id"]):
        entry = out.setdefault(r["route"], {})
        eff = r["price_sgd"] + r["bag_addon_sgd"]
        if r["is_full_service"] and r["stops"] == 0 \
                and r["carrier_code"] != config.primary_carrier:
            cur = entry.get("bestNonstopFsc")
            if cur is None or r["price_sgd"] < cur["price"]:
                entry["bestNonstopFsc"] = {
                    "carrier": r["carrier_code"],
                    "carrierName": r["carrier_name"],
                    "price": r["price_sgd"], "effective": eff,
                    "routing": _routing(r)}
        if not r["is_full_service"]:
            cur = entry.get("lccFloor")
            if cur is None or eff < cur["effective"]:
                entry["lccFloor"] = {
                    "carrier": r["carrier_code"],
                    "carrierName": r["carrier_name"],
                    "price": r["price_sgd"],
                    "bagAddonSgd": r["bag_addon_sgd"],
                    "effective": eff,
                    "bagFeeVerified": bool(r["bag_fee_verified"])}
    return out


@router.get("/dashboard")
def dashboard(
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
):
    try:
        if not db.has_snapshots(conn):
            return NO_DATA
        run = db.last_poll_run(conn)
        return {
            "kpis": _kpis(conn, config),
            "alerts": _alerts_endpoint(limit=4, conn=conn, config=config)["alerts"],
            "strategy": {
                "routes": [{"route": r, "strategy": s}
                           for r, s in config.strategy.items()],
                "fareBrands": [{"name": b.name, "detail": b.detail}
                               for b in config.fare_brands],
            },
            "rivals": _rivals(conn, config),
            "lastPoll": {"status": run["status"],
                         "completedAt": run["completed_at"]},
        }
    except sqlite3.Error:
        return NO_DATA
