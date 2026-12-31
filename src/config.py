"""Configuration loader and schema (PRD §5, §16, §23).

Module 1 of the implementation order. Validates ``config.json`` with Pydantic
models, enforces PRD invariants (e.g. profile weights sum to ~100%), supports
an optional local override file (``config.local.json``, gitignored), and never
crashes on bad config — it raises a single aggregate :class:`ConfigError`
listing every problem found (PRD §18: "invalid config file → clear error").

No business logic for later modules lives here; downstream modules receive a
typed :class:`AppConfig`.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from src.utils.places import find_place

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path("config.json")
LOCAL_OVERRIDE_FILENAME = "config.local.json"

#: How the app introduces itself to the sites it reads.
DEFAULT_USER_AGENT = "OLX-Laptop-Deal-Tracker/0.1 (personal use; low frequency)"

#: Condition vocabulary used across config and the future parser (PRD §7).
Condition = Literal["new", "used", "refurbished", "damaged", "unknown"]

#: Valid weight component keys (PRD §11 scoring components).
WEIGHT_COMPONENTS = frozenset(
    {
        "price_value",
        "cpu_score",
        "gpu_score",
        "ram",
        "storage",
        "condition",
        "freshness",
        "distance",
        "screen",
        "battery",
        "size",
        "make",
    }
)
#: How big a laptop is, by its screen: up to 14.5 inches, up to 16.5, and above.
Size = Literal["small", "medium", "large"]


#: Weight names of configs from before the NanoReview lookups were removed.
LEGACY_WEIGHT_NAMES = {"nanoreview_cpu_score": "cpu_score", "nanoreview_gpu_score": "gpu_score"}


def _renamed(data: Any, names: dict[str, str]) -> Any:
    """``data`` with its legacy keys under their new names (a new key wins)."""
    if not isinstance(data, dict) or not any(old in data for old in names):
        return data
    out = {k: v for k, v in data.items() if k not in names}
    for old, new in names.items():
        if old in data:
            out.setdefault(new, data[old])
    return out


class ConfigError(Exception):
    """Raised when configuration is missing, unreadable, or invalid."""


# --------------------------------------------------------------------------- #
# Section models (mirror config.json schema, PRD §23)
# --------------------------------------------------------------------------- #


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = "data/deals.db"


class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    directory: str = "logs"
    console_output: bool = True
    max_recent_runs: int = Field(default=50, ge=1, le=1000)


class RetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_retries: int = Field(default=3, ge=0, le=10)
    #: Backoff schedule in seconds; PRD §18 default: 10s, 30s, 60s.
    backoff_seconds: list[float] = Field(default_factory=lambda: [10.0, 30.0, 60.0])

    @field_validator("backoff_seconds")
    @classmethod
    def _check_backoff(cls, v: list[float]) -> list[float]:
        if not v:
            raise ValueError("retry.backoff_seconds must contain at least one value")
        if any(x < 0 for x in v):
            raise ValueError("retry.backoff_seconds values must be >= 0")
        return v


class SourceConfig(BaseModel):
    """One marketplace source (multi-source architecture; PRD §23 "source").

    Each entry describes a single site the Scheduler should poll — olx.ba,
    ekupi.ba, laptopi.ba, ebay.com … Concrete adapters bind to ``adapter_type``.
    Rate limits are per-site so enabling more sources never turns into
    aggressive scraping against any one host (PRD §3.1/§6.5).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)            # unique id, e.g. "olx_ba"
    adapter_type: Literal["olx", "ekupi", "laptopi", "ebay"] = "olx"
    enabled: bool = True
    base_url: str = "https://www.olx.ba"
    category: str = "laptops"
    region: str = "BiH"
    currency: str = "BAM"                      # native ad currency (ISO-4217)
    target_shipping_country: str = "BA"        # ship-to filter for intl sites
    international: bool = False                # cross-border -> customs/shipping logic
    max_pages: int = Field(default=3, ge=1, le=20)        # newest pages per run, at most
    older_pages_per_run: int = Field(default=2, ge=0, le=20)  # scan of older pages; 0 = off
    #: In-budget ads with an unknown or vague CPU or GPU whose own page is read
    #: each run, one request per ad; 0 = off.
    ad_pages_per_run: int = Field(default=30, ge=0, le=200)
    #: The most seconds a check spends on ad pages: older ads' pages (read
    #: after alerts) get what new ads' pages (read before) leave of it. Read
    #: between checks, older ads' pages have this and ``ad_pages_per_run`` to
    #: themselves.
    ad_page_seconds_per_run: float = Field(default=60.0, ge=5, le=3600)
    #: The most seconds new ads' pages may take, past ``ad_page_seconds_per_run``
    #: when many ads are new (after the app was off): their alerts wait for them.
    new_ad_page_seconds_per_run: float = Field(default=180.0, ge=5, le=3600)
    request_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    delay_between_requests_seconds: float = Field(default=5.0, ge=0)
    #: Seconds between ad page requests; None: ``delay_between_requests_seconds``.
    #: 3 s apart, 613 pages were read in December 2026 without a block.
    ad_page_delay_seconds: float | None = Field(default=3.0, ge=0)
    respect_rate_limits: bool = True
    user_agent: str = Field(default=DEFAULT_USER_AGENT, min_length=1)
    retry: RetryConfig = Field(default_factory=RetryConfig)

    @property
    def ad_page_delay(self) -> float:
        """Seconds between ad page requests."""
        if self.ad_page_delay_seconds is None:
            return self.delay_between_requests_seconds
        return self.ad_page_delay_seconds

    @model_serializer(mode="wrap")
    def _keep_null_delay(self, handler: Any) -> dict[str, Any]:
        """Settings are saved without their None values, but here None is not the default."""
        return {**handler(self), "ad_page_delay_seconds": self.ad_page_delay_seconds}

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        cleaned = v.strip().lower().replace("-", "_").replace(".", "_")
        if not re.fullmatch(r"[a-z0-9_]+", cleaned):
            raise ValueError(
                f"sources[].name '{v}' must be a slug ([a-z0-9_], e.g. 'olx_ba')"
            )
        return cleaned

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, v: str) -> str:
        v = v.rstrip("/")
        if not v.startswith(("http://", "https://")):
            raise ValueError("sources[].base_url must start with http:// or https://")
        return v

    @field_validator("currency")
    @classmethod
    def _check_currency(cls, v: str) -> str:
        v = v.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", v):
            raise ValueError("sources[].currency must be a 3-letter ISO-4217 code")
        return v

    @field_validator("target_shipping_country")
    @classmethod
    def _check_country(cls, v: str) -> str:
        v = v.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", v):
            raise ValueError(
                "sources[].target_shipping_country must be a 2-letter ISO-3166 code"
            )
        return v

    @field_validator("delay_between_requests_seconds")
    @classmethod
    def _warn_low_delay(cls, v: float) -> float:
        if v < 3.0:
            logger.warning(
                "source.delay_between_requests_seconds=%s is below the PRD-recommended "
                "minimum of 3s; increase it to stay polite (PRD §3.1/§6.5).",
                v,
            )
        return v


class ExchangeRatesConfig(BaseModel):
    """Static FX table normalizing every source currency to EUR (base=1.0).

    MVP keeps rates in config (no live FX API); values are "1 <unit> = X EUR".
    BAM peg ≈ 0.51129. Missing currencies make adapters leave normalized
    prices null rather than guessing (fail-safe, PRD §18).
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    base_currency: str = "EUR"
    rates: dict[str, float] = Field(
        default_factory=lambda: {"EUR": 1.0, "BAM": 0.51129, "USD": 0.92, "GBP": 1.15}
    )

    @field_validator("rates")
    @classmethod
    def _check_rates(cls, v: dict[str, float]) -> dict[str, float]:
        bad = {k: x for k, x in v.items() if x <= 0}
        if bad:
            raise ValueError(f"exchange rate(s) must be > 0: {bad}")
        return {k.upper(): float(x) for k, x in v.items()}

    def to_eur(self, amount: float | None, currency: str) -> float | None:
        """Pure lookup conversion; returns None when unknown/negative."""
        if amount is None or amount < 0:
            return None
        rate = self.rates.get(currency.upper())
        if rate is None:
            return None
        return round(amount * rate, 2)


class CustomsConfig(BaseModel):
    """Import-duty/VAT buffer for international purchases into BiH.

    Flat percentage estimates only (PRD §12.5 reseller intuition applies the
    same conservatism): US/UK ≈ 10%, CN ≈ 15%; EU-origin defaults to 0 since
    EU→BiH laptop imports typically carry no duty for personal use. Adapters
    pick the origin rate by seller country; unknown origins use ``default_rate``.
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    enabled: bool = True
    destination_country: str = "BA"
    #: Origin-country ISO-2 -> combined customs+VAT buffer as a fraction.
    rates: dict[str, float] = Field(
        default_factory=lambda: {"US": 0.10, "UK": 0.10, "CN": 0.15}
    )
    default_rate: float = Field(default=0.10, ge=0.0, le=1.0)
    exempt_countries: list[str] = Field(
        default_factory=lambda: ["BA"]  # domestic listings pay nothing
    )

    @field_validator("rates")
    @classmethod
    def _check_rates(cls, v: dict[str, float]) -> dict[str, float]:
        bad = {k: x for k, x in v.items() if not (0.0 <= x <= 1.0)}
        if bad:
            raise ValueError(f"customs rates must be fractions in [0,1]: {bad}")
        return {k.upper(): float(x) for k, x in v.items()}

    def rate_for_origin(self, origin_country: str | None) -> float:
        """Pure lookup: buffer fraction for goods shipped from ``origin_country``."""
        if not self.enabled or origin_country is None:
            return 0.0
        oc = origin_country.strip().upper()
        if oc in {c.upper() for c in self.exempt_countries}:
            return 0.0
        return self.rates.get(oc, self.default_rate)


class ProfileFilters(BaseModel):
    """Mandatory hard filters (PRD §5.1, §11.1). All optional; absent = pass-all."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    price_min: float | None = Field(default=None, ge=0)
    price_max: float | None = Field(default=None, ge=0)
    ram_min_gb: int | None = Field(default=None, ge=1)
    storage_min_gb: int | None = Field(default=None, ge=1)
    storage_type_required: Literal["SSD", "HDD", "any"] | None = None
    dedicated_gpu_required: bool | None = None
    #: The lowest CPU and graphics score (0-100, as each ad's page shows them).
    cpu_min_score: float | None = Field(default=None, ge=0, le=100)
    gpu_min_score: float | None = Field(default=None, ge=0, le=100)
    condition_allowed: list[Condition] | None = None
    exclude_damaged: bool | None = None
    max_listing_age_hours: int | None = Field(default=None, ge=1)
    required_os: list[str] | None = None
    excluded_keywords: list[str] | None = None
    seller_type_allowed: list[Literal["private", "business"]] | None = None
    #: Screen sizes and makers ("lenovo") to keep to. Ads that don't say pass.
    sizes: list[Size] | None = None
    makes: list[str] | None = None
    excluded_makes: list[str] | None = None

    @model_validator(mode="after")
    def _check_price_range(self) -> "ProfileFilters":
        if (
            self.price_min is not None
            and self.price_max is not None
            and self.price_min > self.price_max
        ):
            raise ValueError("filters.price_min must be <= filters.price_max")
        return self

    @field_validator("condition_allowed")
    @classmethod
    def _check_conditions(cls, v: list[str] | None) -> list[str] | None:
        if v is not None and len(v) == 0:
            raise ValueError("filters.condition_allowed must not be an empty list")
        return v


class SearchProfile(BaseModel):
    """A saved search profile: name + mandatory filters + weighted preferences
    (PRD §5, §11). Weights are normalized to 100% by the loader."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    active: bool = False
    description: str | None = None
    filters: ProfileFilters = Field(default_factory=ProfileFilters)
    weights: dict[str, float] = Field(default_factory=dict)
    #: What "best deal" means for this profile (PRD §7).
    mode: Literal["best_value", "cheapest_acceptable", "performance_per_price"] = "best_value"
    notify_min_score: float | None = Field(default=None, ge=0, le=100)
    #: What the "size" and "make" weights reward: the ones liked better.
    preferred_sizes: list[Size] | None = None
    preferred_makes: list[str] | None = None
    #: The "Help me choose" answers this profile was made from, as that page's
    #: address has them; gone once its filters or weights are changed by hand.
    answers: str | None = None

    @field_validator("weights", mode="before")
    @classmethod
    def _rename_legacy_weights(cls, v: Any) -> Any:
        return _renamed(v, LEGACY_WEIGHT_NAMES)

    @field_validator("weights")
    @classmethod
    def _check_weights(cls, v: dict[str, float]) -> dict[str, float]:
        unknown = set(v) - WEIGHT_COMPONENTS
        if unknown:
            raise ValueError(
                f"unknown weight component(s) {sorted(unknown)}; "
                f"allowed: {sorted(WEIGHT_COMPONENTS)}"
            )
        negative = {k: x for k, x in v.items() if x < 0}
        if negative:
            raise ValueError(f"weight values must be >= 0, found {negative}")
        return v

    @model_validator(mode="after")
    def _normalize_weights(self) -> "SearchProfile":
        total = sum(self.weights.values())
        if total <= 0:
            raise ValueError(
                f"profile '{self.name}': weights must sum to a positive value "
                "(PRD §5.2 weighted preferences)"
            )
        if abs(total - 100.0) > 1.0:
            logger.warning(
                "profile '%s': weights sum to %.2f, not 100 — normalizing automatically (PRD §5).",
                self.name,
                total,
            )
        # Store normalized-to-100 weights so the scoring engine can rely on them.
        object.__setattr__(
            self, "weights", {k: (v / total) * 100.0 for k, v in self.weights.items()}
        )
        return self


NotificationChannel = Literal["console", "desktop", "email", "webhook"]
_IMPLEMENTED_CHANNELS = ("console", "desktop")

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class DigestConfig(BaseModel):
    """A daily or weekly message with each active profile's best deals still listed.

    The first check at or after ``hour`` (in ``AppConfig.timezone``; on
    ``weekday`` when weekly) sends it, on the alert channels.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    frequency: Literal["off", "daily", "weekly"] = "off"
    hour: int = Field(default=8, ge=0, le=23)
    weekday: Weekday = "monday"
    deals_per_profile: int = Field(default=5, ge=1, le=10)


class NotificationConfig(BaseModel):
    """Notification decision thresholds (PRD §14, §23 "notification")."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    #: Each profile announces this share (%) of its ads, the best ones; 0
    #: announces every ad from ``minimum_score``, whatever the profile.
    alert_best_percent: float = Field(default=5.0, ge=0, le=100)
    minimum_score: float = Field(default=75.0, ge=0, le=100)
    minimum_cpu_score: float | None = Field(default=None, ge=0)
    minimum_gpu_score: float | None = Field(default=None, ge=0)
    notify_only_new_listings: bool = True
    notify_price_drops: bool = True
    min_price_drop_percent: float = Field(default=5.0, ge=0, le=100)
    max_notifications_per_run: int = Field(default=5, ge=1, le=100)
    batch_notifications: bool = False
    cooldown_hours: float = Field(default=24.0, ge=0)
    channels: list[NotificationChannel] = Field(default_factory=lambda: ["console"])
    digest: DigestConfig = Field(default_factory=DigestConfig)

    @model_validator(mode="before")
    @classmethod
    def _rename_legacy_minimums(cls, data: Any) -> Any:
        return _renamed(data, {
            "minimum_nanoreview_cpu_score": "minimum_cpu_score",
            "minimum_nanoreview_gpu_score": "minimum_gpu_score",
        })

    @field_validator("channels")
    @classmethod
    def _check_channels(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("notification.channels must contain at least one channel")
        dupes = {c for c in v if v.count(c) > 1}
        if dupes:
            raise ValueError(f"duplicate notification channels: {sorted(dupes)}")
        return v


class ScoringConfig(BaseModel):
    """Scoring-engine tuning defaults (PRD §11, §12.2 confidence)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    default_profile: str = Field(min_length=1)
    missing_spec_confidence_penalty: float = Field(default=0.15, ge=0, le=1)
    unknown_hardware_confidence_penalty: float = Field(default=0.30, ge=0, le=1)
    #: A listing this confident or more keeps its whole score; below it the
    #: score shrinks in step with confidence ...
    full_trust_confidence: float = Field(default=0.6, gt=0, le=1)
    #: ... down to this share of it at 0% confidence, so a listing nothing
    #: is known about never ranks near the top.
    zero_confidence_score_factor: float = Field(default=0.5, ge=0, le=1)

    @model_validator(mode="before")
    @classmethod
    def _drop_explanation_language(cls, data: Any) -> Any:
        """Ignore a setting nothing used; ``AppConfig.language`` replaces it."""
        if isinstance(data, dict) and "explanation_language" in data:
            data = {k: v for k, v in data.items() if k != "explanation_language"}
        return data


class LocationConfig(BaseModel):
    """Where the user is, and how far a laptop may be (PRD §5.1, §5.2 "location").

    ``places`` names cities, towns, cantons/regions or entities (see
    :mod:`src.utils.places`), as OLX's location menu picks them: a whole
    region, or some places in it. Leaving it empty turns location handling
    off. ``strict`` keeps only ads from inside the places; ``area`` also keeps
    ads within ``radius_km`` of the nearest one's centre. Either way, the
    profile weight ``distance`` gives nearer ads more points.

    The single ``place`` of older configs is read as a one-place list.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    places: tuple[str, ...] = ()
    mode: Literal["strict", "area"] = "area"
    radius_km: float = Field(default=50.0, gt=0, le=1000)

    @model_validator(mode="before")
    @classmethod
    def _upgrade_single_place(cls, data: Any) -> Any:
        if isinstance(data, dict) and "place" in data:
            data = dict(data)
            place = data.pop("place")
            data.setdefault("places", [place] if place else [])
        return data

    @field_validator("places", mode="before")
    @classmethod
    def _check_places(cls, v: Any) -> tuple[str, ...]:
        if isinstance(v, str):
            v = [v]
        names: dict[str, None] = {}
        for text in v or ():
            if text is None or not str(text).strip():
                continue
            found = find_place(str(text))
            if found is None:
                raise ValueError(
                    f"unknown place '{str(text).strip()}'; use a city or municipality ('Tuzla', "
                    "'Sarajevo - Centar'), a town ('Sarajevo'), a canton or region "
                    "('Kanton Sarajevo', 'Regija Banja Luka') or an entity ('Republika Srpska')"
                )
            names.setdefault(found.name, None)
        return tuple(names)

    @property
    def enabled(self) -> bool:
        return bool(self.places)

    @property
    def only_city_ids(self) -> frozenset[int]:
        """OLX's ids of the only cities ads may be from (``strict`` mode);
        empty when ads from elsewhere count too."""
        if self.mode != "strict":
            return frozenset()
        return frozenset().union(*(find_place(name).city_ids for name in self.places))


# --------------------------------------------------------------------------- #
# Root config
# --------------------------------------------------------------------------- #


class CatalogConfig(BaseModel):
    """The makers' catalogs that name the hardware of an exact model code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: A free Open Icecat account's username (icecat.biz); without one only
    #: HP's parts list is asked.
    icecat_username: str | None = None


class AppConfig(BaseModel):
    """Fully validated application configuration (root of config.json)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    app_name: str = "OLX Laptop Deal Tracker"
    version: str = "0.1.0"
    #: The language of the dashboard, the alerts and the digest: English or
    #: Serbian (:mod:`src.utils.i18n`). Logs and config errors stay in English.
    language: Literal["en", "sr"] = "en"
    check_interval_minutes: int = Field(default=10, ge=1, le=1440)
    currency: str = "BAM"
    timezone: str = "Europe/Sarajevo"
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    # --- multi-source pivot ------------------------------------------------
    sources: list[SourceConfig] = Field(default_factory=list)
    exchange_rates: ExchangeRatesConfig = Field(default_factory=ExchangeRatesConfig)
    customs: CustomsConfig = Field(default_factory=CustomsConfig)
    # ------------------------------------------------------------------------
    scoring: ScoringConfig = Field(
        default_factory=lambda: ScoringConfig(default_profile="Best Value Laptop")
    )
    notification: NotificationConfig = Field(default_factory=NotificationConfig)
    location: LocationConfig = Field(default_factory=LocationConfig)
    catalog: CatalogConfig = Field(default_factory=CatalogConfig)
    profiles: list[SearchProfile] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _drop_nanoreview(cls, data: Any) -> Any:
        """Ignore the settings of the NanoReview lookups, which were removed."""
        if isinstance(data, dict) and "nanoreview" in data:
            data = {k: v for k, v in data.items() if k != "nanoreview"}
        return data

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_source(cls, data: Any) -> Any:
        """Accept the pre-pivot single ``source`` object as one-element list."""
        if isinstance(data, dict) and "source" in data and "sources" not in data:
            data = dict(data)
            legacy = data.pop("source") or {}
            if isinstance(legacy, dict):
                legacy = {**legacy, "name": legacy.get("name", "olx_ba")}
            else:  # already a SourceConfig instance
                legacy = legacy.model_copy(update={"name": "olx_ba"}).model_dump()
            data["sources"] = [legacy]
        return data

    @model_validator(mode="after")
    def _cross_section_checks(self) -> "AppConfig":
        errors: list[str] = []

        names = [s.name for s in self.sources]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            errors.append(f"duplicate source names: {dupes}")

        enabled = [s for s in self.sources if s.enabled]
        if not enabled:
            logger.warning(
                "No enabled sources in config — the pipeline will fetch nothing."
            )
        for s in enabled:
            if s.international and s.currency not in self.exchange_rates.rates:
                logger.warning(
                    "source '%s' currency %s missing from exchange_rates; its prices "
                    "cannot be normalized to EUR.",
                    s.name,
                    s.currency,
                )

        # A default profile that doesn't exist is a config *mistake*; an empty
        # profile list may simply mean "nothing configured yet" (fresh install,
        # allow_defaults=True), so we only cross-check when profiles exist.
        if self.profiles and self.scoring.default_profile not in {p.name for p in self.profiles}:
            errors.append(
                f"scoring.default_profile '{self.scoring.default_profile}' does not match "
                f"any profile name {[p.name for p in self.profiles]}"
            )

        pnames = [p.name for p in self.profiles]
        pdupes = sorted({n for n in pnames if pnames.count(n) > 1})
        if pdupes:
            errors.append(f"duplicate profile names: {pdupes}")

        unsupported = [c for c in self.notification.channels if c not in _IMPLEMENTED_CHANNELS]
        if unsupported:
            logger.warning(
                "notification channel(s) %s are not implemented yet; nothing will be sent there.",
                unsupported,
            )

        if errors:
            raise ValueError("; ".join(errors))
        return self

    # -- convenience accessors (pure lookups, no business logic) ------------

    def get_profile(self, name: str) -> SearchProfile | None:
        return next((p for p in self.profiles if p.name == name), None)

    @property
    def default_search_profile(self) -> SearchProfile | None:
        """The configured default; ``None`` only while there are no profiles."""
        return self.get_profile(self.scoring.default_profile)

    @property
    def active_profiles(self) -> list[SearchProfile]:
        return [p for p in self.profiles if p.active]

    def get_source(self, name: str) -> SourceConfig | None:
        return next((s for s in self.sources if s.name == name), None)

    @property
    def enabled_sources(self) -> list[SourceConfig]:
        return [s for s in self.sources if s.enabled]

    #: Back-compat accessor used by Module 4 / early code paths.
    @property
    def primary_source(self) -> SourceConfig:
        """First enabled source (falls back to defaults when none configured)."""
        for s in self.sources:
            if s.enabled:
                return s
        return SourceConfig(name="olx_ba")


# --------------------------------------------------------------------------- #
# Loading helpers
# --------------------------------------------------------------------------- #


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` onto ``base`` (override wins).

    Dicts merge key-by-key; all other values (including lists) replace wholesale.
    """
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _read_json(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"could not read config file {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"invalid JSON in {path} (line {exc.lineno}, col {exc.colno}): {exc.msg}"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a JSON object at the top level")
    return data


def load_config(
    path: str | os.PathLike[str] = DEFAULT_CONFIG_PATH,
    *,
    allow_defaults: bool = False,
) -> AppConfig:
    """Load, validate, and return :class:`AppConfig`.

    Behaviour:
      * Reads ``path`` (default ``config.json``).
      * If ``config.local.json`` sits next to it, deep-merges it on top
        (gitignored personal overrides such as notification thresholds).
      * Aggregates *all* validation problems into one :class:`ConfigError`
        with human-readable messages (PRD §16/§18).
      * ``allow_defaults=True`` builds a config from schema defaults when the
        file is missing (useful for tests); otherwise a missing file is an error.

    Raises:
        ConfigError: missing/unreadable file (unless ``allow_defaults``), or
            any schema/semantic violation.
    """
    path = Path(path)

    try:
        raw = _read_json(path)
    except ConfigError:
        if not allow_defaults:
            raise
        logger.warning("config file %s missing — falling back to schema defaults.", path)
        raw = {}

    local_path = path.parent / LOCAL_OVERRIDE_FILENAME
    if local_path.is_file():
        logger.info("applying local config override: %s", local_path)
        raw = _deep_merge(raw, _read_json(local_path))

    try:
        cfg = AppConfig.model_validate(raw)
    except ValidationError as exc:
        lines = [f"Invalid configuration in {path}:"]
        for err in exc.errors(include_url=False):
            loc = ".".join(str(part) for part in err["loc"]) or "<root>"
            lines.append(f"  - {loc}: {err['msg']}")
        raise ConfigError("\n".join(lines)) from exc

    if not cfg.profiles:
        logger.warning(
            "Config defines no search profiles — the pipeline will score nothing "
            "until at least one profile is added (PRD §5)."
        )

    logger.info(
        "Loaded config: %d profile(s), active=%s, interval=%d min, db=%s",
        len(cfg.profiles),
        [p.name for p in cfg.active_profiles] or cfg.scoring.default_profile,
        cfg.check_interval_minutes,
        cfg.database.path,
    )
    return cfg


def _restore_overridden(
    data: dict[str, Any], own: dict[str, Any], local: dict[str, Any]
) -> None:
    """Put config.json's ``own`` value back wherever ``data`` merely repeats
    the ``local`` override."""
    for key, override in local.items():
        if key not in data:
            continue
        if isinstance(override, dict) and isinstance(data[key], dict):
            sub_own = own.get(key)
            _restore_overridden(data[key], sub_own if isinstance(sub_own, dict) else {}, override)
        elif data[key] == override:
            if key in own:
                data[key] = own[key]
            else:
                del data[key]
        else:
            logger.warning(
                "'%s' was changed, but %s overrides it; edit it there.",
                key, LOCAL_OVERRIDE_FILENAME,
            )


def save_config(
    cfg: AppConfig,
    path: str | os.PathLike[str] = DEFAULT_CONFIG_PATH,
) -> None:
    """Serialize the validated AppConfig back to config.json.

    Settings that come from ``config.local.json`` stay there: where ``cfg``
    still has the override's value, config.json keeps its own.

    Safety: writes to a temporary file first, then ``os.replace()`` to
    prevent corruption if the process is interrupted mid-write.

    Always writes ``sources`` (never the legacy ``source`` key).
    """
    import tempfile

    path = Path(path)
    data = cfg.model_dump(mode="json", exclude_none=True)
    # Ensure we never write the legacy single-source key.
    data.pop("source", None)
    for profile in data.get("profiles", []):
        profile["weights"] = {k: round(v, 2) for k, v in profile["weights"].items()}

    local_path = path.parent / LOCAL_OVERRIDE_FILENAME
    if local_path.is_file():
        own = _read_json(path) if path.is_file() else {}
        _restore_overridden(data, own, _read_json(local_path))

    # mkstemp creates private files; keep the permissions config.json has.
    mode = path.stat().st_mode & 0o777 if path.is_file() else 0o644

    # Write atomically: tmp file → os.replace().
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".config_", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, str(path))
    except BaseException:
        # Clean up the temp file on any failure.
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    logger.info("Configuration saved to %s", path)


__all__ = [
    "AppConfig",
    "ConfigError",
    "CustomsConfig",
    "DatabaseConfig",
    "DigestConfig",
    "ExchangeRatesConfig",
    "LocationConfig",
    "LoggingConfig",
    "NotificationChannel",
    "NotificationConfig",
    "ProfileFilters",
    "RetryConfig",
    "ScoringConfig",
    "SearchProfile",
    "SourceConfig",
    "WEEKDAYS",
    "WEIGHT_COMPONENTS",
    "load_config",
    "save_config",
]
