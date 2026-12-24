"""Scoring Engine (PRD §11, §5, §7, §21.6).

Pure, deterministic, offline ranking of parsed :class:`~src.models.domain.Listing`
objects against a :class:`~src.config.SearchProfile`.

Contract
--------
``score_listings(listings, profile, hardware_provider=None, app_config=None,
market=None) -> ScoringResult``

Pipeline per listing:

1. **Mandatory hard filters** (PRD §11.1) — anything failing is moved to
   :class:`ExcludedListing` with human-readable reasons and never scored.
   The configured location (``app_config.location``) adds one: in ``strict``
   mode only ads from inside its places pass, in ``area`` mode also ads within
   ``radius_km`` of the nearest place's centre.
2. **Component scores** (§11.2), each 0–100 or ``None`` when unknown:
   price_value, cpu_score, gpu_score, ram, storage,
   condition, freshness, and distance when a location is configured.
   CPU/GPU come from the injected *provider* (in a check, the built-in
   benchmark table, :mod:`src.services.hardware_benchmarks`), except that a
   CPU named only by its family ("i5") is scored from similar ads that name
   theirs (:mod:`src.services.family_cpu`), when *market* has enough of them.
   price_value asks two things. Two thirds of it (:data:`MARKET_SHARE`):
   is the price low for what the ad has, against what ads with the same
   hardware ask (:mod:`src.services.market_price`, fitted on the stored ads
   and passed in as *market*)? The other third: where does it sit in the
   profile's budget, 100 at its minimum and 0 at its maximum? Without a
   market the budget alone decides, as it did before the market existed;
   an ad the market cannot judge (no CPU score) counts as fairly priced.
3. **Weighted score** (§11.3) using profile weights. Missing components
   have their weight redistributed proportionally across known components.
4. **Confidence** (§11.7): starts from the parser-supplied listing confidence
   and is reduced for every missing component / unknown hardware, using the
   penalties configured in ``app_config.scoring``, and a little for hardware
   hardware scores, as the benchmark table's figures are approximations
   (§6.6): less for a model it lists than for an estimate.
5. **Final score**: the weighted score, shrunk when confidence is low. At or
   above ``scoring.full_trust_confidence`` it is kept whole; below, it falls in
   step with confidence to ``scoring.zero_confidence_score_factor`` of itself
   at 0%. Redistributing missing weight assumes the unknown parts are as good
   as the known ones; this keeps a listing nothing is known about from
   outranking ones whose hardware was checked.
6. **Explanation** (§11.5): short human-readable "why this deal" reasons.

Modes
-----
Taken from ``profile.mode`` unless passed explicitly:

* ``best_value`` (default) — weighted score as above.
* ``cheapest_acceptable`` — same filters/scores; sorting prefers the lowest
  effective EUR price.
* ``performance_per_price`` — combined performance (CPU+GPU blended by use
  case) divided by effective EUR price; listings without a usable price or
  without any performance data are excluded in this mode.

Integration notes (reported minimal deviations from the task text):
* The existing profile model stores prices in BAM (config.json "Price limits
  in BAM"; spec_normalizer converts KM→EUR at 1/1.95583).  Limits are
  therefore converted BAM→EUR via :meth:`ExchangeRatesConfig.to_eur`,
  preferring the configured rate over the hardcoded peg. Listings whose
  native currency is not BAM/EUR are skipped as unpriceable until the
  multi-source FX wiring lands.
* Providers answer on the internal 0–100 scale, either as a number or as a
  :class:`~src.services.hardware_benchmarks.BenchmarkMatch`.
* Sponsored exclusion is default per PRD §6.2; profiles cannot opt in because
  the frozen config model has no sponsored field (see
  ``score_listings(allow_sponsored=...)``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Mapping, NamedTuple, Protocol, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.config import ExchangeRatesConfig, LocationConfig, ProfileFilters, SearchProfile, Size
from src.models.domain import Listing, ParsedSpecs, ScreenSpecs
from src.services.condition import condition_points, judged_condition
from src.services.cpu_age import launch_year
from src.services.family_cpu import FamilyCpus, names_only_a_family
from src.services.laptop_models import MAKES, make_of
from src.services.market_price import MarketPrices, PriceJudgement, Sample
from src.services.memory_power import graphics_factor, likely_factors, unknown_build
from src.services.spec_normalizer import ram_generation
from src.utils.pacing import Steps, finish
from src.utils.places import Place, find_place, place_distance_km, selection_label

# --------------------------------------------------------------------------- #
# Constants & defaults
# --------------------------------------------------------------------------- #

#: BAM→EUR peg fallback (1 EUR = 1.95583 KM) used only if the injected config
#: has no BAM rate. Prefer the configured ExchangeRatesConfig rate.
BAM_TO_EUR_PEG = 1.0 / 1.95583

#: Weight keys accepted in profile weights (mirrors config.WEIGHT_COMPONENTS).
COMPONENT_WEIGHT_KEYS: tuple[str, ...] = (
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
)
#: Parts many ads say nothing about: an unknown one is left out of the score,
#: as any missing part is, but costs no confidence.
EXTRA_COMPONENTS: frozenset[str] = frozenset({"screen", "battery", "size", "make"})

#: Sensible defaults when a profile omits components entirely (task §5).
DEFAULT_WEIGHTS: dict[str, float] = {
    "price_value": 35.0,
    "cpu_score": 20.0,
    "gpu_score": 15.0,
    "ram": 10.0,
    "storage": 10.0,
    "condition": 5.0,
    "freshness": 5.0,
}

#: CPU/GPU blend per use case (task §3 "performance score").
PERFORMANCE_BLEND: dict[str, tuple[float, float]] = {
    "general": (0.70, 0.30),
    "programming": (0.80, 0.20),
    "gaming": (0.40, 0.60),
    "creative": (0.60, 0.40),
}
DEFAULT_USE_CASE = "general"
#: Words in a profile's name or description that tell its use case.
_USE_CASE_WORDS = {
    "gaming": ("gaming",),
    "programming": ("programming", "programiranj"),
    "creative": ("creative", "kreativ"),
}

MODES = ("best_value", "cheapest_acceptable", "performance_per_price")

#: A drive this close under a profile's minimum still meets it. Makers sell one
#: class of drive as 480, 500 or 512 GB, and Windows shows them as 447 to 477:
#: 447 / 512 = 0.873. The next class down (320, 750 GB) is under 0.75 of it.
_DRIVE_CLASS = 0.865

#: The drive a newer laptop has when its ad doesn't say. Of 3,300 ads for ones
#: with a CPU from 2019 on that do say (December 2026), 3 have no SSD, and 97
#: to 99% have 256 GB or more; only 47 to 81% have 512.
USUAL_DRIVE_GB, USUAL_DRIVE_SINCE = 256, 2019

#: Confidence penalties (task §3/§4); overridden by app_config.scoring.
_MISSING_SPEC_PENALTY_DEFAULT = 0.15
_UNKNOWN_HW_PENALTY_DEFAULT = 0.30
_FULL_TRUST_CONFIDENCE_DEFAULT = 0.6
_ZERO_CONFIDENCE_FACTOR_DEFAULT = 0.5
#: Scored parts the ad and the maker's specs can disagree on
#: (:mod:`src.services.catalog_check`), as the explanation names them.
_DISAGREEMENT_LABELS = {"cpu": "CPU", "gpu": "Graphics", "ram": "Memory", "storage": "Storage"}

_LOCAL_CURRENCIES = {"BAM", "EUR"}

#: Share of the price score that compares the price with what ads with the
#: same hardware ask; the rest is where it sits in the profile's budget.
MARKET_SHARE = 2.0 / 3.0
#: The market points an ad gets when the market cannot judge it (no CPU
#: score): as if it were priced like similar ads.
MARKET_NEUTRAL = 50.0
#: A price at most this share of what similar ads ask is called strong, and
#: one at least ``_HIGH_PRICE`` times it high.
_STRONG_PRICE = 0.85
_HIGH_PRICE = 1.15


def _utcnow() -> datetime:
    """Injectable clock so freshness scoring is testable/deterministic."""
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------- #
# Provider protocol (no lookups happen in the engine itself)
# --------------------------------------------------------------------------- #


class ScoreProvider(Protocol):
    """Anything that can answer "what is the 0–100 performance score of this
    normalized hardware name?"  Returns ``None`` when unknown.

    Implementations may also return a ``BenchmarkMatch`` (anything with
    ``score`` and ``tier``) or an ``(score, source_url)`` tuple — the engine
    normalizes all shapes.
    """

    def get_cpu_score(self, name: str) -> float | None: ...  # pragma: no cover

    def get_gpu_score(self, name: str) -> float | None: ...  # pragma: no cover


def _extract_score(value: Any) -> tuple[float | None, str | None]:
    """Normalize a provider reply into (score on the 0–100 scale, source_url)."""
    if value is None:
        return None, None
    score: Any = value
    url: str | None = None
    if isinstance(value, tuple) and len(value) == 2:
        score, url = value
    elif isinstance(value, (int, float)):
        pass
    else:  # HardwareScore-like duck type
        score = getattr(value, "score", None)
        url = getattr(value, "source_url", None)
    if score is None:
        return None, url
    try:
        raw = float(score)
    except (TypeError, ValueError):
        return None, url
    if not math.isfinite(raw):
        return None, url
    return round(min(max(raw, 0.0), 100.0), 1), url


#: Confidence lost per hardware score from the benchmark table, by its tier
#: (PRD §6.6): a listed model, or an estimate from its family.
_ESTIMATE_PENALTY = {"exact": 0.05, "family": 0.10}
#: The same when the ad names only the CPU's family: any of its models may be meant.
_FAMILY_ONLY_PENALTY = 0.20
#: The same for one ad selling several laptops: its specs may be any of theirs.
_LOT_PENALTY = 0.15
#: The same, once per ad, when it does not say how the memory is fitted or what
#: power the graphics card gets: small, as that holds for most ads.
_UNKNOWN_BUILD_PENALTY = 0.02
#: How far off a hardware score may be, in points, by how it was found.
_TIER_SPREAD = {"family": 3.0, "similar ads": 6.0}
#: Where the score of a part an ad does not give most likely lies: eight in ten
#: ads that give it, December 2026.
_USUAL_SCORES = {"cpu_score": (22.0, 80.0), "gpu_score": (11.0, 40.0), "ram": (60.0, 92.0), "storage": (60.0, 85.0)}


#: What the explanation says a hardware score comes from, by its tier; any
#: other is a figure from the benchmark table.
_SCORE_SOURCES = {
    "family": "an estimate from similar models",
    "similar ads": "an estimate from similar ads at this price, as the ad names only the CPU's family",
}


def _estimate_penalty(reply: Any) -> float:
    """Penalty for an approximate score (a plain number counts as exact data)."""
    return _ESTIMATE_PENALTY.get(getattr(reply, "tier", None) or "", 0.0)


def _lookup_hardware(
    provider: Any | None, kind: str, name: str | None
) -> tuple[float | None, float, str | None]:
    """Ask ``provider`` for a CPU or GPU score: (score, confidence penalty
    for an approximate score, its tier)."""
    if not name or provider is None:
        return None, 0.0, None
    getter = getattr(provider, f"get_{kind}_score", None)
    if callable(getter):
        reply = getter(name)
    elif callable(provider):
        reply = provider(kind, name)
    else:
        return None, 0.0, None
    score, _url = _extract_score(reply)
    if score is None:
        return None, 0.0, None
    return score, _estimate_penalty(reply), getattr(reply, "tier", None)


# --------------------------------------------------------------------------- #
# Result models
# --------------------------------------------------------------------------- #


class ScoredListing(BaseModel):
    """One ranked listing with full audit trail (PRD §11.5 explanations)."""

    model_config = ConfigDict(frozen=True)

    listing: Listing
    profile_name: str
    mode: str
    final_score: float = Field(ge=0.0, le=100.0)
    #: The weighted score before low confidence shrank it into ``final_score``.
    weighted_score: float | None = Field(default=None, ge=0.0, le=100.0)
    component_scores: dict[str, float | None]
    #: Where the score most likely lies, for what the ad leaves unsaid
    #: (:mod:`src.services.memory_power`).
    score_low: float | None = None
    score_high: float | None = None
    reasons: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    matched_profile: bool = True
    effective_price_eur: float | None = None
    performance_score: float | None = None
    performance_per_price: float | None = None
    #: Straight-line km from the configured location; None when off or unknown.
    distance_km: float | None = None


class ExcludedListing(BaseModel):
    """A listing removed by a mandatory filter (or unpriceable in PPP mode)."""

    model_config = ConfigDict(frozen=True)

    listing: Listing
    reasons: list[str]
    profile_name: str
    mode: str
    #: The same, by the limit each is about.
    unmet: tuple[Unmet, ...] = ()


class ScoringResult(BaseModel):
    """Batch outcome returned by :func:`score_listings`."""

    model_config = ConfigDict(frozen=True)

    profile_name: str
    mode: str
    scored_listings: list[ScoredListing] = Field(default_factory=list)
    excluded_listings: list[ExcludedListing] = Field(default_factory=list)

    @property
    def scored_count(self) -> int:
        return len(self.scored_listings)

    @property
    def excluded_count(self) -> int:
        return len(self.excluded_listings)


# --------------------------------------------------------------------------- #
# Price helpers
# --------------------------------------------------------------------------- #


def _bam_to_eur(amount: float, fx: ExchangeRatesConfig | None) -> float:
    if fx is not None:
        converted = fx.to_eur(amount, "BAM")
        if converted is not None:
            return converted
    return amount * BAM_TO_EUR_PEG


def _profile_limits_eur(
    filters: ProfileFilters, fx: ExchangeRatesConfig | None
) -> tuple[float | None, float | None]:
    """Convert profile price limits (stored in BAM) to EUR."""
    lo = _bam_to_eur(filters.price_min, fx) if filters.price_min is not None else None
    hi = _bam_to_eur(filters.price_max, fx) if filters.price_max is not None else None
    return lo, hi


def _listing_effective_eur(listing: Listing) -> float | None:
    """Effective EUR price, or None if it cannot be trusted."""
    eff = listing.effective_price_eur
    if eff is None:
        return None
    if listing.currency not in _LOCAL_CURRENCIES:
        # Cross-currency totals need shipping/customs normalization which the
        # Parser owns; refuse to silently mis-scale them here.
        return None
    return eff


# --------------------------------------------------------------------------- #
# Mandatory filters (PRD §11.1)
# --------------------------------------------------------------------------- #


class Unmet(NamedTuple):
    """A limit of the profile that an ad does not meet."""

    limit: str  # the ProfileFilters field, or "" for what no profile accepts
    reason: str
    unsaid: bool = False  # the ad only leaves it open


def size_class(inches: float | None) -> Size | None:
    """Which of :data:`src.config.Size` a screen of ``inches`` is."""
    if not inches:
        return None
    return "small" if inches <= 14.5 else "medium" if inches <= 16.5 else "large"


def _has_usual_drive(specs: ParsedSpecs) -> bool:
    """Whether a laptop whose ad doesn't describe its drive can be taken to have
    an SSD of :data:`USUAL_DRIVE_GB`, as nearly all do from its CPU's year on."""
    return (launch_year(specs.cpu.normalized_name) or 0) >= USUAL_DRIVE_SINCE


def _apply_mandatory_filters(
    listing: Listing,
    filters: ProfileFilters,
    fx: ExchangeRatesConfig | None,
    *,
    now: datetime,
    allow_sponsored: bool,
    allow_missing_price: bool,
) -> list[Unmet]:
    unmet: list[Unmet] = []
    specs = listing.parsed_specs

    def fails(limit: str, reason: str, unsaid: bool = False) -> None:
        unmet.append(Unmet(limit, reason, unsaid))

    if listing.status != "active":
        fails("", f"Listing status is '{listing.status}', not 'active'.")

    if listing.is_accessory_or_parts:
        fails("", "Accessory or spare-parts ad, not a laptop.")

    if listing.is_sponsored and not allow_sponsored:
        fails("", "Sponsored listing excluded (profile does not allow promoted ads).")

    price_eur = _listing_effective_eur(listing)
    if price_eur is None:
        if listing.currency not in _LOCAL_CURRENCIES:
            fails("", f"Cannot normalize price to EUR (currency {listing.currency}); FX wiring pending.")
        elif not allow_missing_price:
            fails("", "Missing price (price-on-request listings excluded by default).")
    else:
        lo, hi = _profile_limits_eur(filters, fx)
        if lo is not None and price_eur < lo:
            fails("price_min", f"Price below minimum budget ({price_eur:.0f} EUR < {lo:.0f} EUR).")
        if hi is not None and price_eur > hi:
            fails("price_max", f"Price above maximum budget ({price_eur:.0f} EUR > {hi:.0f} EUR).")

    if filters.ram_min_gb is not None:
        if specs.ram_gb is None:
            fails("ram_min_gb", f"RAM unknown; profile requires at least {filters.ram_min_gb} GB.", True)
        elif specs.ram_gb < filters.ram_min_gb:
            fails("ram_min_gb", f"RAM below minimum requirement ({specs.ram_gb} GB < {filters.ram_min_gb} GB).")

    if filters.storage_min_gb is not None:
        if specs.storage_gb is None and filters.storage_min_gb <= USUAL_DRIVE_GB and _has_usual_drive(specs):
            pass
        elif specs.storage_gb is None:
            fails("storage_min_gb", f"Storage unknown; profile requires at least {filters.storage_min_gb} GB.", True)
        elif specs.storage_gb < filters.storage_min_gb * _DRIVE_CLASS:
            fails("storage_min_gb", f"Storage below minimum ({specs.storage_gb} GB < {filters.storage_min_gb} GB).")

    if filters.storage_type_required in ("SSD", "HDD"):
        # ParsedSpecs.storage_type is Literal["SSD","HDD","hybrid","unknown"];
        # NVMe-class drives normalize to "SSD" upstream, so no "NVMe" member here.
        req, stype = filters.storage_type_required, specs.storage_type
        unsaid = stype in (None, "unknown")
        ssd = stype == "hybrid" or (unsaid and _has_usual_drive(specs))
        if stype != req and not (req == "SSD" and ssd):
            fails(
                "storage_type_required",
                f"Storage type does not match required {req} (found {stype or 'unknown'}).",
                unsaid,
            )

    if filters.dedicated_gpu_required:
        gpu = specs.gpu
        dedicated = gpu.is_dedicated if gpu.is_dedicated is not None else (gpu.gpu_type == "dedicated")
        if not dedicated:
            fails("dedicated_gpu_required", "Dedicated GPU required but listing has none / unknown.")

    condition = judged_condition(listing)
    if filters.condition_allowed is not None and condition not in filters.condition_allowed:
        fails(
            "condition_allowed",
            f"Condition '{condition}' not in allowed conditions {sorted(filters.condition_allowed)}.",
        )

    if filters.exclude_damaged and condition == "damaged":
        fails("exclude_damaged", "Damaged listing excluded by profile.")

    if filters.max_listing_age_hours is not None:
        limit, posted = filters.max_listing_age_hours, _aware(listing.posted_at)
        if posted is None:
            fails("max_listing_age_hours", f"Posting date unknown; profile limits age to {limit} h.", True)
        else:
            age_h = (now - posted).total_seconds() / 3600.0
            if age_h > limit:
                fails("max_listing_age_hours", f"Listing too old ({age_h:.0f} h > {limit} h limit).")

    if filters.excluded_keywords:
        haystack = f"{listing.title} {listing.description or ''}".lower()
        hits = [kw for kw in filters.excluded_keywords if kw.lower() in haystack]
        if hits:
            fails("excluded_keywords", f"Excluded keyword(s) present: {', '.join(sorted(hits))}.")

    if filters.seller_type_allowed and listing.seller_type not in filters.seller_type_allowed:
        fails(
            "seller_type_allowed",
            f"Seller type '{listing.seller_type}' not allowed ({sorted(filters.seller_type_allowed)}).",
        )

    if filters.required_os:
        os_name = (specs.operating_system or "").lower()
        if not any(w in os_name for w in (o.lower() for o in filters.required_os)):
            fails("required_os", f"Required OS not detected (wanted {filters.required_os}).")

    make = make_of(listing.title)
    if filters.makes and make is not None and make not in filters.makes:
        fails("makes", f"Make '{make}' is not among {filters.makes}.")
    if filters.excluded_makes and make in filters.excluded_makes:
        fails("excluded_makes", f"Make '{make}' is excluded.")

    # A third of the ads don't give their screen's size, so one that doesn't passes.
    size = size_class(specs.screen_size_inches)
    if filters.sizes and size is not None and size not in filters.sizes:
        fails("sizes", f"Screen size {specs.screen_size_inches:g} inches is not among {filters.sizes}.")

    return unmet


def _too_slow(filters: ProfileFilters, components: Mapping[str, float | None]) -> list[Unmet]:
    """Why the hardware is under the profile's lowest scores, if it is. As with
    the other minimums, an ad that doesn't say does not meet one."""
    unmet: list[Unmet] = []
    for label, part in (("CPU", "cpu"), ("Graphics", "gpu")):
        limit, score = f"{part}_min_score", components[f"{part}_score"]
        least = getattr(filters, limit)
        if least is None:
            continue
        if score is None:
            unmet.append(Unmet(limit, f"{label} unknown; profile requires a score of at least {least:g}.", True))
        elif score < least:
            unmet.append(Unmet(limit, f"{label} score below minimum requirement ({score:g} < {least:g})."))
    return unmet


# --------------------------------------------------------------------------- #
# Location (PRD §5.1 "location preferences", §5.2 "location nearby")
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LocationRule:
    """The user's location, as the engine applies it to each ad."""

    places: tuple[Place, ...]
    strict: bool
    radius_km: float

    @classmethod
    def from_config(cls, cfg: LocationConfig | None) -> "LocationRule | None":
        found = [find_place(name) for name in (cfg.places if cfg is not None else ())]
        places = tuple(p for p in found if p is not None)
        if not places:
            return None
        return cls(places=places, strict=cfg.mode == "strict", radius_km=float(cfg.radius_km))

    @property
    def name(self) -> str:
        return selection_label([p.name for p in self.places])

    @property
    def scale_km(self) -> float:
        """Where an ad has no distance points left: the radius, or the far edge
        of the largest place when that lies farther out."""
        return max(self.radius_km, *(p.extent_km for p in self.places))

    @staticmethod
    def locate(listing: Listing) -> Place | None:
        return find_place(listing.location)

    def nearest(self, where: Place) -> Place:
        return min(self.places, key=lambda p: place_distance_km(p, where))

    def centre(self, where: Place) -> str:
        """The nearest place's name as a point to measure from, for explanations."""
        place = self.nearest(where)
        if place.kind in ("region", "entity"):
            return f"the centre of {place.name}"
        return place.name

    def contains(self, where: Place) -> bool:
        return any(p.contains(where) for p in self.places)

    def distance_km(self, where: Place | None) -> float | None:
        if where is None:
            return None
        return min(place_distance_km(p, where) for p in self.places)

    def exclusion(self, listing: Listing) -> str | None:
        """Why ``listing`` is outside the user's location, or None when it is not."""
        where = self.locate(listing)
        if self.strict:
            if where is None:
                return f"Location unknown; only ads from {self.name} are allowed."
            if not self.contains(where):
                return f"Located in {where.name}, outside {self.name}."
            return None
        if where is None or self.contains(where):
            return None  # an unknown place is kept; it just earns no distance points
        km = self.distance_km(where)
        if km > self.radius_km:
            return (
                f"Located in {where.name}, {km:.0f} km from {self.centre(where)} "
                f"(area is {self.radius_km:.0f} km)."
            )
        return None

    def points(self, km: float | None) -> float | None:
        """100 at the centre, falling evenly to 0 at :attr:`scale_km`."""
        if km is None:
            return None
        return round(max(0.0, 1.0 - km / self.scale_km) * 100.0, 1)


# --------------------------------------------------------------------------- #
# Component scores (PRD §11.2)
# --------------------------------------------------------------------------- #


def _price_score(price_eur: float | None, lo: float | None, hi: float | None) -> float | None:
    """Lower effective EUR price within the range scores higher."""
    if price_eur is None:
        return None
    lo = lo or 0.0
    if hi is None or hi <= lo:
        return 50.0  # nothing to compare against
    frac = (price_eur - lo) / (hi - lo)
    frac = min(max(frac, 0.0), 1.0)
    return round((1.0 - frac) * 100.0, 1)


_RAM_LADDER: list[tuple[int, float]] = [
    (2, 20.0),
    (4, 35.0),
    (8, 60.0),
    (16, 80.0),
    (32, 92.0),
    (64, 100.0),
]


#: Points for the memory generation, on top of the size ladder; unstated
#: types count as DDR4, the usual laptop memory.
_RAM_GENERATION_POINTS = {5: 6.0, 4: 0.0, 3: -10.0, 2: -20.0}
#: The usual speed of each generation; faster or slower memory moves the
#: score a little: at most ``_RAM_SPEED_MAX_POINTS`` either way, under half
#: the step between generations, so speed never outweighs the type.
_RAM_BASE_SPEED = {5: 5600, 4: 3200, 3: 1600, 2: 800}
_RAM_SPEED_MAX_POINTS = 2.5


def _ram_score(
    ram_gb: int | None, ram_type: str | None = None, speed_mts: int | None = None
) -> float | None:
    """Size first; then the memory type, and less so its speed."""
    if ram_gb is None:
        return None
    best = 10.0
    for cap, pts in _RAM_LADDER:
        if ram_gb >= cap:
            best = max(best, pts)
    gen = ram_generation(ram_type)
    if gen is None:
        return best
    best += _RAM_GENERATION_POINTS.get(gen, -20.0)
    base = _RAM_BASE_SPEED.get(gen)
    if speed_mts and base:
        step = (speed_mts / base - 1.0) * 10.0
        best += max(-_RAM_SPEED_MAX_POINTS, min(step, _RAM_SPEED_MAX_POINTS))
    return round(min(max(best, 0.0), 100.0), 1)


_STORAGE_TYPE_POINTS = {"SSD": 78.0, "hybrid": 60.0, "HDD": 30.0}


def _storage_score(storage_gb: int | None, storage_type: str | None) -> float | None:
    if storage_gb is None and storage_type not in _STORAGE_TYPE_POINTS:
        return None
    capacity_pts = 0.0
    if storage_gb is not None:
        # Drives are advertised as 1000 or 1024, 500 or 512, 240 or 256 …
        if storage_gb >= 2000:
            capacity_pts = 100.0
        elif storage_gb >= 1000:
            capacity_pts = 90.0
        elif storage_gb >= 480:
            capacity_pts = 80.0
        elif storage_gb >= 240:
            capacity_pts = 65.0
        elif storage_gb >= 120:
            capacity_pts = 50.0
        else:
            capacity_pts = 30.0
    type_pts = _STORAGE_TYPE_POINTS.get(storage_type) if storage_type else None
    if type_pts is None:
        return capacity_pts if capacity_pts > 0 else None
    if capacity_pts == 0.0:
        return type_pts
    return round(0.6 * capacity_pts + 0.4 * type_pts, 1)


def describe_screen(screen: ScreenSpecs | None) -> str:
    """"2560 × 1600 IPS, 120 Hz, 400 nits, 100% sRGB"-like, from what is known."""
    if screen is None:
        return "unknown"
    first = " ".join(x for x in (
        f"{screen.width_px} × {screen.height_px}" if screen.width_px else "", screen.panel or "",
    ) if x)
    rest = [
        f"{screen.refresh_hz} Hz" if screen.refresh_hz else "",
        f"{screen.nits} nits" if screen.nits else "",
        f"{screen.gamut_p3_pct}% of DCI-P3" if screen.gamut_p3_pct else "",
    ]
    return ", ".join(x for x in (first, *rest) if x)


def _between(value: float, low: float, high: float) -> float:
    """0 at ``low``, 100 at ``high``, in a straight line, and no further."""
    return min(100.0, max(0.0, (value - low) / (high - low) * 100.0))


#: A typical laptop screen (1920 x 1080 IPS, 60 Hz, about 300 nits, 45% NTSC)
#: scores this; each part moves it up or down.
_TYPICAL_SCREEN = 50.0
_FHD_PIXELS = 1920 * 1080
_PANEL_POINTS = {"OLED": 15.0, "mini-LED": 15.0, "IPS": 0.0, "VA": -10.0, "TN": -20.0}


def screen_score(screen: ScreenSpecs | None) -> float | None:
    """0-100, a typical screen 50. Resolution: 1366 x 768 -25, 1920 x 1200
    +2, 2560 x 1600 +11, 2880 x 1800 +15, 3840 x 2400 +25 (by pixel count,
    on a log scale). Panel: OLED and mini-LED +15, IPS 0, VA -10, TN -20.
    Refresh rate: 120 Hz +7.5, 240 Hz +15. Brightness: 300 nits 0, 600 nits
    +10, 250 nits -1.7. Gamut: 100% sRGB +5, 100% DCI-P3 +10. A part nothing
    names counts as typical; None when neither resolution, panel nor refresh
    rate is known."""
    if screen is None or not (screen.width_px or screen.panel or screen.refresh_hz):
        return None
    points = _TYPICAL_SCREEN
    if screen.width_px and screen.height_px:
        steps = math.log2(screen.width_px * screen.height_px / _FHD_PIXELS)
        points += max(-25.0, steps * 25.5) if steps < 0 else min(25.0, steps * 11.6)
    if screen.panel:
        points += _PANEL_POINTS[screen.panel]
    if screen.refresh_hz:
        points += min(15.0, max(0.0, math.log2(screen.refresh_hz / 60) * 7.5))
    if screen.nits:
        points += min(10.0, max(-5.0, (screen.nits - 300) / 30))
    if screen.gamut_p3_pct:
        points += min(10.0, max(0.0, (screen.gamut_p3_pct - 45) / 5.5))
    return round(min(100.0, max(0.0, points)), 1)


#: Hours of light use per watt-hour of battery, by how frugal the laptop is.
#: Rough figures from reviews: a MacBook Air's 52.6 Wh lasts 15-18 hours, an
#: ordinary laptop's 50 Wh 7-8, a gaming laptop's 90 Wh 5-6.
_HOURS_PER_WH_FRUGAL = 0.29  # Apple silicon, Snapdragon X, Intel Core Ultra 2xxV
_HOURS_PER_WH = 0.15
_HOURS_PER_WH_H_SERIES = 0.11  # a performance (H, HS, HX) CPU
_HOURS_PER_WH_DEDICATED = 0.07  # a dedicated GPU
_BATTERY_HEALTH_WORDS = {"slaba": 0.5, "slabo": 0.5, "loša": 0.5, "loše": 0.5, "losa": 0.5, "lose": 0.5}


def battery_hours(specs: ParsedSpecs) -> float | None:
    """Rough hours of light use: the battery's capacity, times its health when
    the ad gives it ("85%", "slaba"), times how long the CPU and GPU make each
    watt-hour last. Without a capacity, what the seller says ("do 3h")."""
    if specs.battery_wh is None:
        return specs.battery_hours
    health = specs.battery_health or ""
    share = int(health[:-1]) / 100 if health.endswith("%") else _BATTERY_HEALTH_WORDS.get(health, 1.0)
    cpu, model = specs.cpu.normalized_name or "", (specs.cpu.model or "").upper()
    if cpu.startswith(("Apple", "Qualcomm")) or (cpu.startswith("Intel Core Ultra") and model.endswith("V")):
        per_wh = _HOURS_PER_WH_FRUGAL
    elif specs.gpu.is_dedicated:
        per_wh = _HOURS_PER_WH_DEDICATED
    elif model.endswith(("H", "HS", "HX")):
        per_wh = _HOURS_PER_WH_H_SERIES
    else:
        per_wh = _HOURS_PER_WH
    return round(specs.battery_wh * share * per_wh, 1)


def battery_score(specs: ParsedSpecs) -> float | None:
    """0-100 by hours of light use (:func:`battery_hours`): 0 hours 0, a
    typical 7.5 hours 50, 15 hours or more 100."""
    hours = battery_hours(specs)
    return None if hours is None else round(_between(hours, 0, 15), 1)


def _freshness_raw(posted_at: datetime | None, now: datetime) -> float | None:
    """None encodes 'unknown posting date' (scored neutrally, confidence cut)."""
    posted = _aware(posted_at)
    if posted is None:
        return None
    age_h = max((now - posted).total_seconds() / 3600.0, 0.0)
    if age_h < 1:
        return 100.0
    if age_h < 6:
        return 85.0
    if age_h < 24:
        return 70.0
    if age_h < 72:
        return 40.0
    return 20.0


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #


class ScoringEngine:
    """Stateless scorer bound to one profile + provider + config snapshot."""

    def __init__(
        self,
        profile: SearchProfile,
        hardware_provider: Any | None = None,
        app_config: Any | None = None,
        market: Any | None = None,
    ) -> None:
        self.profile = profile
        self.provider = hardware_provider
        #: What ads with the same hardware ask (:class:`MarketPrices`, or
        #: anything with its ``judge``); None judges prices by the budget alone.
        self.market = market
        self.fx: ExchangeRatesConfig | None = getattr(app_config, "exchange_rates", None)
        scoring_cfg = getattr(app_config, "scoring", None)
        self.missing_spec_penalty = float(
            getattr(scoring_cfg, "missing_spec_confidence_penalty", _MISSING_SPEC_PENALTY_DEFAULT)
        )
        self.unknown_hw_penalty = float(
            getattr(scoring_cfg, "unknown_hardware_confidence_penalty", _UNKNOWN_HW_PENALTY_DEFAULT)
        )
        self.full_trust_confidence = float(
            getattr(scoring_cfg, "full_trust_confidence", _FULL_TRUST_CONFIDENCE_DEFAULT)
        )
        self.zero_confidence_factor = float(
            getattr(scoring_cfg, "zero_confidence_score_factor", _ZERO_CONFIDENCE_FACTOR_DEFAULT)
        )
        self.location = LocationRule.from_config(getattr(app_config, "location", None))
        self.weights = self._resolve_weights(profile, located=self.location is not None)
        self.use_case = self._resolve_use_case(profile)

    # -- weights ------------------------------------------------------------ #

    @staticmethod
    def _resolve_weights(profile: SearchProfile, *, located: bool = False) -> dict[str, float]:
        """The profile's own weights, normalized to sum 100 (PRD §5.2).

        A component the profile leaves out does not count; the defaults apply
        only when the profile declares no weights at all. ``distance`` counts
        only while a location is configured (``located``).
        """
        weights = {
            k: float(v)
            for k, v in profile.weights.items()
            if k in COMPONENT_WEIGHT_KEYS and v > 0 and (located or k != "distance")
        }
        if not weights:
            weights = dict(DEFAULT_WEIGHTS)
        total = sum(weights.values())
        return {k: (v / total) * 100.0 for k, v in weights.items()}

    @staticmethod
    def _resolve_use_case(profile: SearchProfile) -> str:
        hay = f"{profile.name} {profile.description or ''}".lower()
        for key, words in _USE_CASE_WORDS.items():
            if any(word in hay for word in words):
                return key
        return DEFAULT_USE_CASE

    # -- main entry ----------------------------------------------------------- #

    def score(
        self,
        listings: Sequence[Listing],
        *,
        mode: str | None = None,
        now: datetime | None = None,
        allow_sponsored: bool = False,
        allow_missing_price: bool = False,
    ) -> ScoringResult:
        return finish(self.score_steps(
            listings, mode=mode, now=now, allow_sponsored=allow_sponsored, allow_missing_price=allow_missing_price,
        ))

    def score_steps(
        self,
        listings: Sequence[Listing],
        *,
        mode: str | None = None,
        now: datetime | None = None,
        allow_sponsored: bool = False,
        allow_missing_price: bool = False,
    ) -> Steps[ScoringResult]:
        mode = mode or getattr(self.profile, "mode", None) or "best_value"
        if mode not in MODES:
            raise ValueError(f"unknown scoring mode '{mode}'; expected one of {MODES}")
        clock = _aware(now) or _utcnow()
        lo_eur, hi_eur = _profile_limits_eur(self.profile.filters, self.fx)

        scored: list[ScoredListing] = []
        excluded: list[ExcludedListing] = []
        eligible: list[Listing] = []

        for listing in listings:
            yield
            unmet = _apply_mandatory_filters(
                listing,
                self.profile.filters,
                self.fx,
                now=clock,
                allow_sponsored=allow_sponsored,
                allow_missing_price=allow_missing_price,
            )
            outside = self.location.exclusion(listing) if self.location else None
            if outside:
                unmet.append(Unmet("", outside))
            if unmet:
                excluded.append(self._excluded(listing, unmet, mode))
                continue
            eligible.append(listing)

        if hi_eur is None:
            # No budget ceiling: rank prices against the dearest listing on offer.
            prices = {p for p in map(_listing_effective_eur, eligible) if p is not None}
            hi_eur = max(prices) if len(prices) > 1 else None

        for listing in eligible:
            yield
            price_eur = _listing_effective_eur(listing)
            components, flags = self._component_scores(listing, price_eur, lo_eur, hi_eur, clock)
            cpu_s = components["cpu_score"]
            gpu_s = components["gpu_score"]
            perf = self._performance_score(cpu_s, gpu_s)

            unmet = _too_slow(self.profile.filters, components)
            if mode == "performance_per_price" and (
                price_eur is None or price_eur <= 0 or perf is None
            ):
                unmet.append(Unmet("", "Cannot rank by performance per price (missing price or hardware scores)."))
            if unmet:
                excluded.append(self._excluded(listing, unmet, mode))
                continue

            final, weighted, conf, why = self._combine(listing, components, price_eur, flags)
            low, high = self._likely_range(components, weighted, final, flags["spread"])
            ppp = (perf / price_eur) if (perf is not None and price_eur and price_eur > 0) else None

            scored.append(
                ScoredListing(
                    listing=listing,
                    profile_name=self.profile.name,
                    mode=mode,
                    final_score=final,
                    weighted_score=weighted,
                    score_low=low,
                    score_high=high,
                    component_scores=components,
                    reasons=why,
                    confidence=conf,
                    effective_price_eur=price_eur,
                    performance_score=perf,
                    performance_per_price=round(ppp, 4) if ppp is not None else None,
                    distance_km=flags.get("distance_km"),
                )
            )

        self._sort(scored, mode, self.full_trust_confidence)
        return ScoringResult(
            profile_name=self.profile.name,
            mode=mode,
            scored_listings=scored,
            excluded_listings=excluded,
        )

    def _excluded(self, listing: Listing, unmet: Sequence[Unmet], mode: str) -> ExcludedListing:
        return ExcludedListing(
            listing=listing, reasons=[u.reason for u in unmet], profile_name=self.profile.name,
            mode=mode, unmet=tuple(unmet),
        )

    # -- components ------------------------------------------------------------ #

    def _component_scores(
        self,
        listing: Listing,
        price_eur: float | None,
        lo: float | None,
        hi: float | None,
        now: datetime,
    ) -> tuple[dict[str, float | None], dict[str, Any]]:
        specs = listing.parsed_specs
        cpu_s, cpu_penalty, cpu_tier = _lookup_hardware(self.provider, "cpu", specs.cpu.normalized_name)
        gpu_s, gpu_penalty, gpu_tier = _lookup_hardware(self.provider, "gpu", specs.gpu.normalized_name)
        cpu_for_price = cpu_s
        if cpu_tier == "family" and names_only_a_family(specs.cpu):
            cpu_penalty = _FAMILY_ONLY_PENALTY
            guess_cpu = getattr(self.market, "guess_cpu", None)
            guess = guess_cpu(listing, price_eur) if guess_cpu is not None else None
            if guess is not None:
                cpu_s, cpu_for_price, cpu_tier = guess.score, guess.whatever_the_price, "similar ads"
        fresh_raw = _freshness_raw(listing.posted_at, now)
        budget_points = _price_score(price_eur, lo, hi)
        judgement: PriceJudgement | None = None
        if self.market is not None and price_eur is not None:
            judgement = self.market.judge(listing, price_eur, cpu_for_price, gpu_s)
        factor = graphics_factor(specs)
        if gpu_s is not None:
            gpu_s = round(min(gpu_s * factor, 100.0), 1)
        spread: dict[str, tuple[float, float]] = {}
        likely = likely_factors(specs)
        for kind, value, tier in (("cpu", cpu_s, cpu_tier), ("gpu", gpu_s, gpu_tier)):
            if value is not None:
                off = _TIER_SPREAD.get(tier, 0.0)
                less, more = likely[kind]
                spread[f"{kind}_score"] = (
                    max(value - math.hypot(value * (1 - less), off), 0.0),
                    min(value + math.hypot(value * (more - 1), off), 100.0),
                )
        comps: dict[str, float | None] = {
            "price_value": self._price_value(budget_points, judgement),
            "cpu_score": cpu_s,
            "gpu_score": gpu_s,
            "ram": _ram_score(specs.ram_gb, specs.ram_type, specs.ram_speed_mts),
            "storage": _storage_score(specs.storage_gb, specs.storage_type),
            "condition": condition_points(listing),
            # Unknown posting date → neutral 50 (confidence discounted via flag).
            "freshness": 50.0 if fresh_raw is None else fresh_raw,
            "screen": screen_score(specs.screen),
            "battery": battery_score(specs),
        }
        for part, liked, have in (
            ("size", self.profile.preferred_sizes, size_class(specs.screen_size_inches)),
            ("make", self.profile.preferred_makes, make_of(listing.title)),
        ):
            if liked:
                comps[part] = None if have is None else 100.0 if have in liked else 0.0
        flags: dict[str, Any] = {
            "unknown_freshness": fresh_raw is None,
            "cpu_estimated": cpu_penalty,
            "gpu_estimated": gpu_penalty,
            "spread": spread,
            "graphics_factor": factor,
            "cpu_tier": cpu_tier,
            "gpu_tier": gpu_tier,
            "price_budget_points": budget_points,
            "price_expected_eur": judgement.expected_eur if judgement is not None else None,
            "same_laptop": judgement.same_laptop if judgement is not None else 0,
        }
        if self.location is not None:
            where = self.location.locate(listing)
            km = self.location.distance_km(where)
            comps["distance"] = self.location.points(km)
            flags["place"] = where
            flags["distance_km"] = None if km is None else round(km, 1)
        return comps, flags

    def _price_value(self, budget_points: float | None, judgement: PriceJudgement | None) -> float | None:
        """Blend what similar ads ask with where the price sits in the budget."""
        if budget_points is None:
            return None
        if self.market is None:
            return budget_points
        market_points = judgement.points if judgement is not None else MARKET_NEUTRAL
        return round(MARKET_SHARE * market_points + (1.0 - MARKET_SHARE) * budget_points, 1)

    def _performance_score(self, cpu: float | None, gpu: float | None) -> float | None:
        w_cpu, w_gpu = PERFORMANCE_BLEND[self.use_case]
        if cpu is not None and gpu is not None:
            return round(w_cpu * cpu + w_gpu * gpu, 1)
        if cpu is not None:
            return cpu
        if gpu is not None:
            return gpu
        return None

    # -- combine --------------------------------------------------------------- #

    def _combine(
        self,
        listing: Listing,
        comps: Mapping[str, float | None],
        price_eur: float | None,
        flags: Mapping[str, Any],
    ) -> tuple[float, float, float, list[str]]:
        """Return (final score, weighted score, confidence, reasons)."""
        known_w = 0.0
        acc = 0.0
        missing: list[str] = []
        for key, weight in self.weights.items():
            val = comps.get(key)
            if val is None:
                missing.append(key)
            else:
                acc += weight * val
                known_w += weight
        # Missing weight is redistributed proportionally over known parts.
        weighted = round(acc / known_w, 1) if known_w > 0 else 0.0

        conf = float(listing.confidence)
        for key in missing:
            if key in ("cpu_score", "gpu_score"):
                conf -= self.unknown_hw_penalty
            elif key not in EXTRA_COMPONENTS:
                conf -= self.missing_spec_penalty
        if flags.get("unknown_freshness"):
            conf -= self.missing_spec_penalty
        if price_eur is None and "price_value" not in missing:
            conf -= self.missing_spec_penalty
        for kind in ("cpu", "gpu"):
            if f"{kind}_score" in self.weights:
                conf -= flags.get(f"{kind}_estimated", 0.0)
        if "lot" in listing.parsed_specs.faults:
            conf -= _LOT_PENALTY
        if unknown_build(listing.parsed_specs):
            conf -= _UNKNOWN_BUILD_PENALTY
        conf = round(min(max(conf, 0.0), 1.0), 3)
        final = round(weighted * self.trust_factor(conf), 1)

        reasons = self._explain(listing, comps, price_eur, flags)
        if final < weighted:
            reasons.append(
                f"Score lowered from {weighted:.0f} to {final:.0f}: confidence is only "
                f"{conf:.0%} because data is missing or unconfirmed."
            )
        elif conf < 0.6:
            reasons.append("Confidence reduced due to missing or ambiguous data.")
        return final, weighted, conf, reasons

    def _likely_range(
        self, comps: Mapping[str, float | None], weighted: float, final: float,
        spread: Mapping[str, tuple[float, float]],
    ) -> tuple[float, float]:
        """Where ``final`` most likely lies: what each part's own range moves
        the weighted score by, taken together as independent of each other."""
        known = sum(w for key, w in self.weights.items() if comps.get(key) is not None)
        if known <= 0:
            return final, final
        below = above = 0.0
        for key, weight in self.weights.items():
            value = comps.get(key)
            if value is not None:
                low, high = spread.get(key, (value, value))
                share = weight / known
            else:  # left out of the score: what if it were given?
                low, high = _USUAL_SCORES.get(key, (weighted, weighted))
                value, share = weighted, weight / (known + weight)
            below = math.hypot(below, share * max(value - low, 0.0))
            above = math.hypot(above, share * max(high - value, 0.0))
        trust = final / weighted if weighted > 0 else 1.0
        return round(max(final - below * trust, 0.0), 1), round(min(final + above * trust, 100.0), 1)

    def trust_factor(self, confidence: float) -> float:
        """Share of the weighted score a listing this confident keeps."""
        if confidence >= self.full_trust_confidence:
            return 1.0
        floor = self.zero_confidence_factor
        return floor + (1.0 - floor) * max(confidence, 0.0) / self.full_trust_confidence

    # -- explanations (§11.5) ---------------------------------------------------- #

    def _explain(
        self,
        listing: Listing,
        comps: Mapping[str, float | None],
        price_eur: float | None,
        flags: Mapping[str, Any],
    ) -> list[str]:
        why: list[str] = []
        if price_eur is not None:
            expected = flags.get("price_expected_eur")
            budget = flags.get("price_budget_points")
            if expected is not None and math.isfinite(expected) and expected > 0:
                ratio = price_eur / expected
                same = flags.get("same_laptop") or 0
                if same > 1:
                    like = f"what {same} other ads for the same laptop ask (about {expected:.0f} EUR)"
                elif same:
                    like = f"what another ad for the same laptop asks (about {expected:.0f} EUR)"
                else:
                    like = f"what ads for similar laptops ask (about {expected:.0f} EUR)"
                if ratio <= _STRONG_PRICE:
                    why.append(f"Strong price: {price_eur:.0f} EUR is {1 - ratio:.0%} below {like}.")
                elif ratio >= _HIGH_PRICE:
                    why.append(f"High price: {price_eur:.0f} EUR is {ratio - 1:.0%} above {like}.")
                else:
                    why.append(f"Fair price: {price_eur:.0f} EUR is close to {like}.")
            elif self.market is not None and expected is None:
                why.append(f"Price {price_eur:.0f} EUR is within budget; with the CPU unknown, "
                           "it is not compared with similar ads.")
            elif budget is not None and budget >= 70:
                why.append(f"Strong price: {price_eur:.0f} EUR near the bottom of the budget range.")
            else:
                why.append(f"Price {price_eur:.0f} EUR is within budget.")
        else:
            why.append("No numeric price; kept as price-on-request (price score 0).")

        cpu_source = _SCORE_SOURCES.get(flags.get("cpu_tier"), "the benchmark table")
        gpu_source = _SCORE_SOURCES.get(flags.get("gpu_tier"), "the benchmark table")

        cpu_specs = listing.parsed_specs.cpu
        if cpu_specs.inferred_from and cpu_specs.normalized_name:
            how = "taken from" if cpu_specs.inferred_exact else "assumed from"
            why.append(
                f"CPU not named in the ad: {cpu_specs.normalized_name}, {how} {cpu_specs.inferred_from}."
            )
        cpu = comps.get("cpu_score")
        if cpu is None:
            if listing.parsed_specs.cpu.normalized_name:
                why.append(f"CPU benchmark unknown: {listing.parsed_specs.cpu.normalized_name} "
                           "is not in the benchmark table.")
            else:
                why.append("CPU benchmark unknown: the ad does not name the CPU.")
        elif cpu >= 70:
            why.append(f"CPU score is strong according to {cpu_source}.")
        elif cpu < 40:
            why.append(f"CPU score is weak according to {cpu_source}.")
        else:
            why.append(f"CPU score is acceptable according to {cpu_source}.")

        gpu = comps.get("gpu_score")
        gpu_specs = listing.parsed_specs.gpu
        if gpu_specs.inferred_from and gpu_specs.normalized_name:
            why.append(
                f"Graphics not named in the ad: {gpu_specs.normalized_name}, taken from {gpu_specs.inferred_from}."
            )
        elif gpu_specs.from_cpu and gpu_specs.normalized_name:
            why.append(f"Graphics: {gpu_specs.normalized_name}, built into the CPU.")
        if gpu is None:
            why.append("GPU score is weak or missing.")
        elif gpu >= 70:
            why.append(f"GPU score is strong according to {gpu_source}.")
        elif gpu < 40:
            why.append(f"GPU score is weak according to {gpu_source}.")

        specs = listing.parsed_specs
        maker = specs.catalog
        for part, (said, theirs) in (maker.upgraded.items() if maker is not None else ()):
            why.append(
                f"{_DISAGREEMENT_LABELS[part]}: the ad says {said}, {maker.source} says {theirs}. "
                "An upgrade, as shops often make: the ad's counts, and confidence is slightly lower."
            )
        for part, (said, theirs) in (maker.disagreed.items() if maker is not None else ()):
            if part in _DISAGREEMENT_LABELS:
                why.append(
                    f"{_DISAGREEMENT_LABELS[part]}: the ad says {said or 'otherwise'}, {maker.source} says "
                    f"{theirs}. The worse counts, and confidence is lower."
                )
        factor = flags.get("graphics_factor", 1.0)
        if "gpu_score" in self.weights and comps.get("gpu_score") is not None:
            if specs.gpu.is_dedicated and factor != 1.0:
                why.append(f"The graphics card gets {specs.card_watts} W here, which its score takes into account.")
            elif factor < 1.0:
                why.append("One memory stick: the built-in graphics are slower than usual, and score lower.")
            elif factor > 1.0:
                why.append("Two memory channels: the built-in graphics are faster than usual, and score higher.")
        for part, other in specs.also_said.items():
            why.append(f"{_DISAGREEMENT_LABELS[part]}: the ad also says {other}, so confidence is slightly lower.")
        if comps.get("ram") is None:
            why.append("RAM unknown — confidence reduced.")
        else:
            kind = f" {specs.ram_type}" if specs.ram_type else ""
            gen = ram_generation(specs.ram_type)
            if specs.ram_gb is not None and specs.ram_gb >= 16:
                why.append(f"{specs.ram_gb} GB{kind} RAM meets the requirement comfortably.")
            elif gen is not None and gen >= 5:
                why.append(f"Fast{kind} memory.")
            if gen is not None and gen <= 3:
                why.append(f"Old{kind} memory is slower than DDR4/DDR5.")

        st = comps.get("storage")
        if st is None:
            why.append("Storage unknown — confidence reduced.")
        elif listing.parsed_specs.storage_type in ("SSD", "hybrid"):
            why.append("SSD storage improves value.")

        screen = comps.get("screen")
        if screen is not None and "screen" in self.weights:
            why.append(f"Screen: {describe_screen(specs.screen)} ({screen:.0f}/100).")
        battery = comps.get("battery")
        if battery is not None and "battery" in self.weights:
            if specs.battery_wh is None:
                why.append(f"Battery: up to {specs.battery_hours:g} hours, the seller says ({battery:.0f}/100).")
            else:
                why.append(
                    f"Battery: {specs.battery_wh:g} Wh, about {battery_hours(specs):.0f} hours of light use "
                    f"({battery:.0f}/100)."
                )

        size, make = specs.screen_size_inches, make_of(listing.title)
        if comps.get("size") and "size" in self.weights:
            why.append(f"Its screen's size, {size:g}″, is one the profile prefers.")
        if comps.get("make") and "make" in self.weights:
            why.append(f"Its make, {MAKES[make]}, is one the profile prefers.")
        if self.profile.filters.sizes and not size:
            why.append("The ad doesn't give the screen's size, which the profile limits.")
        if self.profile.filters.makes and not make:
            why.append("The ad doesn't name the make, which the profile limits.")
        if self.profile.filters.storage_type_required == "SSD" and specs.storage_type in (None, "unknown"):
            why.append("The ad doesn't say it has an SSD, as nearly all laptops its age do.")

        condition = judged_condition(listing)
        if condition == "refurbished" and listing.condition == "new":
            year = launch_year(specs.cpu.normalized_name)
            why.append(f"Ticked as new, but its CPU is from {year}: counted as refurbished.")
        faults = [words for kind, words in specs.faults.items() if kind != "lot"]
        if faults:
            why.append(f"Faults the ad admits to: {'; '.join(dict.fromkeys(faults))}.")
        if "lot" in specs.faults:
            why.append("Several laptops in one ad: its specs and price may be those of different ones.")

        if comps.get("freshness") is not None and comps["freshness"] >= 70:
            why.append("Listing is recent.")
        if flags.get("unknown_freshness"):
            why.append("Posting date unknown — freshness neutral.")

        if self.location is not None:
            where, km = flags.get("place"), flags.get("distance_km")
            if where is None or km is None:
                why.append("Location unknown — distance not scored.")
            elif km < 1:
                why.append(f"Located in {where.name}, at your location.")
            else:
                why.append(f"Located in {where.name}, {km:.0f} km from {self.location.centre(where)}.")

        return why

    # -- sorting (§7) -------------------------------------------------------------- #

    @staticmethod
    def _sort(scored: list[ScoredListing], mode: str, full_trust: float) -> None:
        if mode == "cheapest_acceptable":
            # A listing too unsure to judge is not "acceptable": the trusted
            # ones come first, each group cheapest first.
            scored.sort(
                key=lambda s: (
                    s.confidence < full_trust,
                    s.effective_price_eur if s.effective_price_eur is not None else float("inf"),
                    -s.final_score,
                )
            )
        elif mode == "performance_per_price":
            scored.sort(
                key=lambda s: (-(s.performance_per_price or 0.0), -s.final_score)
            )
        else:  # best_value
            scored.sort(
                key=lambda s: (
                    -s.final_score,
                    s.effective_price_eur if s.effective_price_eur is not None else float("inf"),
                    -(s.component_scores.get("freshness") or 0.0),
                )
            )


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def score_listings_steps(
    listings: Sequence[Listing],
    profile: SearchProfile,
    hardware_provider: Any | None,
    app_config: Any | None,
    *,
    now: datetime,
    market: Any | None,
) -> Steps[ScoringResult]:
    """:func:`score_listings` in steps, in the profile's own mode."""
    engine = ScoringEngine(profile, hardware_provider=hardware_provider, app_config=app_config, market=market)
    return engine.score_steps(listings, mode=profile.mode, now=now)


def score_listings(
    listings: Sequence[Listing],
    profile: SearchProfile,
    hardware_provider: Any | None = None,
    app_config: Any | None = None,
    *,
    mode: str | None = None,
    now: datetime | None = None,
    allow_sponsored: bool = False,
    allow_missing_price: bool = False,
    market: Any | None = None,
) -> ScoringResult:
    """Score and rank ``listings`` for ``profile`` (pure, offline, deterministic).

    See module docstring for modes and integration notes. ``hardware_provider``
    answers hardware scores (protocol :class:`ScoreProvider`); the engine
    itself looks nothing up. ``market`` says what ads with the same hardware
    ask (see :func:`market_prices`); without it prices are judged by the
    budget alone.
    """
    engine = ScoringEngine(
        profile, hardware_provider=hardware_provider, app_config=app_config, market=market
    )
    return engine.score(
        listings,
        mode=mode,
        now=now,
        allow_sponsored=allow_sponsored,
        allow_missing_price=allow_missing_price,
    )


def market_prices(listings: Sequence[Listing], hardware_provider: Any | None) -> MarketPrices | None:
    """:func:`market_prices_steps` in one go."""
    return finish(market_prices_steps(listings, hardware_provider))


def market_prices_steps(
    listings: Sequence[Listing], hardware_provider: Any | None
) -> Steps[MarketPrices | None]:
    """What ads with the same hardware ask, learnt from ``listings`` (the
    active ads); None with too few priced ads with a known CPU. Hardware
    scores come from ``hardware_provider``, as when scoring; that of a CPU
    named only by its family comes from the ads that name theirs."""
    rows = []
    for listing in listings:
        cpu = _lookup_hardware(hardware_provider, "cpu", listing.parsed_specs.cpu.normalized_name)[0]
        rows.append((listing, _listing_effective_eur(listing), cpu))
        yield
    families = FamilyCpus(rows)
    yield
    samples = []
    for listing, price_eur, cpu in rows:
        guess = families.guess(listing, price_eur)
        samples.append(Sample(
            listing, price_eur, cpu if guess is None else guess.whatever_the_price,
            _lookup_hardware(hardware_provider, "gpu", listing.parsed_specs.gpu.normalized_name)[0],
        ))
        yield
    market = yield from MarketPrices.fit_steps(samples)
    return None if market is None else replace(market, families=families)
