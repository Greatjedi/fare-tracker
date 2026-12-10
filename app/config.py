"""Settings (.env) and config.yaml loader. No carrier codes in code."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, RootModel, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .models import BaggageProfile, CarrierConfig, Threshold


class Settings(BaseSettings):
    """Environment configuration. Never contains or logs API keys."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    flight_provider: str = "mock"
    serpapi_api_key: str | None = Field(default=None, repr=False)
    poll_cron: str | None = None
    poll_cron_hours: str | None = None  # deprecated alias, same cron syntax
    timezone: str = "Asia/Singapore"
    alert_cooldown_hours: int = 72
    database_path: Path = Path("data/fares.db")
    max_searches_per_poll: int = 40  # fallback needs more calls (2026-12-07)
    # seconds between provider calls; 0 in tests, ~12 live
    search_interval_seconds: float = 0
    # seconds between fli (Google Flights) calls specifically: fli throttles
    # after bursts, and the daily range scan hammers it harder than a poll.
    fli_call_spacing_seconds: float = 8.0

    ntfy_topic_url: str | None = None
    telegram_bot_token: str | None = Field(default=None, repr=False)
    telegram_chat_id: str | None = None
    # Public base URL (no trailing slash expected; one is stripped) used to
    # build canonical/og/twitter URLs. None = strip the URL lines instead.
    site_url: str | None = None

    # Web push alerts (FT-J7 Run B). PUSH_ENABLED false = endpoints 503 and
    # the sender does nothing.
    push_enabled: bool = True
    # VAPID contact: must be https://... or mailto:.... Defaults to SITE_URL
    # when set, else the public repo URL. See the vapid_subject property.
    vapid_subject: str | None = None
    # Hard cap on stored subscriptions; new ones past the cap get 429.
    push_max_subscriptions: int = 500
    # When true the rate-limit client IP is CF-Connecting-IP, else the first
    # X-Forwarded-For, else the socket peer. When false always the peer.
    trust_proxy_headers: bool = False

    @field_validator("vapid_subject")
    @classmethod
    def _check_vapid_subject(cls, v: str | None) -> str | None:
        """VAPID_SUBJECT must be https://... or mailto:... (RFC 8292)."""
        if v and not (v.startswith("https://") or v.startswith("mailto:")):
            raise ValueError(
                "VAPID_SUBJECT must start with https:// or mailto:")
        return v

    @property
    def vapid_subject_value(self) -> str:
        """Effective VAPID subject: the configured value, else SITE_URL, else
        https://github.com (never empty: VAPID claims require a sub).

        py_vapid only accepts an https subject WITHOUT a path
        (https://host), so https values are reduced to scheme://host;
        mailto: values pass through unchanged."""
        from urllib.parse import urlparse
        for value in (self.vapid_subject, self.site_url):
            if not value:
                continue
            if value.startswith("mailto:"):
                return value
            host = urlparse(value).hostname
            if value.startswith("https://") and host:
                return f"https://{host}"
        return "https://github.com"

    @property
    def poll_cron_expression(self) -> str:
        """POLL_CRON, else the deprecated POLL_CRON_HOURS, else 3x/day."""
        if self.poll_cron:
            return self.poll_cron
        if self.poll_cron_hours is not None:
            return self.poll_cron_hours
        return "0 9,15,21 * * *"


class Thresholds(RootModel[dict[str, dict[str, dict[str, int]]]]):
    """route -> cabin -> {target_price_sgd, min_drop_sgd}, any routes."""

    def all(self) -> list[Threshold]:
        out: list[Threshold] = []
        for route, cabins in self.root.items():
            for cabin, vals in cabins.items():
                out.append(Threshold(
                    route=route, cabin=cabin.upper(),
                    target_price_sgd=vals["target_price_sgd"],
                    min_drop_sgd=vals["min_drop_sgd"],
                ))
        return out


class FareBrand(BaseModel):
    """One fare family shown in the dashboard strategy panel (config-declared,
    not a live feed - verify against the airline page before relying on it)."""
    name: str
    detail: str


class RangeScanConfig(BaseModel):
    """Daily range-scan mode (FT-J8). per_carrier = one search_dates call per
    full-service airline (the original scan); all_airlines = one grid call per
    window across every airline except the budget ones, then name the airline
    for the cheapest few dates."""
    mode: Literal["per_carrier", "all_airlines"] = "per_carrier"
    max_stops: int = 1           # per direction, 0..2
    identify_cheapest: int = 3   # dates per route+cabin to name (0..10)
    # FT-J8 Run C: prefer the nonstop fare unless the one-stop-or-better
    # fare saves at least BOTH thresholds (owner decision, 2026-12-10).
    prefer_nonstop: bool = True
    nonstop_min_saving_sgd: int = 50   # one-stop must be >= this much cheaper
    nonstop_min_saving_pct: int = 10   # ...AND >= this % cheaper of nonstop
    empty_retry_passes: int = 2        # extra passes over empty/failed windows
    empty_retry_pause_s: int = 60      # pause before each extra pass


class DestinationInfo(BaseModel):
    """Per-destination display metadata (self-hosters customize their cities)."""
    name: str | None = None
    airports: list[str]
    photo: str | None = None        # path under frontend/, e.g. photos/hkg.jpg
    thumb: str | None = None
    photo_alt: str | None = None
    photo_credit: str | None = None


class AppConfig(BaseModel):
    origin: str = "SIN"
    # Display name for the origin; None = use the origin code.
    origin_name: str | None = None
    destinations: dict[str, list[str]]
    # Rich per-destination metadata, keyed by destination code. Populated by
    # _normalise_destinations from either config form (old list form gives
    # name = code, no photo).
    destination_info: dict[str, DestinationInfo] = Field(
        default_factory=dict)
    primary_carrier: str = "CX"
    tracked_carriers: list[str] = Field(default_factory=list)
    lcc_reference_carriers: list[str] = Field(default_factory=list)
    # Optional per-route rival carriers: route -> cabin -> codes. When a
    # route/cabin has an entry it replaces lcc_reference_carriers for that
    # pair; an empty list means "primary only".
    rivals: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    # Per-route full-service carriers to price (route -> codes). When a
    # route has an entry it replaces primary_carrier as the full-service
    # search set for that route; no entry means [primary_carrier].
    full_service: dict[str, list[str]] = Field(default_factory=dict)
    carriers: list[CarrierConfig]
    # FT-J8 range scan: mode block (absent = per_carrier, exactly as before)
    # and the budget airlines left out of the all-airlines scan.
    range_scan: RangeScanConfig = Field(default_factory=RangeScanConfig)
    budget_carriers: list[str] = Field(default_factory=list)
    baggage_profile: BaggageProfile = BaggageProfile()
    thresholds: Thresholds
    strategy: dict[str, str] = Field(default_factory=dict)
    fare_brands: list[FareBrand] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalise_destinations(cls, data: Any) -> Any:
        """Accept both destination forms and keep `destinations` a plain
        code -> airports mapping for every existing reader; the rich metadata
        (name, photo, thumb, photo_alt, photo_credit) lands in
        `destination_info`.

        Rich form:  HKG: {name: Hong Kong, airports: [HKG], photo: ...}
        Old form:   HKG: [HKG]        (name = code, no photo)
        """
        if not isinstance(data, dict):
            return data
        raw = data.get("destinations")
        if not isinstance(raw, dict):
            return data
        dests: dict[str, list[str]] = {}
        info: dict[str, dict[str, Any]] = {}
        for code, value in raw.items():
            if isinstance(value, dict):
                airports = [str(a) for a in (value.get("airports") or [code])]
                meta = value
            else:
                airports = [str(a) for a in value]
                meta = {}
            dests[code] = airports
            info[code] = {
                "name": meta.get("name") or code,
                "airports": airports,
                "photo": meta.get("photo"),
                "thumb": meta.get("thumb"),
                "photo_alt": meta.get("photo_alt"),
                "photo_credit": meta.get("photo_credit"),
            }
        return {**data, "destinations": dests, "destination_info": info}

    def carrier(self, code: str) -> CarrierConfig:
        for c in self.carriers:
            if c.code == code:
                return c
        raise KeyError(f"carrier {code!r} not in config")

    def excluded_carriers(self) -> list[str]:
        """Budget airlines excluded from the all-airlines scan: the union of
        budget_carriers, lcc_reference_carriers and every carrier with
        is_full_service false - upper-cased, de-duplicated, sorted."""
        codes = {str(c).strip().upper()
                 for c in (*self.budget_carriers, *self.lcc_reference_carriers)
                 if str(c).strip()}
        codes |= {c.code.strip().upper() for c in self.carriers
                  if not c.is_full_service and c.code.strip()}
        return sorted(codes)


def default_config_path() -> str:
    """config.yaml path: $CONFIG_PATH when set, else "config.yaml"."""
    return os.environ.get("CONFIG_PATH") or "config.yaml"


def load_config(path: str | Path | None = None) -> AppConfig:
    raw: dict[str, Any] = yaml.safe_load(
        Path(path if path is not None else default_config_path()).read_text())
    return AppConfig(**raw)


def seed_rows(app: AppConfig) -> list[tuple[str, str, int, int]]:
    return [(t.route, t.cabin, t.target_price_sgd, t.min_drop_sgd)
            for t in app.thresholds.all()]
