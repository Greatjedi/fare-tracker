"""The shipped config.yaml is a worked example people edit: every
destination must be complete, and every photo it names must exist."""
from pathlib import Path

from app.config import load_config

ROOT = Path(__file__).resolve().parent.parent


def test_shipped_config_destinations_complete():
    cfg = load_config(ROOT / "config.yaml")
    codes = {c.code for c in cfg.carriers}
    for route in cfg.destinations:
        assert route in cfg.thresholds.root, route
        assert set(cfg.thresholds.root[route]) == {"ECONOMY", "BUSINESS"}
        for code in cfg.full_service.get(route, [cfg.primary_carrier]):
            assert code in codes, (route, code)
        for cabin_codes in cfg.rivals.get(route, {}).values():
            for code in cabin_codes:
                assert code in codes, (route, code)
        info = cfg.destination_info[route]
        for rel in (info.photo, info.thumb):
            if rel:
                assert (ROOT / "frontend" / rel).is_file(), rel
    for key in (*cfg.thresholds.root, *cfg.rivals, *cfg.full_service):
        assert key in cfg.destinations, key


def test_shipped_config_includes_perth():
    cfg = load_config(ROOT / "config.yaml")
    assert cfg.destinations["PER"] == ["PER"]
    assert cfg.full_service["PER"] == ["SQ", "QF", "MH"]
    assert cfg.carrier("QF").is_full_service


def test_poll_defaults_to_every_configured_route(tmp_path, monkeypatch):
    """No hard-coded route list: a mock poll on the shipped config covers
    every destination, Perth included."""
    import asyncio
    from datetime import date, datetime, timezone

    from app import db
    from app.config import Settings, seed_rows
    from app.providers.mock import MockProvider
    from app.services import poller as poller_mod
    from app.services.poller import run_poll

    monkeypatch.setattr(poller_mod, "EMPTY_RETRY_PAUSE", 0.0)
    cfg = load_config(ROOT / "config.yaml")
    conn = db.get_connection(tmp_path / "t.db")
    db.init_db(conn, seed_rows(cfg))
    provider = MockProvider(primary_carrier=cfg.primary_carrier,
                            carrier_names={c.code: c.name for c in cfg.carriers})
    result = asyncio.run(run_poll(
        conn, cfg, provider, settings=Settings(),
        now=datetime(2027, 1, 10, 12, tzinfo=timezone.utc),
        departure_date=date(2027, 1, 13)))
    routes = {r["route"] for r in conn.execute(
        "SELECT DISTINCT route FROM fare_snapshots")}
    assert routes == set(cfg.destinations)
    assert result["queries"] == 4 * len(cfg.destinations)
    seeded = {r["route"] for r in conn.execute(
        "SELECT DISTINCT route FROM threshold_config")}
    assert "PER" in seeded
    conn.close()
