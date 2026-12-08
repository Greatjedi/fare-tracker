"""Effective-price maths (amendments A2). Pure functions, no I/O.

effective_price = price_sgd + bag_addon_sgd
bag_addon_sgd   = max(0, checked_bags - checked_included)
                  * extra_bag_fee_sgd_per_leg * legs
"""
from __future__ import annotations

from ..models import BaggageProfile, CarrierConfig, FareQuote


def bag_addon_sgd(carrier: CarrierConfig, profile: BaggageProfile) -> int:
    bag = carrier.baggage
    extra = max(0, profile.checked_bags - bag.checked_included)
    return extra * bag.extra_bag_fee_sgd_per_leg * profile.legs


def effective_price(
    quote: FareQuote, carrier: CarrierConfig, profile: BaggageProfile,
) -> int:
    if quote.bag_addon_sgd:
        return quote.price_sgd + quote.bag_addon_sgd
    return quote.price_sgd + bag_addon_sgd(carrier, profile)
