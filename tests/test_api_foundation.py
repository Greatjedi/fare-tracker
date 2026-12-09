"""J1: /api/health, /api/alerts, /api/thresholds against a temp DB."""
import asyncio
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import deps
from app.config import Settings, load_config, seed_rows
from app.main import app
from app.providers.mock import MockProvider
from app.services.poller import run_poll

NOW = datetime(2027, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
D0 = date(2027, 1, 13)
CONFIG = "tests/fixtures/config_3city.yaml"


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "fares.db"
    settings = Settings(database_path=db_path)
    config = load_config(CONFIG)
    conn = db.get_connection(db_path)
    db.init_db(conn, seed_rows(config))
    conn.close()
    app.state.config = config
    app.dependency_overrides[deps.get_settings] = lambda: settings
    yield TestClient(app)
    app.dependency_overrides.clear()


def _seed_poll(tmp_path):
    settings = Settings(database_path=tmp_path / "fares.db")
    config = load_config(CONFIG)
    provider = MockProvider(
        primary_carrier=config.primary_carrier,
        carrier_names={c.code: c.name for c in config.carriers})
    conn = db.get_connection(settings.database_path)
    try:
        asyncio.run(run_poll(conn, config, provider, settings=settings,
                             now=NOW, departure_date=D0))
    finally:
        conn.close()


def _insert_alerts(tmp_path, n):
    conn = db.get_connection(tmp_path / "fares.db")
    for i in range(n):
        db.insert_alert(conn, {
            "triggered_at": f"2027-01-10T12:00:0{i}Z",
            "route": "PVG" if i % 2 else "HKG", "cabin": "ECONOMY",
            "carrier_code": "CX",
            "departure_date": "2027-01-13", "return_date": "2027-01-25",
            "prev_price_sgd": 475, "new_price_sgd": 456, "delta_sgd": -19,
            "reason": "PROMO_DROP", "basis": "BARE",
            "competitor_summary": "SQ nonstop S$667 (-S$211 saved)",
            "dedupe_key": f"test-{i}", "delivered_channels": ["ntfy"],
        })
    conn.close()


# ------------------------------------------------------------- empty DB --

def test_health_empty_db_503(client):
    r = client.get("/api/health")
    assert r.status_code == 503
    assert r.json() == {"detail": "no data yet"}


def test_alerts_empty_db_503(client):
    r = client.get("/api/alerts")
    assert r.status_code == 503
    assert r.json() == {"detail": "no data yet"}


# ---------------------------------------------------------------- health --

def test_health_shape(client, tmp_path):
    _seed_poll(tmp_path)
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["provider"] == "mock"
    assert body["version"] == "0.1.0"
    assert body["last_poll"]["status"] == "SUCCESS"
    assert body["last_poll"]["completed_at"]
    assert "queries_executed" in body["last_poll"]
    assert "alerts_triggered" in body["last_poll"]


# ---------------------------------------------------------------- alerts --

def test_alerts_shape_and_order(client, tmp_path):
    _seed_poll(tmp_path)
    _insert_alerts(tmp_path, 2)
    r = client.get("/api/alerts")
    assert r.status_code == 200
    alerts = r.json()["alerts"]
    assert len(alerts) == 2
    assert alerts[0]["triggeredAt"] > alerts[1]["triggeredAt"]  # newest first
    a = alerts[0]
    assert a["route"] == "PVG" and a["cabin"] == "ECONOMY"
    assert a["carrier"] == "CX" and a["carrierName"] == "Cathay Pacific"
    assert (a["prevPrice"], a["newPrice"], a["delta"]) == (475, 456, -19)
    assert a["reason"] == "PROMO_DROP" and a["basis"] == "BARE"
    assert a["competitorSummary"].startswith("SQ")
    assert a["deliveredTo"] == ["ntfy"]
    assert set(a) == {"id", "triggeredAt", "route", "cabin", "carrier",
                      "carrierName", "departureDate", "returnDate",
                      "prevPrice", "newPrice", "delta", "reason", "basis",
                      "routing", "competitorSummary", "deliveredTo"}


def test_alerts_limit_and_route_filter(client, tmp_path):
    _seed_poll(tmp_path)
    _insert_alerts(tmp_path, 3)  # routes: HKG, PVG, HKG
    assert len(client.get("/api/alerts", params={"limit": 2}).json()["alerts"]) == 2
    pvg = client.get("/api/alerts", params={"route": "PVG"}).json()["alerts"]
    assert len(pvg) == 1 and pvg[0]["route"] == "PVG"


# ------------------------------------------------------------- thresholds --

def test_thresholds_get_six_rows_seeded(client):
    r = client.get("/api/thresholds")
    assert r.status_code == 200
    body = r.json()
    assert body["route"] is None
    rows = body["thresholds"]
    assert len(rows) == 6
    by = {(x["route"], x["cabin"]): x for x in rows}
    assert by[("HKG", "ECONOMY")]["targetPrice"] == 400
    assert by[("HKG", "ECONOMY")]["minDrop"] == 15
    assert by[("PVG", "BUSINESS")]["targetPrice"] == 3200
    assert all(x["updatedAt"] for x in rows)
    assert [x["route"] for x in rows] == ["HKG"] * 2 + ["PVG"] * 2 + ["TYO"] * 2


def test_thresholds_put_roundtrip(client):
    r = client.put("/api/thresholds", json={
        "thresholds": [{"route": "HKG", "cabin": "ECONOMY",
                        "targetPrice": 380, "minDrop": 20}]})
    assert r.status_code == 200
    by = {(x["route"], x["cabin"]): x
          for x in r.json()["thresholds"]}
    assert by[("HKG", "ECONOMY")]["targetPrice"] == 380
    assert by[("HKG", "ECONOMY")]["minDrop"] == 20
    assert by[("HKG", "BUSINESS")]["targetPrice"] == 2200  # untouched


@pytest.mark.parametrize("payload", [
    {"thresholds": [{"route": "HKG", "cabin": "ECONOMY",
                     "targetPrice": 380, "minDrop": 15, "bogus": 1}]},
    {"thresholds": [{"route": "LAX", "cabin": "ECONOMY",
                     "targetPrice": 380, "minDrop": 15}]},
    {"thresholds": [{"route": "HKG", "cabin": "FIRST",
                     "targetPrice": 380, "minDrop": 15}]},
    {"thresholds": [{"route": "HKG", "cabin": "ECONOMY",
                     "targetPrice": 0, "minDrop": 15}]},
    {"thresholds": [{"route": "HKG", "cabin": "ECONOMY",
                     "targetPrice": 380, "minDrop": 0}]},
])
def test_thresholds_put_422(client, payload):
    assert client.put("/api/thresholds", json=payload).status_code == 422


def test_health_reports_failed_run_as_degraded(tmp_path):
    """A FAILED run after a SUCCESS must not read as healthy."""
    db_path = tmp_path / "fares.db"
    settings = Settings(database_path=db_path)
    config = load_config(CONFIG)
    conn = db.get_connection(db_path)
    db.init_db(conn, seed_rows(config))
    good = db.insert_poll_run(conn)
    db.finish_poll_run(conn, good, "SUCCESS", queries_executed=6)
    bad = db.insert_poll_run(conn)
    db.finish_poll_run(conn, bad, "FAILED", queries_executed=0,
                       error_message="provider down")
    conn.close()
    app.state.config = config
    app.dependency_overrides[deps.get_settings] = lambda: settings
    try:
        body = TestClient(app).get("/api/health").json()
        assert body["status"] == "degraded"
        assert body["last_poll"]["status"] == "FAILED"
    finally:
        app.dependency_overrides.clear()
