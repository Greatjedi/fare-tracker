"""Web push alerts (FT-J7 Run B): endpoints, validation, rate limit, sender.

All offline: webpush is mocked, the DB is a temp file, and the VAPID key
lands next to it — never in data/.
"""
import asyncio
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pywebpush import WebPushException

from app import db
from app.api import deps, push as push_api
from app.config import Settings, load_config
from app.main import app
from app.services import push as push_svc

CONFIG = "tests/fixtures/config_3city.yaml"
EP = "https://fcm.googleapis.com/wp/token-abc123"
KEYS = {"p256dh": "BFm-SomeValidP256dhKeyAaaaaaaaaaaaaaaaaaaaaaaa",
        "auth": "server-auth-secret"}


@pytest.fixture(autouse=True)
def _fresh_rate_limit():
    push_api._reset_rate_limit()
    yield
    push_api._reset_rate_limit()


@pytest.fixture()
def client(tmp_path):
    db_path = tmp_path / "fares.db"
    settings = Settings(database_path=db_path)
    config = load_config(CONFIG)
    conn = db.get_connection(db_path)
    db.init_db(conn)
    conn.close()
    app.state.config = config
    app.state.test_db_path = db_path
    app.dependency_overrides[deps.get_settings] = lambda: settings
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture()
def settings_for(tmp_path):
    def _make(**kw):
        return Settings(database_path=tmp_path / "fares.db", **kw)
    return _make


def _conn():
    return db.get_connection(app.state.test_db_path)


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _subscribe(client, endpoint=EP, alerts=None, keys=None):
    return client.post("/api/push/subscribe", json={
        "subscription": {"endpoint": endpoint,
                         "keys": keys or dict(KEYS)},
        "alerts": alerts if alerts is not None
        else [{"route": "HKG", "cabin": "ECONOMY", "target": 400}],
    })


# ------------------------------------------------------------- VAPID key --

def test_push_key_created_0600_and_reused(client, tmp_path):
    r1 = client.get("/api/push/key")
    assert r1.status_code == 200
    key1 = r1.json()["publicKey"]
    assert isinstance(key1, str) and len(key1) == 87  # P-256 uncompressed
    pem = tmp_path / "vapid_private.pem"
    assert pem.is_file()
    assert stat.S_IMODE(os.stat(pem).st_mode) == 0o600
    r2 = client.get("/api/push/key")
    assert r2.json()["publicKey"] == key1  # reused, not rotated
    assert client.get("/api/push/key", headers={}).status_code == 200


def test_push_key_503_when_disabled(tmp_path):
    db_path = tmp_path / "fares.db"
    settings = Settings(database_path=db_path, push_enabled=False)
    app.dependency_overrides[deps.get_settings] = lambda: settings
    app.state.config = load_config(CONFIG)
    try:
        c = TestClient(app)
        assert c.get("/api/push/key").status_code == 503
        assert c.post("/api/push/subscribe", json={}).status_code == 503
        assert not (tmp_path / "vapid_private.pem").exists()
    finally:
        app.dependency_overrides.clear()


# ------------------------------------------------------------- subscribe --

def test_subscribe_creates_and_upserts(client):
    r = _subscribe(client)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "alerts": 1}
    conn = _conn()
    sub = db.push_subscription_by_endpoint(conn, EP)
    assert sub is not None and sub["p256dh"] == KEYS["p256dh"]
    alerts = db.push_alerts_for_sub(conn, sub["id"])
    assert [(a["route"], a["cabin"], a["target_sgd"]) for a in alerts] == \
        [("HKG", "ECONOMY", 400)]
    # upsert by endpoint: new keys, same sub id
    r2 = _subscribe(client, keys={"p256dh": "newkeys-p256dh",
                                  "auth": "newauth"})
    assert r2.json() == {"ok": True, "alerts": 1}
    sub2 = db.push_subscription_by_endpoint(conn, EP)
    assert sub2["id"] == sub["id"] and sub2["auth"] == "newauth"
    conn.close()


def test_subscribe_replace_keeps_state_when_target_unchanged(client):
    _subscribe(client)
    conn = _conn()
    sub = db.push_subscription_by_endpoint(conn, EP)
    conn.execute("UPDATE push_alerts SET last_sent_price=350,"
                 " last_sent_provider='fli', last_sent_departure='2027-01-03'"
                 " WHERE sub_id=?", (sub["id"],))
    conn.commit()
    # same target -> last_sent kept; different target -> cleared
    _subscribe(client, alerts=[{"route": "HKG", "cabin": "ECONOMY",
                                "target": 400}])
    a = db.push_alerts_for_sub(conn, sub["id"])[0]
    assert a["last_sent_price"] == 350
    _subscribe(client, alerts=[{"route": "HKG", "cabin": "ECONOMY",
                                "target": 450}])
    a = db.push_alerts_for_sub(conn, sub["id"])[0]
    assert a["target_sgd"] == 450 and a["last_sent_price"] is None
    assert a["last_sent_provider"] is None and a["last_sent_departure"] is None
    conn.close()


def test_subscribe_empty_alerts_deletes(client):
    _subscribe(client)
    r = _subscribe(client, alerts=[])
    assert r.status_code == 200 and r.json() == {"ok": True, "alerts": 0}
    conn = _conn()
    assert db.push_subscription_by_endpoint(conn, EP) is None
    conn.close()


# ------------------------------------------------------------ validation --

def _bad(client, body, content=None):
    r = client.post("/api/push/subscribe", content=content or json.dumps(body),
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    return r


def test_validation_bad_host_http_oversize(client):
    # http endpoint
    _bad(client, {"subscription": {"endpoint":
                   "http://fcm.googleapis.com/wp/x", "keys": dict(KEYS)},
                  "alerts": []})
    # host not on the allowlist
    _bad(client, {"subscription": {"endpoint":
                   "https://evil.example.com/x", "keys": dict(KEYS)},
                  "alerts": []})
    # subdomain-suffix trick: must END in the allowed host, not start with it
    _bad(client, {"subscription": {"endpoint":
                   "https://fcm.googleapis.com.evil.com/x", "keys": dict(KEYS)},
                  "alerts": []})
    # oversize body (> 8 KB) is rejected before parsing
    big = json.dumps({"subscription": {"endpoint": EP, "keys": dict(KEYS)},
                      "alerts": [], "pad": "x" * 9000})
    assert len(big) > 8192
    assert _bad(client, None, content=big).status_code == 422


def test_oversize_chunked_body_rejected(client):
    # No Content-Length (chunked): the streaming cap must still reject it.
    def gen():
        for _ in range(20):
            yield b"x" * 1024
    r = client.post("/api/push/subscribe", content=gen(),
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 422


def test_validation_bad_keys_routes_targets_duplicates(client):
    base = {"subscription": {"endpoint": EP, "keys": dict(KEYS)}}
    # non-urlsafe-base64 key
    _bad(client, {**base, "subscription": {"endpoint": EP,
          "keys": {"p256dh": "not base64!!", "auth": "ok-auth"}},
          "alerts": []})
    # p256dh over 128 chars
    _bad(client, {**base, "subscription": {"endpoint": EP,
          "keys": {"p256dh": "A" * 129, "auth": "ok-auth"}}, "alerts": []})
    # unknown route
    _bad(client, {**base, "alerts": [
        {"route": "LAX", "cabin": "ECONOMY", "target": 400}]})
    # bad cabin
    _bad(client, {**base, "alerts": [
        {"route": "HKG", "cabin": "FIRST", "target": 400}]})
    # target out of range (both ends) and non-integer
    for t in (49, 50001, "400", True):
        _bad(client, {**base, "alerts": [
            {"route": "HKG", "cabin": "ECONOMY", "target": t}]})
    # duplicate route+cabin pair
    _bad(client, {**base, "alerts": [
        {"route": "HKG", "cabin": "ECONOMY", "target": 400},
        {"route": "HKG", "cabin": "ECONOMY", "target": 500}]})
    # more alerts than 2 x destinations (3 routes -> max 6)
    _bad(client, {**base, "alerts": [
        {"route": r, "cabin": c, "target": 400}
        for r, c in [("HKG", "ECONOMY"), ("HKG", "BUSINESS"),
                     ("PVG", "ECONOMY"), ("PVG", "BUSINESS"),
                     ("TYO", "ECONOMY"), ("TYO", "BUSINESS"),
                     ("HKG", "ECONOMY")]]})


def test_subscription_cap_429(client, tmp_path):
    settings = Settings(database_path=tmp_path / "fares.db",
                        push_max_subscriptions=1)
    app.dependency_overrides[deps.get_settings] = lambda: settings
    r = _subscribe(client)
    assert r.status_code == 200
    r2 = _subscribe(client, endpoint="https://fcm.googleapis.com/wp/token-2")
    assert r2.status_code == 429
    assert r2.json() == {"detail": "This tracker has reached its alert limit."}
    # an upsert of the EXISTING endpoint still works at the cap
    assert _subscribe(client).status_code == 200


# ------------------------------------------------------------ rate limit --

def test_rate_limit_429_with_retry_after(client):
    for i in range(20):
        r = client.post("/api/push/unsubscribe", json={"endpoint": EP})
        assert r.status_code == 200, i
    r = client.post("/api/push/unsubscribe", json={"endpoint": EP})
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
    assert int(r.headers["Retry-After"]) <= 600


def test_rate_limit_uses_socket_peer_by_default(client, tmp_path):
    settings = Settings(database_path=tmp_path / "fares.db",
                        trust_proxy_headers=False)
    app.dependency_overrides[deps.get_settings] = lambda: settings
    # CF-Connecting-IP must be ignored: the peer counts for all 21
    for i in range(20):
        assert client.post("/api/push/unsubscribe", json={"endpoint": EP},
                           headers={"CF-Connecting-IP": f"1.2.3.{i}"}
                           ).status_code == 200
    assert client.post("/api/push/unsubscribe", json={"endpoint": EP},
                       headers={"CF-Connecting-IP": "9.9.9.9"}
                       ).status_code == 429


def test_rate_limit_trust_proxy_uses_cf_connecting_ip(client, tmp_path):
    settings = Settings(database_path=tmp_path / "fares.db",
                        trust_proxy_headers=True)
    app.dependency_overrides[deps.get_settings] = lambda: settings
    # exhaust one IP ...
    for _ in range(20):
        assert client.post("/api/push/unsubscribe", json={"endpoint": EP},
                           headers={"CF-Connecting-IP": "1.1.1.1"}
                           ).status_code == 200
    assert client.post("/api/push/unsubscribe", json={"endpoint": EP},
                       headers={"CF-Connecting-IP": "1.1.1.1"}
                       ).status_code == 429
    # ... a different CF IP is unaffected
    assert client.post("/api/push/unsubscribe", json={"endpoint": EP},
                       headers={"CF-Connecting-IP": "2.2.2.2"}
                       ).status_code == 200


# --------------------------------------------------------------- test send

def test_push_test_endpoint_3_per_day(client, monkeypatch):
    sent = []
    monkeypatch.setattr(push_svc, "webpush",
                        lambda **kw: sent.append(kw) or "resp")
    _subscribe(client)
    r = client.post("/api/push/test", json={"endpoint": EP})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert len(sent) == 1
    for _ in range(2):
        assert client.post("/api/push/test", json={"endpoint": EP}
                           ).status_code == 200
    r4 = client.post("/api/push/test", json={"endpoint": EP})
    assert r4.status_code == 429
    # unknown subscription -> 404
    r404 = client.post("/api/push/test",
                       json={"endpoint": "https://fcm.googleapis.com/nope"})
    assert r404.status_code == 404


def test_unsubscribe_unknown_is_200(client):
    r = client.post("/api/push/unsubscribe", json={"endpoint": EP})
    assert r.status_code == 200


# ------------------------------------------------------------- the sender --

def _scan(conn, started: datetime, status: str = "SUCCESS",
          provider: str = "fli") -> int:
    scan = db.insert_range_scan(conn, started_at=_ts(started))
    db.finish_range_scan(conn, scan, status)
    conn.execute("UPDATE range_scans SET completed_at=? WHERE id=?",
                 (_ts(started), scan))
    conn.commit()
    return scan


def _quote(conn, scan, price, dep, ret="2027-01-15", provider="fli",
           captured=None, route="HKG", cabin="ECONOMY"):
    db.insert_range_quotes(conn, [(
        scan, _ts(captured or datetime.now(timezone.utc)), route, cabin,
        "SQ", "Singapore Airlines", dep, ret, price, provider)])


def _alert_row(conn, sub_id, route="HKG", cabin="ECONOMY", target=400,
               **sent):
    conn.execute(
        "INSERT INTO push_alerts (sub_id, route, cabin, target_sgd,"
        " last_sent_price, last_sent_provider, last_sent_departure,"
        " last_sent_at) VALUES (?,?,?,?,?,?,?,?)",
        (sub_id, route, cabin, target, sent.get("price"),
         sent.get("provider"), sent.get("departure"), sent.get("at")))
    conn.commit()


def _sub(conn, endpoint=EP) -> int:
    now = _ts(datetime.now(timezone.utc))
    cur = conn.execute(
        "INSERT INTO push_subscriptions (endpoint, p256dh, auth,"
        " created_at, updated_at) VALUES (?,?,?,?,?)",
        (endpoint, KEYS["p256dh"], KEYS["auth"], now, now))
    conn.commit()
    return int(cur.lastrowid)


def _run_sender(conn, settings, monkeypatch=None):
    calls = []
    if monkeypatch is not None:
        monkeypatch.setattr(push_svc, "webpush",
                            lambda **kw: calls.append(kw))
    config = load_config(CONFIG)
    counts = asyncio.run(push_svc.send_push_alerts(conn, config, settings))
    return counts, calls


def _sender_setup(tmp_path, monkeypatch, dep=None):
    db_path = tmp_path / "sender.db"
    settings = Settings(database_path=db_path)
    conn = db.get_connection(db_path)
    db.init_db(conn)
    now = datetime.now(timezone.utc)
    dep = dep or (now.astimezone(ZoneInfo("Asia/Singapore")).date()
                  + timedelta(days=30)).isoformat()
    return conn, settings, now, dep


def test_sender_under_target_sends_once(monkeypatch, tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    scan = _scan(conn, now)
    _quote(conn, scan, 342, dep)
    sub_id = _sub(conn)
    _alert_row(conn, sub_id)
    counts, calls = _run_sender(conn, settings, monkeypatch)
    assert counts == {"sent": 1, "failed": 0, "removed": 0, "skipped": 0}
    assert len(calls) == 1
    payload = json.loads(calls[0]["data"])
    assert payload["title"] == "Hong Kong economy under S$400"
    assert payload["url"] == "/#HKG" and payload["tag"] == "HKG-ECONOMY"
    assert payload["body"].startswith("Singapore Airlines S$342 \u00b7 ")
    assert " \u2013 " in payload["body"]  # "3 Jan \u2013 15 Jan" shape
    assert calls[0]["ttl"] == 86400 and calls[0]["timeout"] == 10
    assert calls[0]["vapid_claims"]["sub"] == settings.vapid_subject_value
    row = db.push_alerts_for_sub(conn, sub_id)[0]
    assert (row["last_sent_price"], row["last_sent_provider"],
            row["last_sent_departure"]) == (342, "fli", dep)
    # same price next day: no resend
    counts2, calls2 = _run_sender(conn, settings, monkeypatch)
    assert counts2["sent"] == 0 and counts2["skipped"] == 1
    assert not calls2
    conn.close()


def test_alert_payload_body_with_and_without_via():
    """FT-J8: the body names the connection when via is set, else unchanged."""
    config = load_config(CONFIG)
    base = {"name": "Singapore Airlines", "price": 342,
            "departure": "2027-01-03", "return": "2027-01-15",
            "stops": None, "via": None}
    no_via = push_svc.alert_payload(config, "HKG", "ECONOMY", 400,
                                    dict(base))
    assert no_via["body"] == "Singapore Airlines S$342 \u00b7 " \
        "3 Jan \u2013 15 Jan"
    with_via = push_svc.alert_payload(config, "HKG", "ECONOMY", 400,
                                      {**base, "via": "CAN"})
    assert with_via["body"] == "Singapore Airlines S$342 via CAN \u00b7 " \
        "3 Jan \u2013 15 Jan"
    # a legacy price dict without the via key at all must not crash
    legacy = push_svc.alert_payload(config, "HKG", "ECONOMY", 400,
                                    {k: v for k, v in base.items()
                                     if k != "via"})
    assert legacy["body"] == no_via["body"]


def test_sender_body_includes_via_from_labelled_row(monkeypatch, tmp_path):
    """The sender's shared _alert_price feeds alert_payload: a labelled
    range row reaches the push body as 'via CAN'."""
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    scan = _scan(conn, now)
    db.insert_range_quotes_any(conn, [(
        scan, _ts(now), "HKG", "ECONOMY", "SQ", "Singapore Airlines",
        dep, "2027-01-15", 342, "fli", 1, "CAN")])
    sub_id = _sub(conn)
    _alert_row(conn, sub_id)
    counts, calls = _run_sender(conn, settings, monkeypatch)
    assert counts["sent"] == 1
    payload = json.loads(calls[0]["data"])
    assert payload["body"].startswith(
        "Singapore Airlines S$342 via CAN \u00b7 ")
    conn.close()


def test_sender_drop_of_10_resends(monkeypatch, tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    _quote(conn, _scan(conn, now), 342, dep)
    sub_id = _sub(conn)
    _alert_row(conn, sub_id, price=350, provider="fli", departure=dep)
    # 350 - 342 = 8 < 10: no resend
    counts, calls = _run_sender(conn, settings, monkeypatch)
    assert counts["sent"] == 0 and counts["skipped"] == 1
    # 352 - 342 = 10: resend
    conn.execute("UPDATE push_alerts SET last_sent_price=352")
    conn.commit()
    counts, calls = _run_sender(conn, settings, monkeypatch)
    assert counts["sent"] == 1 and len(calls) == 1
    conn.close()


def test_sender_rearm_only_after_success_scan(monkeypatch, tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    sub_id = _sub(conn)
    _alert_row(conn, sub_id, price=300, provider="fli", departure=dep)
    # above target on a PARTIAL scan of the day: no re-arm
    _quote(conn, _scan(conn, now, status="PARTIAL"), 500, dep)
    counts, _ = _run_sender(conn, settings, monkeypatch)
    assert counts == {"sent": 0, "failed": 0, "removed": 0, "skipped": 0}
    row = db.push_alerts_for_sub(conn, sub_id)[0]
    assert row["last_sent_price"] == 300  # untouched
    # above target on a SUCCESS scan of the day: re-arm
    _quote(conn, _scan(conn, now), 500, dep)
    _run_sender(conn, settings, monkeypatch)
    row = db.push_alerts_for_sub(conn, sub_id)[0]
    assert row["last_sent_price"] is None
    assert row["last_sent_provider"] is None
    # a fresh cheap scan fires again
    _quote(conn, _scan(conn, now), 340, dep)
    counts, calls = _run_sender(conn, settings, monkeypatch)
    assert counts["sent"] == 1 and len(calls) == 1
    conn.close()


def test_sender_stale_and_past_departure_skipped(monkeypatch, tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    # stale: PVG ECONOMY, captured 40 h ago
    stale_scan = _scan(conn, now - timedelta(hours=40))
    _quote(conn, stale_scan, 300, dep, captured=now - timedelta(hours=40),
           route="PVG")
    sub1 = _sub(conn, endpoint="https://fcm.googleapis.com/stale")
    _alert_row(conn, sub1, route="PVG")
    # past departure (yesterday in SGT): fresh HKG ECONOMY scan
    yday = (datetime.now(ZoneInfo("Asia/Singapore")).date()
            - timedelta(days=1)).isoformat()
    _quote(conn, _scan(conn, now), 300, yday)
    sub2 = _sub(conn, endpoint="https://fcm.googleapis.com/past")
    _alert_row(conn, sub2)
    counts, calls = _run_sender(conn, settings, monkeypatch)
    assert counts == {"sent": 0, "failed": 0, "removed": 0, "skipped": 2}
    assert not calls
    # state untouched
    for s in (sub1, sub2):
        row = db.push_alerts_for_sub(conn, s)[0]
        assert row["last_sent_price"] is None
    conn.close()


def test_sender_provider_switch_same_departure_no_resend(monkeypatch,
                                                         tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    _quote(conn, _scan(conn, now), 342, dep, provider="mock")
    sub_id = _sub(conn)
    _alert_row(conn, sub_id, price=342, provider="fli", departure=dep)
    counts, calls = _run_sender(conn, settings, monkeypatch)
    assert counts["sent"] == 0 and counts["skipped"] == 1
    assert not calls
    conn.close()


def test_sender_410_deletes_others_continue(monkeypatch, tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    _quote(conn, _scan(conn, now), 342, dep)
    sub_dead = _sub(conn, endpoint="https://fcm.googleapis.com/dead")
    _alert_row(conn, sub_dead)
    sub_ok = _sub(conn, endpoint="https://fcm.googleapis.com/ok")
    _alert_row(conn, sub_ok)
    gone = SimpleNamespace(status_code=410, headers={}, reason="", text="")

    def fake_webpush(**kw):
        if "dead" in kw["subscription_info"]["endpoint"]:
            raise WebPushException("gone", response=gone)
        return "resp"

    monkeypatch.setattr(push_svc, "webpush", fake_webpush)
    counts = asyncio.run(push_svc.send_push_alerts(
        conn, load_config(CONFIG), settings))
    assert counts["sent"] == 1 and counts["removed"] == 1
    assert db.push_subscription_by_endpoint(conn,
        "https://fcm.googleapis.com/dead") is None
    # alerts cascaded with the subscription
    assert conn.execute("SELECT COUNT(*) FROM push_alerts"
                        " WHERE sub_id=?", (sub_dead,)).fetchone()[0] == 0
    conn.close()


def test_sender_other_error_continues(monkeypatch, tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    _quote(conn, _scan(conn, now), 342, dep)
    sub_bad = _sub(conn, endpoint="https://fcm.googleapis.com/bad")
    _alert_row(conn, sub_bad)
    sub_ok = _sub(conn, endpoint="https://fcm.googleapis.com/ok2")
    _alert_row(conn, sub_ok)

    def fake_webpush(**kw):
        if "bad" in kw["subscription_info"]["endpoint"]:
            boom = SimpleNamespace(status_code=500, headers={},
                                   reason="", text="")
            raise WebPushException("boom", response=boom)
        raise RuntimeError("network down")

    monkeypatch.setattr(push_svc, "webpush", fake_webpush)
    counts = asyncio.run(push_svc.send_push_alerts(
        conn, load_config(CONFIG), settings))
    assert counts == {"sent": 0, "failed": 2, "removed": 0, "skipped": 0}
    # nothing sent -> state untouched, subscriptions kept
    row = db.push_alerts_for_sub(conn, sub_bad)[0]
    assert row["last_sent_price"] is None
    assert db.push_subscription_by_endpoint(
        conn, "https://fcm.googleapis.com/bad") is not None
    conn.close()


def test_sender_disabled_does_nothing(monkeypatch, tmp_path):
    db_path = tmp_path / "off.db"
    settings = Settings(database_path=db_path, push_enabled=False)
    conn = db.get_connection(db_path)
    db.init_db(conn)
    now = datetime.now(timezone.utc)
    dep = "2027-02-01"
    _quote(conn, _scan(conn, now), 342, dep)
    sub_id = _sub(conn)
    _alert_row(conn, sub_id)
    calls = []
    monkeypatch.setattr(push_svc, "webpush", lambda **kw: calls.append(kw))
    counts = asyncio.run(push_svc.send_push_alerts(
        conn, load_config(CONFIG), settings))
    assert counts == {"sent": 0, "failed": 0, "removed": 0, "skipped": 0}
    assert not calls
    assert not (tmp_path / "vapid_private.pem").exists()
    conn.close()


def test_sender_dry_run_no_network_no_state(monkeypatch, tmp_path):
    conn, settings, now, dep = _sender_setup(tmp_path, monkeypatch)
    _quote(conn, _scan(conn, now), 342, dep)
    sub_id = _sub(conn)
    _alert_row(conn, sub_id)
    boom = []
    monkeypatch.setattr(push_svc, "webpush", lambda **kw: boom.append(kw))
    counts = asyncio.run(push_svc.send_push_alerts(
        conn, load_config(CONFIG), settings, dry_run=True))
    assert counts["sent"] == 1 and counts["titles"] == \
        ["Hong Kong economy under S$400"]
    assert not boom
    row = db.push_alerts_for_sub(conn, sub_id)[0]
    assert row["last_sent_price"] is None  # state untouched
    assert not (tmp_path / "vapid_private.pem").exists()
    conn.close()

# --- real py_vapid signing (offline): the subject must pass its strict check

import pytest as _pytest
from py_vapid import Vapid as _Vapid

from app.config import Settings as _Settings


@_pytest.mark.parametrize("env,expected", [
    ({}, "https://github.com"),
    ({"site_url": "https://fares.example.com/"}, "https://fares.example.com"),
    ({"vapid_subject": "https://ops.example.com/contact"},
     "https://ops.example.com"),
    ({"vapid_subject": "mailto:ops@example.com"}, "mailto:ops@example.com"),
])
def test_vapid_subject_signs_with_real_library(env, expected):
    s = _Settings(**env)
    assert s.vapid_subject_value == expected
    v = _Vapid()
    v.generate_keys()
    headers = v.sign({"sub": s.vapid_subject_value,
                      "aud": "https://fcm.googleapis.com"})
    assert "Authorization" in headers or "authorization" in headers
