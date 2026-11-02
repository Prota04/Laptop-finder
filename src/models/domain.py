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
    """Normalized laptop listing (PRD §7 data fields the tracker should capture).

    ``confidence`` (0..1) reflects how complete/clean the parsed data is; the
    Scoring Engine uses it to discount scores for uncertain listings (§12.2).
    """

    model_config = ConfigDict(frozen=True)

    listing_id: str
    title: str
    url: str | None = None
    location: str | None = None
    posted_at: datetime | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None

    # Price
    price_bam: float | None = None
    price_is_negotiable: bool = False
    price_raw_text: str | None = None

    # Hardware specs (normalized where possible)
    cpu_model: str | None = None
    gpu_model: str | None = None
    ram_gb: int | None = None
    storage_gb: int | None = None
    storage_type: Literal["SSD", "HDD", "hybrid", "unknown"] | None = None
    screen_inches: float | None = None
    battery_condition: str | None = None
    condition: Condition = "unknown"
    os: str | None = None

    # Context flags (PRD §6.2 edge cases)
    is_sponsored: bool = False
    is_accessory_or_parts: bool = False
    seller_type: Literal["private", "business", "unknown"] = "unknown"
    seller_name: str | None = None

    # Provenance & quality
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    missing_fields: list[str] = Field(default_factory=list)
    parse_warnings: list[str] = Field(default_factory=list)
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    def has_dedicated_gpu(self) -> bool:
        """True if GPU string looks like a discrete part (not integrated).

        Deliberately conservative: unknown → False *with* the caller checking
        ``gpu_model is not None`` if it needs to distinguish "none" from "mystery".
        """
        if not self.gpu_model:
            return False
        g = self.gpu_model.lower()
        integrated_markers = ("intel hd", "intel UHD", "uhd graphics", "vega", "iris")
        if any(m.lower() in g for m in integrated_markers):
            return False
        return ("geforce" in g or "rtx" in g or "gtx" in g
                or "radeon rx" in g or "quadro" in g or "arc a" in g)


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
