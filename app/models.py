"""Pydantic schemas shared across providers, services and the API."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

Cabin = Literal["ECONOMY", "BUSINESS"]
Route = str  # any destination code from config.yaml


class FareQuote(BaseModel):
    """One normalized fare quote from any provider (spec §3 + amendments)."""

    route: str
    origin: str
    destination: str
    carrier_code: str
    carrier_name: str
    is_full_service: bool
    cabin: Cabin
    departure_date: date
    return_date: date
    stops: int
    duration_minutes: int
    layover_summary: str
    price_sgd: int
    booking_url: str | None = None
    # Amendments A1/A2 additions:
    bag_addon_sgd: int = 0
    bag_fee_verified: bool = False
    provider: str


class CalendarPoint(BaseModel):
    """One point on a fixed-stay-length price curve (market-lowest series)."""

    departure_date: date
    return_date: date
    price_sgd: int
    carrier_code: str | None = None
    is_market_low: bool = False
    # Which provider answered the calendar; None means "unknown" and the
    # caller falls back to the provider it asked (fli does not set this).
    provider: str | None = None


class BaggageBlock(BaseModel):
    cabin_kg: int = 0
    checked_included: int = 0
    checked_kg: int = 0
    extra_bag_fee_sgd_per_leg: int = 0
    seat_selection_included: bool = False
    meal_included: bool = False
    verified: bool = False


class CarrierConfig(BaseModel):
    code: str
    name: str
    is_full_service: bool
    baggage: BaggageBlock


class BaggageProfile(BaseModel):
    checked_bags: int = 1
    checked_bag_kg: int = 20
    legs: int = 2


class Threshold(BaseModel):
    route: str
    cabin: Cabin
    target_price_sgd: int
    min_drop_sgd: int


class Alert(BaseModel):
    triggered_at: str  # ISO-8601 UTC
    route: str
    cabin: Cabin
    carrier_code: str
    carrier_name: str = ""
    bag_addon_sgd: int = 0
    departure_date: date
    return_date: date
    prev_price_sgd: int | None
    new_price_sgd: int
    delta_sgd: int | None
    reason: Literal["THRESHOLD_BREACH", "PROMO_DROP"]
    basis: Literal["BARE", "EFFECTIVE"] = "BARE"
    competitor_summary: str | None = None
    dedupe_key: str
    delivered_channels: list[str] = Field(default_factory=list)
