"""The deals catalog: faceted filters with live counts over scored listings.

The score, profile and sort order are applied in SQL by
:func:`src.web.deal_queries.fetch_deals`; the facets (price, RAM, storage,
graphics, condition, age, confidence, text) are applied here, in Python, over the
active listings. Each facet's counts are taken with every *other* facet
applied, so a count says how many results ticking that option would give.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from src.web.deal_queries import fetch_deals

__all__ = ["CatalogQuery", "build_catalog", "graphics_kind", "ram_bucket", "storage_bucket"]

RAM_BUCKETS: list[tuple[str, str]] = [
    ("le8", "8 GB or less"),
    ("12-16", "12–16 GB"),
    ("24-32", "24–32 GB"),
    ("gt32", "More than 32 GB"),
    ("unknown", "Not stated"),
]
#: Drive sizes as ads give them: 256, 512 and 1 TB (1000 or 1024 GB) are most.
STORAGE_BUCKETS: list[tuple[str, str]] = [
    ("lt512", "Less than 512 GB"),
    ("512", "About 512 GB"),
    ("1tb", "About 1 TB"),
    ("gt1tb", "More than 1 TB"),
    ("unknown", "Not stated"),
]
GRAPHICS: list[tuple[str, str]] = [
    ("dedicated", "Dedicated GPU"),
    ("integrated", "Integrated"),
    ("unknown", "Not stated"),
]
CONDITIONS: list[tuple[str, str]] = [
    ("new", "New"),
    ("used", "Used"),
    ("refurbished", "Refurbished"),
    ("damaged", "Damaged"),
    ("unknown", "Not stated"),
]
AGES: list[tuple[str, str]] = [("", "Any time"), ("1", "Last 24 hours"), ("3", "Last 3 days"), ("7", "Last 7 days")]


def ram_bucket(gb: Any) -> str:
    if not isinstance(gb, (int, float)) or gb <= 0:
        return "unknown"
    if gb <= 8:
        return "le8"
    if gb <= 16:
        return "12-16"
    if gb <= 32:
        return "24-32"
    return "gt32"


def storage_bucket(gb: Any) -> str:
    """The size group of a drive: 500 GB counts as about 512, 1000 as about 1 TB."""
    if not isinstance(gb, (int, float)) or gb <= 0:
        return "unknown"
    if gb < 450:
        return "lt512"
    if gb <= 720:
        return "512"
    if gb <= 1440:
        return "1tb"
    return "gt1tb"


def graphics_kind(specs: dict[str, Any]) -> str:
    gpu = specs.get("gpu") or {}
    if gpu.get("gpu_type") == "dedicated" or gpu.get("is_dedicated"):
        return "dedicated"
    if gpu.get("gpu_type") == "integrated" or gpu.get("from_cpu"):
        return "integrated"
    return "unknown"


def _number(value: Any) -> float | None:
    try:
        return float(value) if str(value).strip() != "" else None
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class CatalogQuery:
    """Everything the deals page can be asked for, already validated."""

    sort_by: str = "score"
    order: str = "desc"
    profile_name: str | None = None
    min_score: float | None = None
    price_min: float | None = None
    price_max: float | None = None
    ram: frozenset[str] = field(default_factory=frozenset)
    storage: frozenset[str] = field(default_factory=frozenset)
    graphics: frozenset[str] = field(default_factory=frozenset)
    condition: frozenset[str] = field(default_factory=frozenset)
    max_age_days: int | None = None
    confident_only: bool = False
    text: str = ""
    limit: int = 100

    @classmethod
    def from_params(cls, params: Iterable[tuple[str, str]], **fixed: Any) -> "CatalogQuery":
        """Read the query string; unknown or malformed values are ignored."""
        multi: dict[str, list[str]] = {}
        for key, value in params:
            multi.setdefault(key, []).append(value)

        def one(key: str) -> str:
            return (multi.get(key) or [""])[-1].strip()

        def chosen(key: str, allowed: list[tuple[str, str]]) -> frozenset[str]:
            keys = {k for k, _ in allowed}
            return frozenset(v for v in multi.get(key, []) if v in keys)

        age = one("age")
        return cls(
            profile_name=one("profile_name") or None,
            min_score=_number(one("min_score")),
            price_min=_number(one("price_min")),
            price_max=_number(one("price_max")),
            ram=chosen("ram", RAM_BUCKETS),
            storage=chosen("storage", STORAGE_BUCKETS),
            graphics=chosen("graphics", GRAPHICS),
            condition=chosen("condition", CONDITIONS),
            max_age_days=int(age) if age in {k for k, _ in AGES if k} else None,
            confident_only=one("confident") in ("1", "on", "true"),
            text=one("q")[:80],
            **fixed,
        )

    @property
    def active_filters(self) -> int:
        """How many facets narrow the results (for the mobile Filters button)."""
        return sum(
            bool(x)
            for x in (
                self.profile_name, self.min_score is not None,
                self.price_min is not None or self.price_max is not None,
                self.ram, self.storage, self.graphics, self.condition, self.max_age_days,
                self.confident_only, self.text,
            )
        )


Predicate = Callable[[dict[str, Any]], bool]


def _predicates(q: CatalogQuery, full_trust: float, now: datetime) -> dict[str, Predicate]:
    """One test per facet; a facet that is not set lets everything through."""
    preds: dict[str, Predicate] = {}
    if q.price_min is not None or q.price_max is not None:
        lo = q.price_min if q.price_min is not None else float("-inf")
        hi = q.price_max if q.price_max is not None else float("inf")
        preds["price"] = lambda d: d.get("price_bam") is not None and lo <= d["price_bam"] <= hi
    if q.ram:
        preds["ram"] = lambda d: ram_bucket(d.get("ram_gb")) in q.ram
    if q.storage:
        preds["storage"] = lambda d: storage_bucket(d["specs"].get("storage_gb")) in q.storage
    if q.graphics:
        preds["graphics"] = lambda d: graphics_kind(d["specs"]) in q.graphics
    if q.condition:
        preds["condition"] = lambda d: (d.get("condition") or "unknown") in q.condition
    if q.max_age_days:
        since = (now - timedelta(days=q.max_age_days)).isoformat()
        preds["age"] = lambda d: str(d.get("posted_at") or d.get("first_seen_at") or "") >= since
    if q.confident_only:
        preds["confident"] = lambda d: (d.get("confidence") or 0) >= full_trust
    if q.text:
        needle = q.text.lower()
        preds["text"] = lambda d: any(
            needle in str(d.get(k) or "").lower() for k in ("title", "cpu_name", "gpu_name")
        )
    return preds


def _passes(d: dict[str, Any], preds: dict[str, Predicate], skip: str | None = None) -> bool:
    return all(test(d) for name, test in preds.items() if name != skip)


def _options(
    rows: list[dict[str, Any]],
    preds: dict[str, Predicate],
    facet: str,
    choices: list[tuple[str, str]],
    key: Callable[[dict[str, Any]], str],
    selected: frozenset[str],
) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for d in rows:
        if _passes(d, preds, skip=facet):
            k = key(d)
            counts[k] = counts.get(k, 0) + 1
    return [
        {"value": v, "label": label, "count": counts.get(v, 0), "checked": v in selected}
        for v, label in choices
        if counts.get(v, 0) or v in selected or v not in ("unknown", "damaged", "refurbished")
    ]


def build_catalog(
    storage: Any, q: CatalogQuery, *, full_trust: float = 0.6, now: datetime | None = None
) -> dict[str, Any]:
    """Filtered, sorted deals plus the facet counts the sidebar shows."""
    now = now or datetime.now(timezone.utc)
    rows = fetch_deals(
        storage,
        sort_by=q.sort_by,
        order=q.order,
        profile_name=q.profile_name,
        min_score=q.min_score,
        limit=None,
    )
    preds = _predicates(q, full_trust, now)
    results = [d for d in rows if _passes(d, preds)]

    hidden_by_confidence = sum(
        1 for d in rows
        if _passes(d, preds, skip="confident") and (d.get("confidence") or 0) < full_trust
    )
    prices = [d["price_bam"] for d in rows if d.get("price_bam") is not None]
    return {
        "deals": results[: q.limit],
        "total": len(results),
        "scanned": len(rows),
        "low_confidence": hidden_by_confidence,
        "price_bounds": (min(prices), max(prices)) if prices else None,
        "facets": {
            "ram": _options(rows, preds, "ram", RAM_BUCKETS, lambda d: ram_bucket(d.get("ram_gb")), q.ram),
            "storage": _options(
                rows, preds, "storage", STORAGE_BUCKETS, lambda d: storage_bucket(d["specs"].get("storage_gb")),
                q.storage,
            ),
            "graphics": _options(rows, preds, "graphics", GRAPHICS, lambda d: graphics_kind(d["specs"]), q.graphics),
            "condition": _options(
                rows, preds, "condition", CONDITIONS, lambda d: d.get("condition") or "unknown", q.condition
            ),
        },
    }
