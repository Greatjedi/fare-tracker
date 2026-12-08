"""GET/PUT /api/thresholds — six route/cabin rows, seeded from config.yaml."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .. import db
from ..config import AppConfig, seed_rows
from .deps import get_config, get_db

router = APIRouter()

CABINS = ("ECONOMY", "BUSINESS")


class ThresholdIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: str
    cabin: str
    targetPrice: int = Field(gt=0)
    minDrop: int = Field(ge=1)


class ThresholdsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thresholds: list[ThresholdIn]


def _rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT route, cabin, target_price_sgd, min_drop_sgd, updated_at"
        " FROM threshold_config").fetchall()


def _payload(conn: sqlite3.Connection, config: AppConfig) -> dict:
    try:
        rows = _rows(conn)
    except sqlite3.OperationalError:  # schema not initialized yet
        rows = []
    if not rows:
        db.init_db(conn, seed_rows(config))
        rows = _rows(conn)
    route_order = {r: i for i, r in enumerate(config.thresholds.model_dump())}
    cabin_order = {c: i for i, c in enumerate(CABINS)}
    rows = sorted(rows, key=lambda r: (
        route_order.get(r["route"], 99), cabin_order.get(r["cabin"], 99)))
    return {"route": None, "thresholds": [
        {"route": r["route"], "cabin": r["cabin"],
         "targetPrice": r["target_price_sgd"], "minDrop": r["min_drop_sgd"],
         "updatedAt": r["updated_at"]} for r in rows]}


@router.get("/thresholds")
def get_thresholds(
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
) -> dict:
    return _payload(conn, config)


@router.put("/thresholds")
def put_thresholds(
    body: ThresholdsIn,
    conn: sqlite3.Connection = Depends(get_db),
    config: AppConfig = Depends(get_config),
) -> dict:
    valid_routes = set(config.thresholds.model_dump())
    for t in body.thresholds:
        cabin = t.cabin.upper()
        if t.route not in valid_routes:
            raise HTTPException(
                422, f"unknown route {t.route!r}; expected one of "
                      f"{sorted(valid_routes)}")
        if cabin not in CABINS:
            raise HTTPException(
                422, f"unknown cabin {t.cabin!r}; expected ECONOMY or BUSINESS")
        db.upsert_thresholds(conn, t.route, cabin, t.targetPrice, t.minDrop)
    return _payload(conn, config)
