"""Publication support: both destination config forms, $CONFIG_PATH,
/api/summary display metadata, and {{SITE_URL}} page rendering."""
import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import deps
from app.config import Settings, default_config_path, load_config
from app.main import app

# Minimal valid config in the OLD list form: destinations are plain airport
# lists. Thresholds keeps the HKG/PVG/TYO keys the Thresholds model wants.
OLD_FORM = """
origin: SIN
destinations:
  HKG: [HKG]
  PVG: [PVG, SHA]
  TYO: [NRT, HND]
carriers:
  - {code: CX, name: Cathay Pacific, is_full_service: true, baggage: {}}
thresholds:
  HKG: {ECONOMY: {target_price_sgd: 400, min_drop_sgd: 15}}
  PVG: {}
  TYO: {}
"""

# Rich form: HKG carries photo metadata, BKK is photo-less.
RICH_FORM = """
origin: SIN
origin_name: Singapore
destinations:
  HKG:
    name: Hong Kong
    airports: [HKG]
    photo: photos/hkg.jpg
    thumb: photos/hkg-s.jpg
    photo_alt: Victoria Harbour, Hong Kong, at night
    photo_credit: "Tester, CC BY-SA 4.0"
  BKK:
    name: Bangkok
    airports: [BKK]
  KUL: [KUL]
carriers:
  - {code: CX, name: Cathay Pacific, is_full_service: true, baggage: {}}
thresholds:
  HKG: {ECONOMY: {target_price_sgd: 400, min_drop_sgd: 15}}
  PVG: {}
  TYO: {}
"""


def _write(tmp_path, text, name="config.yaml"):
    p = tmp_path / name
    p.write_text(text)
    return p


# ---- config forms ----

def test_old_list_form_name_is_code_no_photo(tmp_path):
    cfg = load_config(_write(tmp_path, OLD_FORM))
    assert cfg.destinations == {"HKG": ["HKG"], "PVG": ["PVG", "SHA"],
                                "TYO": ["NRT", "HND"]}
    assert cfg.origin_name is None
    hkg = cfg.destination_info["HKG"]
    assert hkg.name == "HKG" and hkg.airports == ["HKG"]
    assert hkg.photo is None and hkg.thumb is None
    assert hkg.photo_alt is None and hkg.photo_credit is None


def test_rich_form_metadata_and_normalised_destinations(tmp_path):
    cfg = load_config(_write(tmp_path, RICH_FORM))
    # destinations stays code -> airports for every existing reader
    assert cfg.destinations == {"HKG": ["HKG"], "BKK": ["BKK"],
                                "KUL": ["KUL"]}
    assert cfg.origin_name == "Singapore"
    hkg = cfg.destination_info["HKG"]
    assert (hkg.name, hkg.photo, hkg.thumb) == (
        "Hong Kong", "photos/hkg.jpg", "photos/hkg-s.jpg")
    assert hkg.photo_alt == "Victoria Harbour, Hong Kong, at night"
    assert hkg.photo_credit == "Tester, CC BY-SA 4.0"
    bkk = cfg.destination_info["BKK"]
    assert bkk.name == "Bangkok" and bkk.photo is None
    kul = cfg.destination_info["KUL"]  # old form inside a rich config
    assert kul.name == "KUL" and kul.photo is None


def test_default_config_path_env(monkeypatch, tmp_path):
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    assert default_config_path() == "config.yaml"
    p = _write(tmp_path, OLD_FORM, "custom.yaml")
    monkeypatch.setenv("CONFIG_PATH", str(p))
    assert default_config_path() == str(p)
    assert load_config().destinations["PVG"] == ["PVG", "SHA"]


def test_config_path_env_respected_by_app(monkeypatch, tmp_path):
    p = _write(tmp_path, RICH_FORM)
    monkeypatch.setenv("CONFIG_PATH", str(p))
    monkeypatch.setenv("FLIGHT_TRACKER_NO_SCHEDULER", "1")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "t.db"))
    with TestClient(app) as c:
        cfg = c.app.state.config
        assert cfg.destination_info["HKG"].name == "Hong Kong"
        assert cfg.destination_info["BKK"].photo is None


# ---- /api/summary display fields ----

@pytest.fixture()
def summary_client(tmp_path):
    db_path = tmp_path / "fares.db"
    settings = Settings(database_path=db_path)
    config = load_config(_write(tmp_path, RICH_FORM))
    conn = db.get_connection(db_path)
    db.init_db(conn, [])
    conn.close()
    app.state.config = config
    app.state.test_db_path = db_path
    app.dependency_overrides[deps.get_settings] = lambda: settings
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_summary_origin_and_photo_fields(summary_client):
    conn = db.get_connection(app.state.test_db_path)
    run = db.insert_poll_run(conn, started_at="2026-12-01T00:00:00Z")
    db.finish_poll_run(conn, run, "SUCCESS")
    conn.execute("UPDATE poll_runs SET completed_at='2026-12-01T00:05:00Z'"
                 " WHERE id=?", (run,))
    db.insert_snapshots(conn, [(
        run, "2026-12-01T00:05:00Z", "HKG", "SIN", "HKG", "CX",
        "Cathay Pacific", 1, "ECONOMY", "2027-01-13", "2027-01-25",
        12, 0, 120, "Nonstop", 350, 0, 1, None, "mock")])
    conn.close()
    body = summary_client.get("/api/summary").json()
    assert body["origin"] == "SIN"
    assert body["originName"] == "Singapore"
    hkg = next(e for e in body["cabins"]["ECONOMY"] if e["route"] == "HKG")
    assert hkg["city"] == "Hong Kong"
    assert hkg["photo"] == "photos/hkg.jpg"
    assert hkg["thumb"] == "photos/hkg-s.jpg"
    assert hkg["photoAlt"] == "Victoria Harbour, Hong Kong, at night"
    assert hkg["photoCredit"] == "Tester, CC BY-SA 4.0"


def test_summary_photoless_destination_null_fields(summary_client):
    conn = db.get_connection(app.state.test_db_path)
    run = db.insert_poll_run(conn, started_at="2026-12-01T00:00:00Z")
    db.finish_poll_run(conn, run, "SUCCESS")
    conn.execute("UPDATE poll_runs SET completed_at='2026-12-01T00:05:00Z'"
                 " WHERE id=?", (run,))
    db.insert_snapshots(conn, [(  # one row so the DB counts as "has data"
        run, "2026-12-01T00:05:00Z", "HKG", "SIN", "HKG", "CX",
        "Cathay Pacific", 1, "ECONOMY", "2027-01-13", "2027-01-25",
        12, 0, 120, "Nonstop", 350, 0, 1, None, "mock")])
    conn.close()
    body = summary_client.get("/api/summary").json()
    bkk = next(e for e in body["cabins"]["ECONOMY"] if e["route"] == "BKK")
    assert bkk["city"] == "Bangkok"
    assert bkk["photo"] is None and bkk["thumb"] is None
    assert bkk["photoAlt"] is None and bkk["photoCredit"] is None
    kul = next(e for e in body["cabins"]["ECONOMY"] if e["route"] == "KUL")
    assert kul["city"] == "KUL"  # old form: name falls back to the code
    assert kul["photo"] is None


# ---- {{SITE_URL}} page rendering ----

def test_site_url_set_is_substituted(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://example.test/")
    app.state.settings = Settings()
    client = TestClient(app)
    index = client.get("/").text
    assert "{{SITE_URL}}" not in index
    assert 'content="https://example.test/"' in index  # og:url, slash stripped
    assert 'href="https://example.test/"' in index     # canonical
    assert "https://example.test/brand/og.jpg" in index
    details = client.get("/details.html").text
    assert "{{SITE_URL}}" not in details
    assert 'content="https://example.test/details.html"' in details
    assert "https://example.test/brand/og.jpg" in details


def test_site_url_unset_strips_placeholder_lines(monkeypatch):
    monkeypatch.delenv("SITE_URL", raising=False)
    prev = getattr(app.state, "settings", None)
    app.state.settings = Settings()
    try:
        for path in ("/", "/index.html", "/details.html"):
            r = TestClient(app).get(path)
            body = r.text
            assert r.headers["cache-control"] == "no-cache"
            assert "{{SITE_URL}}" not in body
            assert "og:url" not in body          # the line was removed
            assert "<title>" in body             # the page still renders
    finally:
        if prev is None:
            del app.state.settings
        else:
            app.state.settings = prev
