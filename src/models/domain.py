"""Domain models shared across the pipeline (PRD §7, §11, §23).

Pure data containers — no business logic. The Parser produces ``Listing``,
the Scoring Engine consumes/produces ``ScoreResult`` / ``FilterOutcome``, and
Storage persists snapshots of all three plus price history.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

#: Normalized condition vocabulary (PRD §7 "Condition").
Condition = Literal["new", "used", "refurbished", "damaged", "unknown"]

#: How a listing was obtained (PRD §6.5 fallback modes).
SourceKind = Literal["olx_html", "olx_api", "rss", "manual_import"]

#: Listing lifecycle (PRD §8 "status"). ``expired`` covers sold/removed ads
#: that were not seen in a completed fetch cycle (PRD §13.4).
ListingStatus = Literal["active", "price_changed", "sold", "expired", "unknown"]

class PriceObservation(BaseModel):
    """One ``price_history`` entry of PRD §8: ``{"price": 550, "seen_at": ...}``."""

    model_config = ConfigDict(frozen=True)

    price: float
    seen_at: datetime


# --------------------------------------------------------------------------- #
# Parsed hardware specs — nested structure as PRD §8 "parsed_specs".
# Pure data containers: all recognition /
# dedicated-GPU heuristics live in the Spec Normalizer / Scoring Engine,
# never here.
# --------------------------------------------------------------------------- #


class CpuSpecs(BaseModel):
    """CPU block of PRD §8 ``parsed_specs.cpu``."""

    model_config = ConfigDict(frozen=True)

    raw: str | None = None                       # text exactly as found
    normalized_name: str | None = None           # e.g. "Intel Core i5-8350U"
    brand: str | None = None                     # "Intel" | "AMD" | "Apple" | ...
    family: str | None = None                    # "Core i5" | "Ryzen 5" | ...
    generation: int | None = None
    model: str | None = None                     # "8350U" | "5500U" | ...
    #: The ad did not name this CPU: it was taken from other ads for the same
    #: laptop, as this says ("2 other ads for the HP B9YX6ET").
    inferred_from: str | None = None
    #: Taken from ads for the same configuration (an exact code), not only
    #: the same model line.
    inferred_exact: bool = False


class GpuSpecs(BaseModel):
    """GPU block of PRD §8 ``parsed_specs.gpu``."""

    model_config = ConfigDict(frozen=True)

    raw: str | None = None
    normalized_name: str | None = None           # e.g. "NVIDIA GeForce RTX 3050 Laptop"
    brand: str | None = None                     # "NVIDIA" | "AMD" | "Intel" | ...
    gpu_type: Literal["integrated", "dedicated", "unknown"] = "unknown"
    vram_gb: int | None = Field(default=None, ge=0)
    is_dedicated: bool | None = None             # filled by the Spec Normalizer (§9)
    #: The ad did not name the GPU: this is the graphics built into its CPU.
    from_cpu: bool = False
    #: The ad did not name this GPU: it was taken from other ads for the same
    #: configuration, as this says.
    inferred_from: str | None = None


class CatalogCheck(BaseModel):
    """How the ad compares with the maker's specs for its laptop
    (:mod:`src.services.catalog_check`)."""

    model_config = ConfigDict(frozen=True)

    #: Whose specs, for which laptop: "HP's parts list for the HP B9YX4ET".
    source: str
    #: The parts those specs state: "cpu", "gpu", "ram", "storage", "screen".
    checked: list[str] = Field(default_factory=list)
    #: Of those, the parts the ad leaves out (or in part), completed from the specs.
    taken: list[str] = Field(default_factory=list)
    #: Of those, the memory or storage the ad says is bigger than the specs
    #: give: an upgrade, so the ad's counts, at a little confidence. Part ->
    #: (what the ad says, what the specs say).
    upgraded: dict[str, tuple[str, str]] = Field(default_factory=dict)
    #: Of those, the parts the ad names differently otherwise: part -> (what
    #: the ad says, what the specs say).
    disagreed: dict[str, tuple[str, str]] = Field(default_factory=dict)
    #: What else the specs say, for people to read: battery, screen, build, weight.
    facts: dict[str, str] = Field(default_factory=dict)


class ScreenSpecs(BaseModel):
    """What the maker's specs or the ad say about the screen, besides its size.
    A part neither states is None."""

    model_config = ConfigDict(frozen=True)

    width_px: int | None = None
    height_px: int | None = None
    panel: Literal["OLED", "mini-LED", "IPS", "VA", "TN"] | None = None
    refresh_hz: int | None = None
    nits: int | None = None
    #: Colour gamut as a share of DCI-P3: NTSC is about the same, 100% sRGB about 74%.
    gamut_p3_pct: int | None = None

    def merged_over(self, other: "ScreenSpecs | None") -> "ScreenSpecs":
        """These parts, with ``other``'s where these say nothing."""
        if other is None:
            return self
        return ScreenSpecs(**{
            name: other_value if value is None else value
            for name, value, other_value in (
                (n, getattr(self, n), getattr(other, n)) for n in type(self).model_fields
            )
        })


class ParsedSpecs(BaseModel):
    """PRD §8 ``parsed_specs`` container (cpu/gpu blocks + scalar fields)."""

    model_config = ConfigDict(frozen=True)

    cpu: CpuSpecs = Field(default_factory=CpuSpecs)
    gpu: GpuSpecs = Field(default_factory=GpuSpecs)
    ram_gb: int | None = None
    ram_type: str | None = None                  # "DDR4", "DDR5", "LPDDR5X", ...
    ram_speed_mts: int | None = None             # e.g. 3200 (MHz / MT/s as advertised)
    storage_gb: int | None = None
    storage_type: Literal["SSD", "HDD", "hybrid", "unknown"] | None = None
    screen_size_inches: float | None = None
    #: Resolution, panel, refresh rate, brightness and colour gamut, as far as known.
    screen: ScreenSpecs | None = None
    #: The battery's capacity when new, in watt-hours.
    battery_wh: float | None = None
    battery_health: str | None = None
    operating_system: str | None = None
    #: The ad checked against the maker's specs for its laptop, when they are known.
    catalog: CatalogCheck | None = None


class RawListing(BaseModel):
    """Unparsed listing exactly as returned by a marketplace source adapter (PRD §6.1).

    The Adapter fills this; the Parser reads it. Keeping it separate means the
    raw payload can be persisted for debugging/layout-change detection without
    polluting the normalized model.

    Multi-source: ``marketplace`` is the configured source id ("olx_ba",
    "ekupi_ba", "laptopi_ba", "ebay_com") and travels with every raw record so
    downstream stages stamp :attr:`Listing.source` consistently. ``fetch_context``
    carries site-specific extras (shipping info, import duties, seller country)
    that international adapters surface for the Parser.
    """

    model_config = ConfigDict(frozen=True)

    listing_id: str
    title: str
    price_text: str | None = None          # e.g. "900 KM", "Po dogovoru", "$450"
    currency_hint: str | None = None       # native ISO code if known ("BAM"/"EUR"/"USD")
    location: str | None = None
    posted_text: str | None = None       # human text like "Danas u 14:32"
    url: str | None = None
    description: str | None = None
    structured_params: dict[str, str] = Field(default_factory=dict)
    is_sponsored: bool = False
    seller_name: str | None = None
    seller_type: Literal["private", "business", "unknown"] = "unknown"
    images: list[str] = Field(default_factory=list)
    fetched_at: datetime
    source: SourceKind = "olx_html"        # acquisition method (§6.5 fallback modes)
    marketplace: str = "olx_ba"            # configured source id (multi-source key)
    fetch_context: dict[str, Any] = Field(default_factory=dict)


class Listing(BaseModel):
    """Normalized laptop listing — PRD §8 Listing Data Model.

    Field names and nesting mirror the §8 JSON example:
    ``price``/``currency``/``negotiable``, ``category``, ``status``,
    ``seller_rating``, ``images_count``, ``description``, ``raw_attributes``,
    ``parsed_specs`` (nested :class:`ParsedSpecs`), ``price_history``,
    ``first_seen_at`` / ``last_seen_at``. Fields of older saved listings that
    are gone (``nanoreview_comparison``) are ignored on load.

    Multi-source additions (architecture pivot): every listing carries its
    marketplace ``source`` id ("olx_ba", "ekupi_ba", "laptopi_ba", "ebay_com").
    The storage unique key is the composite ``(source, listing_id)`` because
    ids collide across marketplaces. International purchases (eBay) add
    shipping/customs components normalized to EUR so the Scoring Engine can
    compare deals across sites on one money scale (``total_price_normalized``).

    Pure data container — no heuristics. Recognition of dedicated GPUs,
    family fallbacks, etc. belongs to the Spec Normalizer / Scoring Engine.
    ``confidence`` (0..1) reflects how complete/clean the parsed data is; the
    Scoring Engine uses it to discount scores for uncertain listings (§11.7).
    """

    model_config = ConfigDict(frozen=True)

    # Identity & location (PRD §8)
    listing_id: str
    source: str = "olx_ba"                     # marketplace id (composite key part)
    title: str
    url: str | None = None
    category: str = "laptops"
    location: str | None = None
    posted_at: datetime | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    status: ListingStatus = "active"

    # Price (PRD §8 "price", "currency", "negotiable")
    price: float | None = None                 # amount in native ``currency``
    currency: str = "BAM"                      # ISO-4217 (BAM/EUR/USD/GBP/...)
    negotiable: bool = False
    price_raw_text: str | None = None          # e.g. "900 KM", "Po dogovoru"

    # Multi-source / international normalization (EUR reference scale)
    price_normalized: float | None = Field(default=None, ge=0.0)         # EUR
    shipping_cost: float | None = Field(default=None, ge=0.0)           # native
    shipping_cost_normalized: float | None = Field(default=None, ge=0.0) # EUR
    estimated_customs_tax: float | None = Field(default=None, ge=0.0)    # EUR
    total_price_normalized: float | None = Field(   # EUR: price+shipping+customs
        default=None, ge=0.0                        # <-- Scoring Engine input
    )
    ships_to_target_country: bool | None = None     # ships to BA (config target)

    # Condition & specs (PRD §8 "condition", "parsed_specs")
    condition: Condition = "unknown"
    parsed_specs: ParsedSpecs = Field(default_factory=ParsedSpecs)

    # Seller & media (PRD §8 "seller_*", "images_count", "description")
    seller_name: str | None = None
    seller_type: Literal["private", "business", "unknown"] = "unknown"
    seller_rating: float | None = None
    images_count: int | None = Field(default=None, ge=0)
    description: str | None = None

    # Raw source attributes preserved verbatim (PRD §8 "raw_attributes")
    raw_attributes: dict[str, str] = Field(default_factory=dict)

    price_history: list[PriceObservation] = Field(default_factory=list)

    # Context flags (PRD §6.2 edge cases)
    is_sponsored: bool = False
    is_accessory_or_parts: bool = False

    # Provenance & quality (not in §8 JSON; internal pipeline metadata)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    missing_fields: list[str] = Field(default_factory=list)
    parse_warnings: list[str] = Field(default_factory=list)
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @property
    def price_bam(self) -> float | None:
        """Native price when the source currency is BAM (storage column alias)."""
        return self.price if self.currency == "BAM" else None

    @property
    def effective_price_eur(self) -> float | None:
        """Best single EUR figure for cross-source scoring.

        Prefers ``total_price_normalized`` (price+shipping+customs); falls back
        to ``price_normalized``, then a native BAM price (1 KM ≈ 0.5113 EUR is
        applied upstream by the adapter, never here — this is pure lookup).
        """
        if self.total_price_normalized is not None:
            return self.total_price_normalized
        return self.price_normalized

    @property
    def price_is_negotiable(self) -> bool:
        """Alias for ``negotiable`` kept for the storage layer."""
        return self.negotiable


class FilterOutcome(BaseModel):
    """Result of one profile's hard-filter pass over a listing (PRD §11.1)."""

    model_config = ConfigDict(frozen=True)

    profile_name: str
    passed: bool
    failures: list[str] = Field(default_factory=list)


class ComponentScore(BaseModel):
    """One weighted component of a deal score (PRD §11.2)."""

    model_config = ConfigDict(frozen=True)

    key: str                       # e.g. "price_value"
    weight_pct: float              # normalized weight (sums to 100 per result)
    value: float                   # raw 0..100 sub-score before weighting
    evidence: str                  # human-readable justification (PRD §12.1)


class ScoreResult(BaseModel):
    """Full scoring outcome for a (listing, profile) pair (PRD §11, §12)."""

    model_config = ConfigDict(frozen=True)

    listing_id: str
    profile_name: str
    final_score: float = Field(ge=0.0, le=100.0)
    components: list[ComponentScore] = Field(default_factory=list)
    filter_outcome: FilterOutcome
    cpu_score: float | None = None
    gpu_score: float | None = None
    performance_score: float | None = None      # CPU and GPU combined (PRD §10.3)
    #: Least exact origin of the hardware scores: a model the benchmark table
    #: lists, an estimate from its family, or none.
    hardware_data_source: Literal["offline_table", "heuristic", "none"] = "none"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    explanation: str = ""
    scored_at: datetime


class PricePoint(BaseModel):
    """A single observed price for a listing (PRD §13 price history)."""

    model_config = ConfigDict(frozen=True)

    listing_id: str
    price_bam: float
    observed_at: datetime


class AdDetails(BaseModel):
    """What an ad's own page adds to its search result: the full description
    and the seller's characteristics ("karakteristike")."""

    model_config = ConfigDict(frozen=True)

    source: str
    listing_id: str
    #: Characteristic name -> value as the page shows it ("Model procesora": "Intel Core 5-120U").
    attributes: dict[str, str] = Field(default_factory=dict)
    #: Plain text, markup removed.
    description: str | None = None
    fetched_at: datetime
    #: False when the page no longer exists (the ad was removed).
    found: bool = True


class RunLogEntry(BaseModel):
    """Summary of one scheduler run (PRD §18 run logs)."""

    model_config = ConfigDict(frozen=True)

    started_at: datetime
    finished_at: datetime | None = None
    status: Literal["running", "success", "partial", "failed", "blocked", "interrupted"] = "running"
    listings_fetched: int = 0
    listings_new: int = 0
    price_changes: int = 0
    deals_above_threshold: int = 0
    notifications_sent: int = 0
    errors: list[str] = Field(default_factory=list)
