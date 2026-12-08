"""A2: effective-price maths — pure functions."""
from datetime import date

from app.models import (BaggageBlock, BaggageProfile, CarrierConfig, FareQuote)
from app.services.baggage import bag_addon_sgd, effective_price

PROFILE = BaggageProfile(checked_bags=1, checked_bag_kg=20, legs=2)


def _carrier(code: str, included: int, fee: int) -> CarrierConfig:
    return CarrierConfig(
        code=code, name=code, is_full_service=included > 0,
        baggage=BaggageBlock(checked_included=included,
                             extra_bag_fee_sgd_per_leg=fee,
                             verified=fee == 0))


def _quote(price: int, addon: int = 0) -> FareQuote:
    return FareQuote(
        route="HKG", origin="SIN", destination="HKG", carrier_code="TR",
        carrier_name="Scoot", is_full_service=False, cabin="ECONOMY",
        departure_date=date(2027, 1, 13), return_date=date(2027, 1, 25),
        stops=0, duration_minutes=138, layover_summary="Nonstop",
        price_sgd=price, bag_addon_sgd=addon, provider="mock")


def test_fsc_no_addon():
    cx = _carrier("CX", included=1, fee=0)
    assert bag_addon_sgd(cx, PROFILE) == 0
    assert effective_price(_quote(477), cx, PROFILE) == 477


def test_lcc_two_legs():
    tr = _carrier("TR", included=0, fee=40)
    assert bag_addon_sgd(tr, PROFILE) == 80  # 1 bag * 40 * 2 legs
    assert effective_price(_quote(362), tr, PROFILE) == 442


def test_quote_addon_wins():
    tr = _carrier("TR", included=0, fee=40)
    assert effective_price(_quote(362, addon=60), tr, PROFILE) == 422


def test_no_bags_needed():
    tr = _carrier("TR", included=1, fee=40)
    assert bag_addon_sgd(tr, PROFILE) == 0


def test_zero_bags_profile():
    tr = _carrier("TR", included=0, fee=40)
    assert bag_addon_sgd(tr, BaggageProfile(checked_bags=0, legs=2)) == 0
