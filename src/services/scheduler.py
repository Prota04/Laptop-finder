"""Pipeline Scheduler / orchestrator (PRD §21.7, §4, §13, §18).

Runs **one full deal-checking cycle** end to end:

    load profiles -> fetch (enabled sources) -> parse -> store (new/price-drop
    detection) -> NanoReview cache-first warm-up -> score per active profile
    -> save score history -> build notification candidates -> notify (unless
    dry-run) -> log run summary -> return RunResult

Design rules
------------
* **Dependency injection.** Storage, adapters (``adapter_factory``), the
  NanoReview service and a notifier are all injected; unit tests use fakes
  or temporary SQLite and never touch the network.
* **Fault isolation.** A failing source, parse batch, NanoReview lookup or
  notifier is recorded in ``RunResult.errors``/``warnings`` and never aborts
  the whole run (PRD §18).
* **No blocking loop here.** ``run_once`` is a single coroutine; the optional
  :func:`start_loop` is a thin APScheduler wrapper (untested by design).
* **Concurrency safety.** Overlapping ``run_once`` calls return an
  immediately-aborted ``RunResult`` (``status="skipped"``) rather than
  corrupting storage.

Integration notes (kept minimal on purpose)
-------------------------------------------
* Identity is the composite ``(source, listing_id)`` key from Module 2.
* Price-drop detection prefers normalized EUR prices; raw native prices are
  compared only when both observations share the same currency (safe rule).
* Scoring runs through a **cache-only** provider backed by the storage
  hardware-score cache (keys follow ``NanoReviewService.cache_key``,
  payloads are ``HardwareScore`` dicts on the internal 0-100 scale). The
  scheduler itself never performs live NanoReview HTTP; an injected real
  service gets its per-run budget reset and warms that same cache before
  scoring. If it degrades, scoring continues with reduced confidence.
* Notification channels belong to Module 9 (notifier scaffold untouched);
  this module only builds candidates and hands each to the injected
  notifier (sync or async method, awaited transparently).
* Profile mode/use-case fields do not exist in config yet, so ``best_value``
  is the safe default; override via ``profile_modes``.
* Gap reported: cross-run notification dedupe uses the storage
  ``was_notified``/``log_notification`` history, but that table keys only on
  ``listing_id`` - no event-type awareness - so a price-drop after a prior
  new-deal alert for the same id may be suppressed. In-run dedupe is exact.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Mapping, Sequence

from ..config import AppConfig, SearchProfile, SourceConfig, load_config
from ..models.domain import CpuSpecs, GpuSpecs, Listing, RunLogEntry, ScoreResult
from ..sources.base import BaseSourceAdapter, FetchResult
from ..sources.olx_adapter import OlxAdapter
from .listing_parser import ListingParser, ParseError, ParseResult
from .scoring_engine import (
    DEFAULT_WEIGHTS,
    ExcludedListing,
    ScoredListing,
    ScoringResult,
    score_listings,
)

log = logging.getLogger(__name__)

__all__ = [
    "ADAPTER_REGISTRY",
    "NotificationCandidate",
    "PipelineScheduler",
    "ProfileScores",
    "RunResult",
    "make_default_adapter_factory",
    "run_pipeline_once",
    "start_loop",
]

#: adapter_type -> concrete adapter class (task spec item 3)
ADAPTER_REGISTRY: dict[str, type[BaseSourceAdapter]] = {"olx": OlxAdapter}

DEFAULT_NOTIFY_THRESHOLD = 75.0
DEFAULT_PRICE_DROP_MIN_PERCENT = 5.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #


@dataclass
class NotificationCandidate:
    """One deal worth telling the user about (task spec item 9)."""

    event_type: Literal["new_deal", "price_drop"]
    profile_name: str
    listing: Listing
    scored_listing: ScoredListing | None
    final_score: float
    reason_summary: str

    def describe(self) -> str:
        price = self.listing.effective_price_eur
        price_txt = f"{price:.0f} EUR" if price is not None else "price N/A"
        return (
            f"[{self.event_type}] '{self.listing.title}' ({self.listing.source}"
            f":{self.listing.listing_id}) - {price_txt}, score "
            f"{self.final_score:.1f} for profile '{self.profile_name}': "
            f"{self.reason_summary}"
        )


@dataclass
class ProfileScores:
    """Scoring outcome of one profile within a run."""

    profile_name: str
    mode: str
    scored: list[ScoredListing] = field(default_factory=list)
    excluded: list[ExcludedListing] = field(default_factory=list)


@dataclass
class RunResult:
    """Structured summary of one pipeline run (task spec item 10)."""

    run_id: str
    started_at: datetime
    finished_at: datetime | None = None
    dry_run: bool = False
    status: Literal["success", "partial", "failed", "skipped"] = "success"
    enabled_sources: list[str] = field(default_factory=list)
    skipped_sources: list[str] = field(default_factory=list)
    failed_sources: list[str] = field(default_factory=list)
    raw_listings_fetched: int = 0
    parsed_listings: int = 0
    skipped_parse_errors: int = 0
    parse_errors: list[ParseError] = field(default_factory=list)
    new_listings: int = 0
    price_drops: int = 0
    updated_listings: int = 0
    unchanged_listings: int = 0
    inactive_marked: int = 0
    profiles_executed: list[str] = field(default_factory=list)
    profile_results: list[ProfileScores] = field(default_factory=list)
    scored_count: int = 0
    excluded_count: int = 0
    notification_candidates: list[NotificationCandidate] = field(default_factory=list)
    notifications_sent: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def duration_seconds(self) -> float | None:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()


# --------------------------------------------------------------------------- #
# Adapter factory
# --------------------------------------------------------------------------- #


def make_default_adapter_factory(
    registry: Mapping[str, type[BaseSourceAdapter]] | None = None,
    *,
    client_kwargs_fn: Callable[[SourceConfig], dict[str, Any]] | None = None,
) -> Callable[[SourceConfig], BaseSourceAdapter]:
    """Build ``SourceConfig -> adapter`` from ``registry`` (default: OLX only).

    ``client_kwargs_fn`` lets callers inject test transports (e.g. an
    ``httpx.AsyncClient`` over a MockTransport) per source; production code
    leaves it as ``None``.
    """
    table = dict(registry if registry is not None else ADAPTER_REGISTRY)

    def factory(source_config: SourceConfig) -> BaseSourceAdapter:
        cls = table.get(source_config.adapter_type)
        if cls is None:
            raise LookupError(f"unknown adapter_type '{source_config.adapter_type}'")
        kwargs = dict(client_kwargs_fn(source_config)) if client_kwargs_fn else {}
        return cls(source_config, **kwargs)

    return factory


# --------------------------------------------------------------------------- #
# Cache-only NanoReview provider for the scoring engine
# --------------------------------------------------------------------------- #


class _CacheScoreProvider:
    """Reads hardware scores exclusively from the storage score cache.

    Keys follow :meth:`NanoReviewService.cache_key` (``cpu::name`` /
    ``gpu::name``); payloads are ``HardwareScore.model_dump(mode="json")``
    dicts whose ``score`` sits on our internal 0-100 scale. Never does
    network I/O, never raises to the caller - misses read as ``None`` and
    the scoring engine redistributes weight accordingly.
    """

    def __init__(self, store: Any) -> None:
        self._store = store
        self.hits = 0
        self.misses = 0

    def get_cpu_score(self, name: str) -> float | None:
        return self._lookup("cpu", name)

    def get_gpu_score(self, name: str) -> float | None:
        return self._lookup("gpu", name)

    def _lookup(self, kind: str, name: str) -> float | None:
        key = f"{kind}::{str(name).strip().lower()}"
        try:
            row = self._store.cache_get(key)
        except Exception:  # defensive: cache failure must not kill scoring
            self.misses += 1
            return None
        if not row:
            self.misses += 1
            return None
        payload = row[0] if isinstance(row, tuple) else row
        score = payload.get("score") if isinstance(payload, Mapping) else None
        if not isinstance(score, (int, float)):
            self.misses += 1
            return None
        self.hits += 1
        return float(score)


# --------------------------------------------------------------------------- #
# Scheduler
# --------------------------------------------------------------------------- #


class PipelineScheduler:
    """Orchestrates one full deal-checking cycle over all enabled sources."""

    def __init__(
        self,
        config: AppConfig,
        storage: Any,
        nanoreview_service: Any | None = None,
        adapter_factory: Callable[[SourceConfig], BaseSourceAdapter] | None = None,
        notifier: Any | None = None,
        score_provider_factory: Callable[[], Any] | None = None,
        *,
        parser: ListingParser | None = None,
        profile_modes: Mapping[str, str] | None = None,
        default_mode: str = "best_value",
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.nanoreview_service = nanoreview_service
        self.adapter_factory = adapter_factory or make_default_adapter_factory()
        self.notifier = notifier
        self.score_provider_factory = score_provider_factory
        self.parser = parser or ListingParser(config)
        self.profile_modes = dict(profile_modes or {})
        self.default_mode = default_mode
        self._now_fn = now_fn or _utcnow
        self._run_lock = asyncio.Lock()
        self.active_run_id: str | None = None

    # -- public API ---------------------------------------------------------- #

    async def run_once(
        self, *, dry_run: bool = False, run_id: str | None = None
    ) -> RunResult:
        """Execute one full pipeline cycle. Overlapping calls are refused."""
        if self._run_lock.locked():
            result = RunResult(
                run_id=run_id or self._new_run_id(),
                started_at=self._now_fn(),
                dry_run=dry_run,
                status="skipped",
            )
            result.errors.append(
                "run aborted: another pipeline run is already in progress "
                "(overlap protection)"
            )
            result.finished_at = self._now_fn()
            log.warning("scheduler overlap: run %s skipped", result.run_id)
            return result

        async with self._run_lock:
            return await self._run_guarded(dry_run=dry_run, run_id=run_id)

    # -- internals ------------------------------------------------------------ #

    async def _run_guarded(self, *, dry_run: bool, run_id: str | None) -> RunResult:
        result = RunResult(
            run_id=run_id or self._new_run_id(),
            started_at=self._now_fn(),
            dry_run=dry_run,
        )
        self.active_run_id = result.run_id
        log.info("run %s started (dry_run=%s)", result.run_id, dry_run)
        try:
            await self._run_phases(result)
        except Exception as exc:  # truly unexpected - keep the log honest
            log.exception("run %s crashed", result.run_id)
            result.errors.append(f"fatal: {exc}")
            result.status = "failed"
        finally:
            result.finished_at = self._now_fn()
            self.active_run_id = None
            if result.status == "success" and (result.errors or result.failed_sources):
                result.status = "partial"
            self._finalize(result)
        return result

    async def _run_phases(self, r: RunResult) -> None:
        # 1) Active search profiles ----------------------------------------- #
        profiles: list[SearchProfile] = list(self.config.active_profiles)
        if not profiles:
            r.warnings.append(
                "no active search profiles - nothing will be scored this run"
            )

        # 2) Fetch from enabled sources -------------------------------------- #
        raw_by_source = await self._fetch_phase(r)

        # 3) Parse ----------------------------------------------------------- #
        listings = self._parse_phase(r, raw_by_source)

        # 4) Store + 5/6) new & price-drop detection -------------------------- #
        new_keys, drop_keys = self._store_phase(r, listings)

        # 7) NanoReview (cache-first warm-up, best-effort) -------------------- #
        await self._nanoreview_phase(r, listings)

        # 8) Score per profile ------------------------------------------------- #
        provider = self._build_score_provider()
        self._score_phase(r, listings, provider)

        # 9) Candidates + 11) send --------------------------------------------- #
        await self._notification_phase(r, new_keys, drop_keys, dry_run=r.dry_run)

    # -- fetch ------------------------------------------------------------------ #

    async def _fetch_phase(self, r: RunResult) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for sc in self.config.sources:
            if not sc.enabled:
                r.skipped_sources.append(sc.name)
                log.info("source %s disabled; skipping", sc.name)
                continue
            r.enabled_sources.append(sc.name)
            try:
                adapter = self.adapter_factory(sc)
            except Exception as exc:
                r.failed_sources.append(sc.name)
                r.errors.append(f"adapter init for source '{sc.name}': {exc}")
                log.error("adapter init failed for %s: %s", sc.name, exc)
                continue

            try:
                fetched = await adapter.fetch_raw_listings()
            except Exception as exc:
                r.failed_sources.append(sc.name)
                r.errors.append(f"fetch failed for source '{sc.name}': {exc}")
                log.error("fetch failed for %s: %s", sc.name, exc)
                continue

            if isinstance(fetched, FetchResult):
                items, source_name = fetched.listings, fetched.source or sc.name
                for msg in fetched.errors:
                    r.warnings.append(f"{source_name}: {msg}")
                if fetched.blocked:
                    r.warnings.append(
                        f"{source_name}: blocked during fetch; partial results kept"
                    )
            elif isinstance(fetched, list):
                items, source_name = fetched, sc.name
            else:  # defensive against rogue adapters
                r.failed_sources.append(sc.name)
                r.errors.append(
                    f"adapter for '{sc.name}' returned unsupported type "
                    f"{type(fetched).__name__}"
                )
                continue

            out.setdefault(source_name, []).extend(items)
            r.raw_listings_fetched += len(items)
            log.info("source %s: %d raw listing(s)", source_name, len(items))
        return out

    # -- parse -------------------------------------------------------------------- #

    def _parse_phase(
        self, r: RunResult, raw_by_source: Mapping[str, Sequence[Any]]
    ) -> list[Listing]:
        listings: list[Listing] = []
        for source_name, items in raw_by_source.items():
            sc = self.config.get_source(source_name)
            try:
                pr: ParseResult = self.parser.parse(list(items), sc)
            except Exception as exc:
                r.errors.append(f"parse batch for '{source_name}' failed: {exc}")
                log.exception("parse batch failed for %s", source_name)
                continue
            listings.extend(pr.listings)
            r.parse_errors.extend(pr.errors)
            r.skipped_parse_errors += pr.skipped_count
        r.parsed_listings = len(listings)
        return listings

    # -- store ----------------------------------------------------------------------- #

    def _store_phase(
        self, r: RunResult, listings: Sequence[Listing]
    ) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
        new_keys: set[tuple[str, str]] = set()
        drop_keys: set[tuple[str, str]] = set()
        for listing in listings:
            key = (listing.source, listing.listing_id)
            old = self._previous_effective_eur(listing)
            try:
                outcome = self.storage.upsert_listing(listing)
            except Exception as exc:
                r.errors.append(
                    f"storage upsert failed for {listing.source}:{listing.listing_id}: {exc}"
                )
                continue
            if outcome == "new":
                new_keys.add(key)
                r.new_listings += 1
            elif outcome == "updated":
                r.updated_listings += 1
                if old is not None and self._is_price_drop(old, listing):
                    drop_keys.add(key)
                    r.price_drops += 1
            else:  # 'unchanged'
                r.unchanged_listings += 1
        # Sold/removed sweep - scoped to the composite ids we actually saw.
        if listings and hasattr(self.storage, "mark_missing_inactive"):
            seen = {(l.source, l.listing_id) for l in listings}
            try:
                flipped = self.storage.mark_missing_inactive(seen)
                r.inactive_marked = int(flipped or 0)
            except Exception as exc:  # defensive
                r.warnings.append(f"inactive sweep failed: {exc}")
        return new_keys, drop_keys

    def _previous_effective_eur(self, listing: Listing) -> float | None:
        """Best comparable EUR price stored from a previous run."""
        getter = getattr(self.storage, "get_listing", None)
        if getter is None:
            return None
        try:
            row = getter(listing.listing_id, listing.source)
        except Exception:
            return None
        if not row:
            return None
        total = row.get("total_price_normalized")
        norm = row.get("price_normalized")
        if total is not None:
            return float(total)
        if norm is not None:
            return float(norm)
        # Raw-price fallback ONLY when the currency comparison is safe.
        raw = row.get("price_bam")
        old_cur = str(row.get("currency") or "BAM").upper()
        if raw is not None and old_cur == str(listing.currency).upper():
            return float(raw)
        return None

    @staticmethod
    def _is_price_drop(old_eur: float, listing: Listing) -> bool:
        new = listing.effective_price_eur
        return new is not None and old_eur > 0 and new < old_eur - 1e-9

    # -- nanoreview --------------------------------------------------------------------- #

    async def _nanoreview_phase(self, r: RunResult, listings: Sequence[Listing]) -> None:
        svc = self.nanoreview_service
        if svc is None:
            return
        reset = getattr(svc, "reset_run_budget", None)
        if callable(reset):
            try:
                reset()  # honours max_new_lookups_per_run for this run (PRD 18)
            except Exception as exc:  # defensive
                r.warnings.append(f"nanoreview budget reset failed: {exc}")

        cpus: set[str] = set()
        gpus: set[str] = set()
        for l in listings:
            specs = l.parsed_specs
            cn = (specs.cpu.normalized_name or specs.cpu.raw or "").strip()
            gn = (specs.gpu.normalized_name or specs.gpu.raw or "").strip()
            if cn:
                cpus.add(cn)
            if gn:
                gpus.add(gn)

        budget = getattr(
            getattr(self.config, "nanoreview", None), "max_new_lookups_per_run", None
        )
        attempted = 0
        stopped_reason: str | None = None
        cache_put = getattr(self.storage, "cache_put", None)
        for kind, pool, spec_cls in (
            ("cpu", sorted(cpus), CpuSpecs),
            ("gpu", sorted(gpus), GpuSpecs),
        ):
            resolver = getattr(svc, f"resolve_{kind}", None)
            if resolver is None:
                continue
            for name in pool:
                if budget is not None and attempted >= int(budget):
                    stopped_reason = f"run budget ({budget} lookups) exhausted"
                    break
                attempted += 1
                try:
                    score = await _maybe_await(resolver(spec_cls(normalized_name=name)))
                except Exception as exc:
                    stopped_reason = f"lookup error: {exc}"
                    break
                # Persist the result into the storage hardware-score cache so
                # the cache-only scoring provider can read it back. Keys match
                # NanoReviewService.cache_key / _CacheScoreProvider._lookup.
                if callable(cache_put) and isinstance(score, Mapping):
                    value = score.get("score")
                    if isinstance(value, (int, float)):
                        key = f"{kind}::{name.strip().lower()}"
                        payload = dict(score)
                        payload.setdefault("resolved_name", name)
                        try:
                            cache_put(key, kind, name, payload)
                        except Exception as exc:  # defensive: cache write must not kill run
                            r.warnings.append(f"nanoreview cache write failed: {exc}")
            if stopped_reason:
                break
        if stopped_reason is not None:
            r.warnings.append(
                f"nanoreview warm-up incomplete ({stopped_reason}); "
                "scoring continues cache-only with reduced confidence"
            )

    # -- scoring ------------------------------------------------------------------------- #

    def _build_score_provider(self) -> Any:
        if self.score_provider_factory is not None:
            try:
                return self.score_provider_factory()
            except Exception as exc:
                log.warning("score_provider_factory failed: %s", exc)
                return None
        if callable(getattr(self.storage, "cache_get", None)):
            return _CacheScoreProvider(self.storage)
        log.info("storage has no hardware-score cache; scoring without NanoReview data")
        return None

    def _score_phase(self, r: RunResult, listings: Sequence[Listing], provider: Any) -> None:
        for profile in self.config.active_profiles:
            mode = self.profile_modes.get(profile.name, self.default_mode)
            try:
                sr: ScoringResult = score_listings(
                    list(listings),
                    profile,
                    nanoreview_provider=provider,
                    app_config=self.config,
                    mode=mode,
                    now=self._now_fn(),
                )
            except Exception as exc:
                r.errors.append(f"scoring failed for profile '{profile.name}': {exc}")
                log.exception("scoring failed for profile %s", profile.name)
                continue
            r.profiles_executed.append(profile.name)
            r.profile_results.append(
                ProfileScores(
                    profile_name=profile.name,
                    mode=sr.mode,
                    scored=list(sr.scored_listings),
                    excluded=list(sr.excluded_listings),
                )
            )
            r.scored_count += sr.scored_count
            r.excluded_count += sr.excluded_count
            self._save_score_history(r, sr)

    def _save_score_history(self, r: RunResult, sr: ScoringResult) -> None:
        saver = getattr(self.storage, "save_score", None)
        if saver is None:
            r.warnings.append(
                "storage has no score-history support; scores kept in RunResult only"
            )
            return
        for sl in sr.scored_listings:
            try:
                saver(self._to_domain_score_result(sl), source=sl.listing.source)
            except Exception as exc:
                r.warnings.append(
                    f"score history save failed for "
                    f"{sl.listing.source}:{sl.listing.listing_id}: {exc}"
                )

    @staticmethod
    def _to_domain_score_result(sl: ScoredListing) -> ScoreResult:
        """Bridge engine ScoredListing -> domain ScoreResult for storage."""
        from ..models.domain import ComponentScore, FilterOutcome

        components = [
            ComponentScore(
                key=key,
                weight_pct=float(DEFAULT_WEIGHTS.get(key, 0.0)),
                value=float(value),
                evidence="; ".join(sl.reasons),
            )
            for key, value in sl.component_scores.items()
            if value is not None
        ]
        hw_known = any(
            sl.component_scores.get(k) is not None
            for k in ("nanoreview_cpu_score", "nanoreview_gpu_score")
        )
        return ScoreResult(
            listing_id=sl.listing.listing_id,
            profile_name=sl.profile_name,
            final_score=sl.final_score,
            components=components,
            filter_outcome=FilterOutcome(profile_name=sl.profile_name, passed=True),
            nanoreview_cpu_score=sl.component_scores.get("nanoreview_cpu_score"),
            nanoreview_gpu_score=sl.component_scores.get("nanoreview_gpu_score"),
            hardware_data_source="cache" if hw_known else "none",
            confidence=sl.confidence,
            explanation="; ".join(sl.reasons),
            scored_at=_utcnow(),
        )

    # -- notifications ------------------------------------------------------------------------ #

    async def _notification_phase(
        self,
        r: RunResult,
        new_keys: set[tuple[str, str]],
        drop_keys: set[tuple[str, str]],
        *,
        dry_run: bool,
    ) -> None:
        notif_cfg = getattr(self.config, "notification", None)
        threshold = float(getattr(notif_cfg, "minimum_score", DEFAULT_NOTIFY_THRESHOLD))
        min_pct = float(
            getattr(notif_cfg, "min_price_drop_percent", DEFAULT_PRICE_DROP_MIN_PERCENT)
        )
        per_run_cap = int(getattr(notif_cfg, "max_notifications_per_run", 5))
        allow_drops = bool(getattr(notif_cfg, "notify_price_drops", True))

        best_by_key: dict[tuple[str, str], ScoredListing] = {}
        for pr in r.profile_results:
            for sl in pr.scored:
                key = (sl.listing.source, sl.listing.listing_id)
                cur = best_by_key.get(key)
                if cur is None or sl.final_score > cur.final_score:
                    best_by_key[key] = sl

        # Per-profile overrides (notify_min_score) take precedence over the
        # app-wide notification.minimum_score when present (PRD §14).
        profile_thresholds: dict[str, float] = {}
        for prof in getattr(self.config, "profiles", []) or []:
            override = getattr(prof, "notify_min_score", None)
            if override is not None:
                profile_thresholds[prof.name] = float(override)

        candidates: list[NotificationCandidate] = []
        seen_events: set[tuple[str, str, str, str]] = set()  # exact in-run dedupe
        for key, sl in best_by_key.items():
            listing = sl.listing
            if getattr(listing, "is_accessory_or_parts", False):
                continue  # accessory/parts ads are never deals (PRD §7/§14)
            eff_threshold = profile_thresholds.get(sl.profile_name, threshold)
            if sl.final_score < eff_threshold:
                continue
            old_eur = self._previous_effective_eur(listing)
            pct = 0.0
            if key in drop_keys and old_eur:
                new = listing.effective_price_eur or old_eur
                pct = (old_eur - new) / old_eur * 100.0
            if key in drop_keys and allow_drops and pct >= min_pct:
                event = "price_drop"
                reason = (
                    f"price dropped {pct:.1f}% (was ~{old_eur:.0f} EUR); score "
                    f"{sl.final_score:.1f} >= {eff_threshold:.0f}"
                )
            elif key in new_keys:
                event = "new_deal"
                reason = (
                    f"new listing above score threshold "
                    f"({sl.final_score:.1f} >= {eff_threshold:.0f})"
                )
            else:
                continue
            ev_key = (event, sl.profile_name, key[0], key[1])
            if ev_key in seen_events:
                continue
            seen_events.add(ev_key)
            candidates.append(
                NotificationCandidate(
                    event_type=event,
                    profile_name=sl.profile_name,
                    listing=listing,
                    scored_listing=sl,
                    final_score=sl.final_score,
                    reason_summary=reason,
                )
            )

        candidates.sort(key=lambda c: c.final_score, reverse=True)
        if len(candidates) > per_run_cap:
            r.warnings.append(
                f"notification candidates trimmed from {len(candidates)} "
                f"to per-run cap {per_run_cap}"
            )
            candidates = candidates[:per_run_cap]
        r.notification_candidates = candidates

        if not candidates:
            return
        if dry_run:
            log.info("dry-run: %d notification candidate(s) NOT sent", len(candidates))
            return
        if self.notifier is None:
            r.warnings.append(
                "notification candidates generated but no notifier configured"
            )
            return

        sent = 0
        for cand in candidates:
            # price_drop events always re-notify (PRD §13); new_deal alerts
            # are once per listing. Cross-run suppression therefore only
            # applies to new_deal candidates — the Notification Service
            # (Module 9) enforces the same semantics, incl. per-profile and
            # composite (source, listing_id) scoping.
            if getattr(cand, "event_type", "new_deal") == "price_drop":
                pass
            else:
                checker = getattr(self.storage, "was_notified", None)
                if callable(checker):
                    try:
                        try:
                            already = checker(cand.listing.listing_id,
                                              source=cand.listing.source)
                        except TypeError:  # older storages lack `source` kwarg
                            already = checker(cand.listing.listing_id)
                        if already:
                            r.warnings.append(
                                f"skipping re-notification for "
                                f"{cand.listing.source}:{cand.listing.listing_id} "
                                "(notification history says already notified)"
                            )
                            continue
                    except Exception as exc:  # defensive
                        r.warnings.append(f"notification history check failed: {exc}")
            try:
                await _maybe_await(self._dispatch_notification(cand))
            except Exception as exc:
                r.errors.append(
                    f"notifier failed for "
                    f"{cand.listing.source}:{cand.listing.listing_id}: {exc}"
                )
                log.error("notifier error: %s", exc)
                continue
            sent += 1
            self._log_notification(cand)
        r.notifications_sent = sent

    def _dispatch_notification(self, cand: NotificationCandidate) -> Any:
        n = self.notifier
        if callable(n) and not inspect.isclass(n):
            return n(cand)
        for meth in ("notify", "send", "send_batch", "notify_all"):
            fn = getattr(n, meth, None)
            if callable(fn):
                try:
                    params = len(inspect.signature(fn).parameters)
                except (TypeError, ValueError):  # pragma: no cover
                    params = 1
                args: tuple[Any, ...] = ([cand],) if params >= 2 else (cand,)
                return fn(*args)
        raise TypeError(
            "notifier exposes none of notify/send/send_batch/notify_all/__call__"
        )

    def _log_notification(self, cand: NotificationCandidate) -> None:
        writer = getattr(self.storage, "log_notification", None)
        if not callable(writer):
            return
        try:
            try:
                writer(
                    cand.listing.listing_id,
                    cand.profile_name,
                    "scheduler",
                    cand.final_score,
                    cand.listing.price_bam,
                    reason=cand.event_type,
                    source=cand.listing.source,
                )
            except TypeError:  # storages predating the multi-source `source` kwarg
                writer(
                    cand.listing.listing_id,
                    cand.profile_name,
                    "scheduler",
                    cand.final_score,
                    cand.listing.price_bam,
                    reason=cand.event_type,
                )
        except Exception as exc:  # defensive
            log.warning("notification history write failed: %s", exc)

    # -- finalize --------------------------------------------------------------------------------- #

    def _finalize(self, r: RunResult) -> None:
        log.info(
            "run %s finished status=%s fetched=%d parsed=%d new=%d drops=%d "
            "scored=%d excluded=%d candidates=%d sent=%d errors=%d",
            r.run_id, r.status, r.raw_listings_fetched, r.parsed_listings,
            r.new_listings, r.price_drops, r.scored_count, r.excluded_count,
            len(r.notification_candidates), r.notifications_sent, len(r.errors),
        )
        writer = getattr(self.storage, "log_run", None)
        if callable(writer):
            try:
                writer(
                    RunLogEntry(
                        started_at=r.started_at,
                        finished_at=r.finished_at,
                        status=r.status,
                        listings_fetched=r.raw_listings_fetched,
                        listings_new=r.new_listings,
                        price_changes=r.price_drops + r.updated_listings,
                        deals_above_threshold=len(r.notification_candidates),
                        notifications_sent=r.notifications_sent,
                        errors=list(r.errors),
                    )
                )
            except Exception as exc:
                r.warnings.append(f"run-log persistence failed: {exc}")

    @staticmethod
    def _new_run_id() -> str:
        return uuid.uuid4().hex[:12]


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


# --------------------------------------------------------------------------- #
# Optional loop helper (thin; intentionally untested - wired in main.py later)
# --------------------------------------------------------------------------- #


def start_loop(  # pragma: no cover - wiring helper
    scheduler: PipelineScheduler,
    *,
    interval_minutes: int | None = None,
):
    """Return a started APScheduler running ``scheduler.run_once`` on interval."""
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    minutes = interval_minutes or scheduler.config.check_interval_minutes

    async def _job() -> None:
        await scheduler.run_once()

    sched = AsyncIOScheduler()
    sched.add_job(_job, "interval", minutes=minutes)
    sched.start()
    return sched


async def run_pipeline_once(
    config: AppConfig | None = None,
    storage: Any = None,
    **scheduler_kwargs: Any,
) -> RunResult:
    """Manual trigger helper: build defaults, run one cycle, return the result."""
    cfg = config or load_config()
    owns_storage = storage is None
    if owns_storage:
        from pathlib import Path

        from ..storage.database import Storage

        section = getattr(cfg, "database", None)
        path = getattr(section, "path", None) if section else None
        storage = Storage(Path(path or "data/deals.db"))
    try:
        scheduler = PipelineScheduler(cfg, storage, **scheduler_kwargs)
        return await scheduler.run_once()
    finally:
        if owns_storage and hasattr(storage, "close"):
            storage.close()
