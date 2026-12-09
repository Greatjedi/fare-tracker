"""J2: /api/trends, /api/carriers, /api/dashboard, /api/poll/trigger."""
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
D1 = date(2027, 1, 25)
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
    app.state.last_poll_trigger = None  # fresh rate-limit window per test
    app.dependency_overrides[deps.get_settings] = lambda: settings
    yield TestClient(app)
    app.dependency_overrides.clear()


def _seed_poll(tmp_path):
    settings = Settings(database_path=tmp_path / "fares.db")
    config = load_config(CONFIG)
    provider = MockProvider(
        primary_carrier=config.primary_carrier,
        carrier_names={c.code: c.name for c in config.carriers})
    # rivals/full_service would shrink the carrier set per route/cabin
    # (config.yaml has both); these tests exercise the full
    # primary + lcc_reference_carriers benchmark.
    config = config.model_copy(update={"rivals": {}, "full_service": {}})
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
            "dedupe_key": f"j2-{i}", "delivered_channels": ["ntfy"],
        })
    conn.close()


# ------------------------------------------------------------- empty DB --

def test_trends_empty_db_503(client):
    r = client.get("/api/trends")
    assert r.status_code == 503 and r.json() == {"detail": "no data yet"}


def test_carriers_empty_db_503(client):
    assert client.get("/api/carriers").status_code == 503


def test_dashboard_empty_db_503(client):
    assert client.get("/api/dashboard").status_code == 503


# ---------------------------------------------------------------- trends --

def test_trends_compare_shape_and_alignment(client, tmp_path):
    _seed_poll(tmp_path)
    body = client.get("/api/trends",
                      params={"dest": "HKG", "cabin": "COMPARE"}).json()
    hkg = body["destinations"]["HKG"]
    assert hkg["name"] == "Hong Kong (HKG)"
    dates = hkg["dates"]
    assert len(dates) == 60  # mock calendar: 60 days from 2027-01-13
    assert dates == sorted(dates)
    for cabin in ("economy", "business"):
        s = hkg[cabin]
        assert len(s["primary"]) == len(dates)
        assert len(s["marketLowBare"]) == len(dates)
        assert len(s["marketLow20kg"]) == len(dates)
        assert all(v is not None for v in s["marketLowBare"])
        # effective >= bare pointwise (bag add-ons never subtract)
        assert all(e is None or b is None or e >= b
                   for e, b in zip(s["marketLow20kg"], s["marketLowBare"]))
    # primary (CX) only quoted on 2027-01-13: null everywhere else
    primary = hkg["economy"]["primary"]
    non_null = [(i, v) for i, v in enumerate(primary) if v is not None]
    assert len(non_null) == 1 and dates[non_null[0][0]] == "2027-01-13"


def test_trends_single_cabin(client, tmp_path):
    _seed_poll(tmp_path)
    hkg = client.get("/api/trends",
                     params={"dest": "HKG", "cabin": "ECONOMY"}
                     ).json()["destinations"]["HKG"]
    assert "economy" in hkg and "business" not in hkg


def test_trends_all_destinations(client, tmp_path):
    _seed_poll(tmp_path)
    body = client.get("/api/trends", params={"cabin": "BUSINESS"}).json()
    assert set(body["destinations"]) == {"HKG", "PVG", "TYO"}
    assert body["destinations"]["PVG"]["name"] == "Shanghai (PVG/SHA)"
    assert body["destinations"]["TYO"]["name"] == "Tokyo (NRT/HND)"


def test_trends_month_filter_truncates_series(client, tmp_path):
    _seed_poll(tmp_path)
    feb = client.get("/api/trends",
                     params={"dest": "HKG", "cabin": "COMPARE",
                             "month": "2027-02"}).json()["destinations"]["HKG"]
    assert feb["dates"] and all(d.startswith("2027-02") for d in feb["dates"])
    n = len(feb["dates"])
    assert n == 28  # Jan 13 + 60 days window covers all of Feb 2027
    for cabin in ("economy", "business"):
        s = feb[cabin]
        assert len(s["primary"]) == n
        assert len(s["marketLowBare"]) == n
        assert len(s["marketLow20kg"]) == n


# ------------------------------------------------------------- carriers --

def test_carriers_shape(client, tmp_path):
    _seed_poll(tmp_path)
    rows = client.get("/api/carriers", params={"dest": "HKG"}).json()["rows"]
    by_code = {r["code"]: r for r in rows}
    assert set(by_code) == {"CX", "TR", "ZG", "9C"}
    cx = by_code["CX"]
    assert cx["id"] == "cx-hkg"
    assert cx["routeLabel"] == "SIN ↔ HKG"
    assert cx["airline"] == "Cathay Pacific (CX)"
    assert cx["isPrimary"] and cx["isFSC"] and cx["isNonstop"]
    assert cx["ecoLow"] and cx["ecoShoulder"] is None and cx["ecoPeak"] is None
    assert cx["bagAddonSgd"] == 0 and cx["bagFeeVerified"] is True
    assert cx["effectiveEco"] == cx["ecoLow"]
    assert cx["effectiveBiz"] == cx["bizPrice"]
    assert cx["bizEcoMultiplier"] == round(cx["bizPrice"] / cx["ecoLow"], 1)
    assert cx["routing"].startswith("Nonstop • ")
    assert cx["notes"]  # strategy prose from config.yaml
    tr = by_code["TR"]
    assert not tr["isPrimary"] and not tr["isFSC"] and not tr["isNonstop"]
    assert tr["bagAddonSgd"] == 80 and tr["bagFeeVerified"] is False
    assert tr["effectiveEco"] == tr["ecoLow"] + 80
    assert set(cx) == {"id", "dest", "routeLabel", "airline", "code",
                       "isPrimary", "isFSC", "isNonstop", "routing",
                       "ecoLow", "ecoShoulder", "ecoPeak", "bizPrice",
                       "bizEcoMultiplier", "bagAddonSgd", "bagFeeVerified",
                       "effectiveEco", "effectiveBiz", "notes", "url"}


@pytest.mark.parametrize("type,expect", [
    ("CX", {"CX"}), ("FSC", {"CX"}), ("NONSTOP", {"CX"}),
    ("ALL", {"CX", "TR", "ZG", "9C"}),
])
def test_carriers_filters(client, tmp_path, type, expect):
    _seed_poll(tmp_path)
    rows = client.get("/api/carriers",
                      params={"dest": "HKG", "type": type}).json()["rows"]
    assert {r["code"] for r in rows} == expect


def test_carriers_q_substring_case_insensitive(client, tmp_path):
    _seed_poll(tmp_path)
    rows = client.get("/api/carriers",
                      params={"dest": "HKG", "q": "scoot"}).json()["rows"]
    assert [r["code"] for r in rows] == ["TR"]


def test_carriers_all_destinations(client, tmp_path):
    _seed_poll(tmp_path)
    rows = client.get("/api/carriers").json()["rows"]
    assert {r["dest"] for r in rows} == {"HKG", "PVG", "TYO"}
    assert len(rows) == 12  # 4 carriers x 3 routes


# ------------------------------------------------------------- dashboard --

def test_dashboard_shape(client, tmp_path):
    _seed_poll(tmp_path)
    _insert_alerts(tmp_path, 2)
    body = client.get("/api/dashboard").json()
    assert set(body) == {"kpis", "alerts", "strategy", "rivals", "lastPoll"}

    kpis = body["kpis"]
    assert set(kpis) == {"HKG", "PVG", "TYO", "bestWindow"}
    for route in ("HKG", "PVG", "TYO"):
        assert kpis[route]["economy"] and kpis[route]["business"]
        assert kpis[route]["multiplier"] == round(
            kpis[route]["business"] / kpis[route]["economy"], 1)
    assert set(kpis["bestWindow"]) == {"route", "date", "price"}

    assert len(body["alerts"]) == 2  # limited to 4, we seeded 2
    assert body["alerts"][0]["route"] == "PVG"

    strategy = body["strategy"]
    assert {x["route"] for x in strategy["routes"]} == {"HKG", "PVG", "TYO"}
    hkg_strategy = next(x for x in strategy["routes"] if x["route"] == "HKG")
    config = load_config(CONFIG)
    assert hkg_strategy["strategy"] == config.strategy["HKG"]  # verbatim

    rivals = body["rivals"]
    assert set(rivals) == {"HKG", "PVG", "TYO"}
    # mock: only CX is nonstop, so no non-primary nonstop FSC rival
    assert rivals["HKG"].get("bestNonstopFsc") is None
    floor = rivals["HKG"]["lccFloor"]
    assert floor["carrier"] in ("TR", "ZG", "9C")
    assert floor["effective"] == floor["price"] + floor["bagAddonSgd"]
    assert floor["bagFeeVerified"] is False

    assert body["lastPoll"]["status"] == "SUCCESS"
    assert body["lastPoll"]["completedAt"]


# ------------------------------------------------------------------ poll --

def test_poll_trigger_202_then_429(client, tmp_path):
    r1 = client.post("/api/poll/trigger")
    assert r1.status_code == 202
    run_id = r1.json()["runId"]
    assert isinstance(run_id, int)
    # background task ran with the mock provider: the run completed
    conn = db.get_connection(tmp_path / "fares.db")
    run = conn.execute(
        "SELECT * FROM poll_runs WHERE id=?", (run_id,)).fetchone()
    conn.close()
    assert run["status"] == "SUCCESS"
    assert client.get("/api/health").json()["last_poll"]["status"] == "SUCCESS"

    r2 = client.post("/api/poll/trigger")
    assert r2.status_code == 429
    body = r2.json()
    assert body["retryAfterSeconds"] >= 1
    assert body["retryAfterSeconds"] <= 300
    assert "detail" in body


def test_carriers_unknown_stops_render_honestly(client, tmp_path):
    """stops == -1 (fli could not determine routing) must render as
    'Routing unknown', never as nonstop, and stay out of the NONSTOP filter."""
    _seed_poll(tmp_path)
    conn = db.get_connection(tmp_path / "fares.db")
    run = db.last_poll_run(conn)["id"]
    db.insert_snapshots(conn, [(
        run, "2027-01-10T04:00:00Z", "HKG", "SIN", "HKG", "MU", "China Eastern",
        1, "ECONOMY", D0.isoformat(), D1.isoformat(), 12, -1, 0,
        "Unknown routing", 480, 0, 1, None, "fli")])
    conn.close()
    rows = client.get("/api/carriers", params={"dest": "HKG"}).json()["rows"]
    mu = next(r for r in rows if r["code"] == "MU")
    assert mu["routing"] == "Routing unknown"
    assert mu["isNonstop"] is False
    nonstop = client.get("/api/carriers",
                         params={"dest": "HKG", "type": "NONSTOP"}
                         ).json()["rows"]
    assert "MU" not in {r["code"] for r in nonstop}
