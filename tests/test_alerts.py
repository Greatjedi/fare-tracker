"""M3 acceptance: (a) breach, (b) dedupe, (c) deeper drop, (d) FX jitter,
(e) no prior run, (f) LCC bag addon, (g) notifier failure still records."""
from datetime import date, datetime, timezone

from app import db
from app.config import load_config, seed_rows
from app.models import FareQuote
from app.services.alerts import evaluate_alerts

NOW = datetime(2027, 1, 10, 12, 0, 0, tzinfo=timezone.utc)
D0, D1 = date(2027, 1, 13), date(2027, 1, 25)
PRIMARY = "CX"


def _quote(carrier="CX", price=380, addon=0, route="HKG", cabin="ECONOMY",
           full=True, name=None):
    return FareQuote(
        route=route, origin="SIN", destination=route, carrier_code=carrier,
        carrier_name=name or f"Air {carrier}", is_full_service=full,
        cabin=cabin, departure_date=D0, return_date=D1, stops=0,
        duration_minutes=108, layover_summary="Nonstop", price_sgd=price,
        bag_addon_sgd=addon, provider="mock")


def _setup(tmp_path):
    conn = db.get_connection(tmp_path / "t.db")
    db.init_db(conn, seed_rows(load_config("tests/fixtures/config_3city.yaml")))
    th = db.get_thresholds(conn)
    return conn, th


def _alert_dict(key_price_pair, reason="THRESHOLD_BREACH"):
    route, cabin, carrier, price = key_price_pair
    return dict(
        triggered_at="2027-01-10T08:00:00Z", route=route, cabin=cabin,
        carrier_code=carrier, departure_date=D0.isoformat(),
        return_date=D1.isoformat(), prev_price_sgd=None, new_price_sgd=price,
        delta_sgd=None, reason=reason, basis="BARE", competitor_summary=None,
        dedupe_key=f"{route}:{cabin}:{carrier}:{D0}:{D1}",
        delivered_channels=[])


def test_a_breach_fires(tmp_path):
    conn, th = _setup(tmp_path)
    fired = evaluate_alerts(conn, [_quote(price=380)], PRIMARY, th,
                            prior_run_id=None, now=NOW)
    assert len(fired) == 1
    a = fired[0]
    assert a.reason == "THRESHOLD_BREACH" and a.basis == "BARE"
    assert a.new_price_sgd == 380 and a.carrier_code == "CX"


def test_b_repeat_run_suppressed(tmp_path):
    conn, th = _setup(tmp_path)
    db.insert_alert(conn, _alert_dict(("HKG", "ECONOMY", "CX", 398)))
    fired = evaluate_alerts(conn, [_quote(price=398)], PRIMARY, th,
                            prior_run_id=None, now=NOW)
    assert fired == []


def test_c_deeper_drop_bypasses_cooldown(tmp_path):
    conn, th = _setup(tmp_path)
    db.insert_alert(conn, _alert_dict(("HKG", "ECONOMY", "CX", 398)))
    fired = evaluate_alerts(conn, [_quote(price=380)], PRIMARY, th,
                            prior_run_id=None, now=NOW)
    assert len(fired) == 1 and fired[0].reason == "THRESHOLD_BREACH"
    assert fired[0].new_price_sgd == 380  # 398 -> 380 = S$18 >= S$15


def test_d_fx_jitter_never_fires(tmp_path):
    conn, th = _setup(tmp_path)
    db.insert_alert(conn, _alert_dict(("HKG", "ECONOMY", "CX", 398)))
    for jitter in (397, 396):  # S$1-2 below the last alert
        assert evaluate_alerts(conn, [_quote(price=jitter)], PRIMARY, th,
                               prior_run_id=None, now=NOW) == []


def test_e_no_prior_run_no_promo_drop(tmp_path):
    conn, th = _setup(tmp_path)
    quotes = [_quote(price=380), _quote(carrier="TR", price=300, addon=80,
                                        full=False)]
    fired = evaluate_alerts(conn, quotes, PRIMARY, th,
                            prior_run_id=None, now=NOW)
    assert all(a.reason == "THRESHOLD_BREACH" for a in fired)
    assert all(a.reason != "PROMO_DROP" for a in fired)


def test_f_lcc_promo_drop_effective(tmp_path):
    conn, th = _setup(tmp_path)
    prior_run = db.insert_poll_run(conn)
    # prior run floor (effective): HKG ECONOMY 462
    db.insert_snapshots(conn, [(prior_run, "2027-01-10T04:00:00Z", "HKG",
                                "SIN", "HKG", "TR", "Scoot", 0, "ECONOMY",
                                D0.isoformat(), D1.isoformat(), 12, 0, 138,
                                "Nonstop", 382, 80, 0, None, "mock")])
    db.finish_poll_run(conn, prior_run, "SUCCESS")
    # this run: TR 362 + 80 addon = 442 effective; 462 - 442 = 20 >= 15
    quotes = [_quote(price=477), _quote(carrier="TR", price=362, addon=80,
                                        full=False)]
    fired = evaluate_alerts(conn, quotes, PRIMARY, th,
                            prior_run_id=prior_run, now=NOW)
    drop = [a for a in fired if a.reason == "PROMO_DROP"]
    assert len(drop) == 1
    a = drop[0]
    assert a.basis == "EFFECTIVE" and a.new_price_sgd == 442
    assert a.bag_addon_sgd == 80  # 40/leg * 2 legs
    assert a.carrier_code == "TR"


def test_g_notifier_failure_still_records(tmp_path):
    import asyncio

    from app.config import Settings
    from app.providers.mock import MockProvider
    from app.services.poller import run_poll

    class FailNotifier:
        name = "failing"

        async def send(self, alert):
            return False

    conn, _ = _setup(tmp_path)
    # prior completed run with a higher LCC floor so a PROMO_DROP fires
    # (prior effective 520 vs this run's LCC floor ~413-456: drop >= 15)
    prior_run = db.insert_poll_run(conn)
    db.insert_snapshots(conn, [(prior_run, "2027-01-10T04:00:00Z", "HKG",
                                "SIN", "HKG", "TR", "Scoot", 0, "ECONOMY",
                                D0.isoformat(), D1.isoformat(), 12, 0, 138,
                                "Nonstop", 440, 80, 0, None, "mock")])
    db.finish_poll_run(conn, prior_run, "SUCCESS")
    app = load_config("tests/fixtures/config_3city.yaml")
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(run_poll(
            conn, app, MockProvider(primary_carrier=PRIMARY,
                                    carrier_names={c.code: c.name
                                                  for c in app.carriers}),
            settings=Settings(), notifiers=[FailNotifier()], now=NOW,
            departure_date=D0, routes=("HKG",), cabins=("ECONOMY",)))
    finally:
        loop.close()
    assert result["status"] == "SUCCESS"
    rows = conn.execute("SELECT * FROM alert_history").fetchall()
    assert rows, "alert must be recorded even if delivery fails"
    assert all(r["delivered_channels"] in ("[]", None) for r in rows)
    assert result["alerts"] == len(rows)


# -- regression: 2026-12-01 review findings -------------------------------

def test_promo_drop_delta_is_negative(tmp_path):
    """A drop must record a negative delta (new - prev), like a breach."""
    conn, th = _setup(tmp_path)
    rid = db.insert_poll_run(conn)
    rows = [(rid, "2027-01-10T08:00:00Z", "HKG", "SIN", "HKG", "CX",
             "Cathay", 1, "ECONOMY", D0.isoformat(), D1.isoformat(), 12, 0,
             108, "Nonstop", 520, 0, 0, None, "mock")]
    db.insert_snapshots(conn, rows)
    db.finish_poll_run(conn, rid, "SUCCESS", queries_executed=1)
    fired = evaluate_alerts(conn, [_quote(price=400)], PRIMARY, th,
                            prior_run_id=rid, now=NOW)
    promo = [a for a in fired if a.reason == "PROMO_DROP"]
    assert len(promo) == 1, fired
    assert promo[0].delta_sgd == -120
    assert promo[0].new_price_sgd - promo[0].prev_price_sgd == -120


def test_competitor_summary_states_direction(tmp_path):
    """The competitor is the cheapest NON-full-service quote, effective."""
    conn, th = _setup(tmp_path)
    fired = evaluate_alerts(
        conn,
        [_quote(carrier="CX", price=380),
         _quote(carrier="SQ", price=600, name="Singapore Airlines",
                full=False)],
        PRIMARY, th, prior_run_id=None, now=NOW)
    assert len(fired) == 1
    s = fired[0].competitor_summary
    assert s.startswith("SQ Nonstop S$600")
    assert "-S$220 saved" in s


def test_full_service_competitor_never_compared(tmp_path):
    """A second full-service carrier is not a competitor and never fires
    its own breach while a cheaper FSC quote exists for the pair."""
    conn, th = _setup(tmp_path)
    fired = evaluate_alerts(
        conn,
        [_quote(carrier="CX", price=1100),
         _quote(carrier="SQ", price=380, name="Singapore Airlines")],
        PRIMARY, th, prior_run_id=None, now=NOW)
    breaches = [a for a in fired if a.reason == "THRESHOLD_BREACH"]
    assert len(breaches) == 1
    a = breaches[0]
    assert a.carrier_code == "SQ"  # cheapest FSC, not the primary
    assert a.carrier_name == "Singapore Airlines"
    assert a.new_price_sgd == 380
    assert a.competitor_summary is None  # no non-FSC quote in the run


def test_breach_uses_the_breaching_carriers_prior_price(tmp_path):
    """prior_snapshot_price is keyed on the breaching quote's carrier."""
    conn, th = _setup(tmp_path)
    prior = db.insert_poll_run(conn)
    db.insert_snapshots(conn, [(prior, "2027-01-10T04:00:00Z", "HKG", "SIN",
                                "HKG", "SQ", "Singapore Airlines", 1,
                                "ECONOMY", D0.isoformat(), D1.isoformat(),
                                12, 0, 108, "Nonstop", 420, 0, 1, None,
                                "mock")])
    db.finish_poll_run(conn, prior, "SUCCESS")
    fired = evaluate_alerts(
        conn,
        [_quote(carrier="CX", price=1100),
         _quote(carrier="SQ", price=380, name="Singapore Airlines")],
        PRIMARY, th, prior_run_id=prior, now=NOW)
    breach = [a for a in fired if a.reason == "THRESHOLD_BREACH"]
    assert len(breach) == 1
    assert breach[0].prev_price_sgd == 420
    assert breach[0].delta_sgd == -40


def test_lcc_under_target_alone_never_breaches(tmp_path):
    """An LCC alone below the target is not a full-service breach."""
    conn, th = _setup(tmp_path)
    fired = evaluate_alerts(
        conn,
        [_quote(carrier="TR", price=300, addon=40, full=False),
         _quote(carrier="9C", price=250, addon=30, full=False)],
        PRIMARY, th, prior_run_id=None, now=NOW)
    assert fired == []


def test_competitor_summary_says_dearer_when_it_is(tmp_path):
    """TR at 200 + S$40 bag = S$240 beats CX 380, so the alert must say dearer."""
    conn, th = _setup(tmp_path)
    fired = evaluate_alerts(
        conn,
        [_quote(carrier="CX", price=380),
         _quote(carrier="TR", price=200, addon=40, full=False)],
        PRIMARY, th, prior_run_id=None, now=NOW)
    s = fired[0].competitor_summary
    assert s.startswith("TR Nonstop S$240")
    assert "+S$140 dearer" in s
