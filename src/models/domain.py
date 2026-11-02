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

#: NanoReview comparison resolution state (PRD §8 "nanoreview_comparison.confidence").
ComparisonConfidence = Literal["pending", "high", "medium", "low", "unavailable"]


class PriceObservation(BaseModel):
    """One ``price_history`` entry of PRD §8: ``{"price": 550, "seen_at": ...}``."""

    model_config = ConfigDict(frozen=True)

    price: float
    seen_at: datetime


# --------------------------------------------------------------------------- #
# Parsed hardware specs — nested structure exactly as PRD §8 "parsed_specs"
# and "nanoreview_comparison". Pure data containers: all recognition /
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
    nanoreview_score: float | None = None
    nanoreview_source_url: str | None = None


class GpuSpecs(BaseModel):
    """GPU block of PRD §8 ``parsed_specs.gpu``."""

    model_config = ConfigDict(frozen=True)

    raw: str | None = None
    normalized_name: str | None = None           # e.g. "NVIDIA GeForce RTX 3050 Laptop"
    nanoreview_score: float | None = None
    nanoreview_source_url: str | None = None


class ParsedSpecs(BaseModel):
    """PRD §8 ``parsed_specs`` container (cpu/gpu blocks + scalar fields)."""

    model_config = ConfigDict(frozen=True)

    cpu: CpuSpecs = Field(default_factory=CpuSpecs)
    gpu: GpuSpecs = Field(default_factory=GpuSpecs)
    ram_gb: int | None = None
    storage_gb: int | None = None
    storage_type: Literal["SSD", "HDD", "hybrid", "unknown"] | None = None
    screen_size_inches: float | None = None
    battery_health: str | None = None
    operating_system: str | None = None


class NanoReviewComparison(BaseModel):
    """PRD §8 ``nanoreview_comparison`` block (filled by the Scoring Engine)."""

    model_config = ConfigDict(frozen=True)

    cpu_score: float | None = None
    gpu_score: float | None = None
    combined_performance_score: float | None = None
    confidence: ComparisonConfidence = "pending"


class RawListing(BaseModel):
    """Unparsed listing exactly as returned by an OLX source adapter (PRD §6.1).

    The Adapter fills this; the Parser reads it. Keeping it separate means the
    raw payload can be persisted for debugging/layout-change detection without
    polluting the normalized model.
    """

    model_config = ConfigDict(frozen=True)

    listing_id: str
    title: str
    price_text: str | None = None          # e.g. "900 KM", "Po dogovoru"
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
    source: SourceKind = "olx_html"


class Listing(BaseModel):
    """Normalized laptop listing — PRD §8 Listing Data Model.

    Field names and nesting mirror the §8 JSON example exactly:
    ``price``/``currency``/``negotiable``, ``category``, ``status``,
    ``seller_rating``, ``images_count``, ``description``, ``raw_attributes``,
    ``parsed_specs`` (nested :class:`ParsedSpecs`), ``nanoreview_comparison``
    (:class:`NanoReviewComparison`), ``price_history``, ``first_seen_at`` /
    ``last_seen_at``.

    Pure data container — no heuristics. Recognition of dedicated GPUs,
    family fallbacks, etc. belongs to the Spec Normalizer / Scoring Engine.
    ``confidence`` (0..1) reflects how complete/clean the parsed data is; the
    Scoring Engine uses it to discount scores for uncertain listings (§11.7).
    """

    model_config = ConfigDict(frozen=True)

    # Identity & location (PRD §8)
    listing_id: str
    title: str
    url: str | None = None
    category: str = "laptops"
    location: str | None = None
    posted_at: datetime | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    status: ListingStatus = "active"

    # Price (PRD §8 "price", "currency", "negotiable")
    price: float | None = None                 # amount in ``currency``
    currency: str = "BAM"                      # ISO-4217; OLX.ba ads are BAM
    negotiable: bool = False
    price_raw_text: str | None = None          # e.g. "900 KM", "Po dogovoru"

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

    # Benchmark comparison filled by the Scoring Engine (PRD §8)
    nanoreview_comparison: NanoReviewComparison = Field(
        default_factory=NanoReviewComparison
    )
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
        """Alias for ``price`` kept for the storage layer's column name."""
        return self.price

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
    nanoreview_cpu_score: float | None = None
    nanoreview_gpu_score: float | None = None
    hardware_data_source: Literal["nanoreview", "cache", "offline_table", "heuristic", "none"] = "none"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    explanation: str = ""
    scored_at: datetime


class PricePoint(BaseModel):
    """A single observed price for a listing (PRD §13 price history)."""

    model_config = ConfigDict(frozen=True)

    listing_id: str
    price_bam: float
    observed_at: datetime


class RunLogEntry(BaseModel):
    """Summary of one scheduler run (PRD §18 run logs)."""

    model_config = ConfigDict(frozen=True)

    started_at: datetime
    finished_at: datetime | None = None
    status: Literal["running", "success", "partial", "failed", "blocked"] = "running"
    listings_fetched: int = 0
    listings_new: int = 0
    price_changes: int = 0
    deals_above_threshold: int = 0
    notifications_sent: int = 0
    errors: list[str] = Field(default_factory=list)
