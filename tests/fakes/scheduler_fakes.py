"""Shared test doubles for Module 8 (Scheduler / Pipeline Orchestrator).

No network, no real OLX/NanoReview/Telegram, no disk DB unless a test opts
into temporary SQLite via :class:`src.storage.database.Storage`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from src.config import AppConfig
from src.models.domain import CpuSpecs, GpuSpecs, Listing, ParsedSpecs
from src.sources.base import BaseSourceAdapter, FetchResult, RawListing

BAM_TO_EUR = 0.51129  # matches conftest base_config_dict exchange table


def bam_to_eur(amount: float) -> float:
    return round(amount * BAM_TO_EUR, 2)


def make_raw_listing(
    listing_id: str,
    title: str,
    price: float | None,
    *,
    source: str = "olx_ba",
    cpu: str = "Intel Core i5-8350U",
    gpu: str | None = None,
    ram_gb: int = 16,
    storage_gb: int = 512,
    storage_type: str = "SSD",
    condition: str = "used",
    currency_hint: str = "BAM",
) -> RawListing:
    """One raw record shaped exactly like OlxAdapter output."""
    parts = [title]
    if cpu:
        parts.append(cpu)
    if ram_gb:
        parts.append(f"{ram_gb}GB RAM")
    if storage_gb:
        parts.append(f"{storage_gb}GB {storage_type}")
    fields: dict[str, Any] = {
        "title": " ".join(parts),
        "price_text": f"{price} KM" if price is not None else "Po dogovoru",
        "location": "Sarajevo",
        "description": "Solid laptop, well kept.",
        "condition": condition,
        "seller_type": "private",
        "is_sponsored": False,
    }
    if gpu:
        fields["gpu"] = gpu
    return RawListing(
        listing_id=listing_id,
        source=source,
        url=f"https://www.{source}.test/{listing_id}",
        title=fields["title"],
        fields=fields,
        currency_hint=currency_hint,
    )


def make_listing(
    listing_id: str = "L1",
    *,
    source: str = "olx_ba",
    title: str = "Lenovo ThinkPad T480 i5-8350U 16GB 512GB SSD",
    price: float | None = 700.0,
    currency: str = "BAM",
    cpu_name: str | None = "Intel Core i5-8350U",
    gpu_name: str | None = None,
    ram_gb: int | None = 16,
    storage_gb: int | None = 512,
    storage_type: str | None = "SSD",
    condition: str = "used",
    **kw: Any,
) -> Listing:
    """Direct domain Listing builder for storage-level tests."""
    specs = ParsedSpecs(
        cpu=CpuSpecs(raw=cpu_name, normalized_name=cpu_name, brand="Intel"),
        gpu=GpuSpecs(raw=gpu_name, normalized_name=gpu_name),
        ram_gb=ram_gb,
        storage_gb=storage_gb,
        storage_type=storage_type,
    )
    norm = kw.pop("price_normalized", None)
    if norm is None and price is not None:
        if currency == "BAM":
            norm = bam_to_eur(price)
        elif currency == "EUR":
            norm = price
    return Listing(
        listing_id=listing_id,
        source=source,
        title=title,
        url=f"https://example.test/{source}/{listing_id}",
        price=price,
        currency=currency,
        price_normalized=norm,
        condition=condition,
        parsed_specs=specs,
        confidence=kw.pop("confidence", 0.9),
        **kw,
    )


class FakeAdapter(BaseSourceAdapter):
    """Returns canned raw listings; optionally raises or reports block."""

    DEFAULT_MIN_INTERVAL_SECONDS = 0.0

    def __init__(
        self,
        source_config: Any = None,
        *,
        listings: list[RawListing] | None = None,
        raise_on_fetch: Exception | None = None,
        blocked: bool = False,
        errors: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("sleeper", lambda s: None)
        super().__init__(source_config, **kwargs)
        self._listings = listings or []
        self._raise = raise_on_fetch
        self._blocked = blocked
        self._errors = errors or []
        self.fetch_calls = 0

    def get_source_name(self) -> str:
        return self.source_config.name if self.source_config else "fake"

    async def fetch_raw_listings(self, *, query: str | None = None, **kwargs: Any) -> FetchResult:
        self.fetch_calls += 1
        if self._raise is not None:
            raise self._raise
        result = FetchResult(source=self.get_source_name(), errors=list(self._errors))
        result.listings = list(self._listings)
        result.blocked = self._blocked
        result.completed = not (self._blocked or self._errors)
        result.exhausted = result.completed  # the canned list is the whole site
        result.pages_fetched = 1
        return result


class FakeNanoReviewService:
    """Cache-first style service stub with injectable behaviour.

    ``mode``:
      - ``"ok"``    : resolve_* returns score dicts.
      - ``"empty"`` : resolves with ``score=None`` (no data available).
      - ``"boom"``  : raises on every lookup (resilience test).
    """

    def __init__(self, mode: str = "ok", cpu_score: float = 65.0, gpu_score: float = 55.0):
        self.mode = mode
        self.cpu_score = cpu_score
        self.gpu_score = gpu_score
        self.reset_calls = 0
        self.lookup_calls: list[tuple[str, str]] = []

    def reset_run_budget(self) -> None:
        self.reset_calls += 1

    async def resolve_cpu(self, cpu: Any) -> dict[str, Any] | None:
        name = getattr(cpu, "normalized_name", "") or ""
        self.lookup_calls.append(("cpu", name))
        if self.mode == "boom":
            raise RuntimeError("nanoreview down")
        if self.mode == "empty":
            return {"kind": "cpu", "query_name": name, "score": None}
        return {"kind": "cpu", "query_name": name, "score": self.cpu_score}

    async def resolve_gpu(self, gpu: Any) -> dict[str, Any] | None:
        name = getattr(gpu, "normalized_name", "") or ""
        self.lookup_calls.append(("gpu", name))
        if self.mode == "boom":
            raise RuntimeError("nanoreview down")
        if self.mode == "empty":
            return {"kind": "gpu", "query_name": name, "score": None}
        return {"kind": "gpu", "query_name": name, "score": self.gpu_score}


class RaisingScoreProviderFactory:
    """score_provider_factory seam that fails — scheduler must survive."""

    def __call__(self) -> Any:
        raise ConnectionError("provider factory exploded")


class DictStorage:
    """In-memory storage fake covering the full scheduler-facing API."""

    def __init__(self) -> None:
        self.listings: dict[tuple[str, str], dict[str, Any]] = {}
        self.cache: dict[str, tuple[dict[str, Any], str]] = {}
        self.scores: list[Any] = []
        self.run_logs: list[Any] = []
        self.notified: set[str] = set()
        self.upsert_calls = 0

    def upsert_listing(self, listing: Listing) -> str:
        self.upsert_calls += 1
        key = (listing.source, listing.listing_id)
        row = {
            "listing_id": listing.listing_id,
            "source": listing.source,
            "title": listing.title,
            "price_bam": listing.price,
            "currency": listing.currency,
            "price_normalized": listing.price_normalized,
            "total_price_normalized": listing.total_price_normalized,
            "status": listing.status,
            # full domain object so tests can inspect parser output end-to-end
            "listing": listing,
        }
        outcome = "new" if key not in self.listings else "updated"
        self.listings[key] = row
        return outcome

    def get_listing(self, listing_id: str, source: str | None = None) -> dict | None:
        if source is not None:
            return self.listings.get((source, listing_id))
        for (s, lid), row in self.listings.items():
            if lid == listing_id:
                return row
        return None

    def mark_missing_inactive(
        self, seen_ids: Any, source: str | None = None, *, not_seen_since: Any = None
    ) -> int:
        assert not_seen_since is None, "the fake keeps no timestamps"
        seen = {(source, i) for i in seen_ids}
        stale = [k for k in self.listings if k[0] == source and k not in seen]
        for k in stale:
            self.listings[k]["status"] = "inactive"
        return len(stale)

    def cache_get(self, key: str) -> Any:
        return self.cache.get(key)

    def cache_put(self, key: str, kind: str, query: str, payload: dict) -> None:
        self.cache[key] = (payload, "2026-11-03T00:00:00+00:00")

    def save_score(self, result: Any, source: str = "olx_ba") -> None:
        self.scores.append(result)

    def log_run(self, entry: Any) -> None:
        self.run_logs.append(entry)

    def was_notified(
        self, listing_id: str, channel: str | None = None, source: str | None = None
    ) -> bool:
        return listing_id in self.notified

    def log_notification(
        self, listing_id: str, profile_name: str, channel: str,
        score: float, price: float | None, reason: str = "new", source: str | None = None,
    ) -> None:
        self.notified.add(listing_id)


class RecordingNotifier:
    """Sync notifier recording dispatched candidates."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    def notify(self, candidate: Any) -> None:
        self.sent.append(candidate)

    @property
    def calls(self) -> int:
        return len(self.sent)


class FailingNotifier:
    def notify(self, candidate: Any) -> None:
        raise RuntimeError("telegram offline")


class AsyncNotifier:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def notify(self, candidate: Any) -> None:
        await asyncio.sleep(0)
        self.sent.append(candidate)


def build_config(base: dict, *, sources: list[dict] | None = None) -> AppConfig:
    """Materialize an AppConfig from the conftest base dict."""
    data = dict(base)
    if sources is not None:
        data["sources"] = sources
    return AppConfig.model_validate(data)
