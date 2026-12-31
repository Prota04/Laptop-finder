"""Pipeline Scheduler / orchestrator (PRD §21.7, §4, §13, §18).

Runs **one full deal-checking cycle** end to end:

    load profiles -> fetch (enabled sources) -> parse -> store (new/price-drop
    detection) -> hardware from other ads -> score per active profile
    -> save score history -> build notification candidates -> notify (unless
    dry-run) -> log run summary -> return RunResult

Design rules
------------
* **Dependency injection.** Storage, adapters (``adapter_factory``) and a
  notifier are injected; unit tests use fakes or temporary SQLite and never
  touch the network.
* **Fault isolation.** A failing source, parse batch or
  notifier is recorded in ``RunResult.errors``/``warnings`` and never aborts
  the whole run (PRD §18).
* **No blocking loop here.** ``run_once`` is a single coroutine; the optional
  :func:`start_loop` is a thin APScheduler wrapper (untested by design).
* **Concurrency safety.** Overlapping ``run_once`` calls return an
  immediately-aborted ``RunResult`` (``status="skipped"``) rather than
  corrupting storage. With a ``lock_path`` this holds across processes too
  (``python main.py`` beside ``python main.py --web-only``).

Integration notes (kept minimal on purpose)
-------------------------------------------
* Identity is the composite ``(source, listing_id)`` key from Module 2.
* Price drops are detected on EUR-normalized prices.
* CPU and GPU scores come from the offline benchmark data
  (:mod:`src.services.hardware_benchmarks`: PassMark's lists, hand-set
  figures and estimates); a part it does not know is scored as unknown,
  with reduced confidence.
* Active listings from earlier runs are scored again along with the fetched
  ones, so edited profiles and ageing listings show up in their scores
  (PRD §15). Only fetched listings can trigger a notification.
* Notification channels belong to Module 9; this module only picks the
  candidates and hands each to the injected notifier's ``notify`` (all at
  once to ``notify_batch`` in batch mode).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal, Mapping, Sequence

import httpx

try:
    import fcntl
except ImportError:  # shortcut: no lock file on Windows, upgrade with msvcrt.locking if it runs there
    fcntl = None

from ..config import AppConfig, SearchProfile, SourceConfig
from ..models.domain import AdDetails, Listing, RunLogEntry, ScoreResult
from ..sources.base import BaseSourceAdapter, FetchPlan, FetchResult, PriceRange
from ..sources.olx_adapter import OlxAdapter
from ..sources import spec_catalog
from ..utils import i18n
from ..utils.formatters import format_deal_digest
from ..utils.pacing import Steps, in_slices
from ..utils.rate_limit import BlockedError, RateLimitExceeded
from . import digest
from .listing_parser import ListingParser, ParseError, ParseResult, parser_version
from . import accuracy
from .alert_threshold import alert_score
from .catalog_check import check_against_maker, maker_specs
from .laptop_models import laptop_models
from .model_inference import ModelEvidence, borrow_hardware
from .hardware_benchmarks import BenchmarkMatch, benchmark_score
from .best_case import ProfileBar, could_be_a_deal_steps
from .market_price import MIN_ADS, MarketPrices
from .run_progress import RunProgress
from .scoring_engine import (
    ExcludedListing,
    ScoredListing,
    ScoringEngine,
    ScoringResult,
    market_prices_steps,
    score_listings_steps,
)

if TYPE_CHECKING:
    from ..storage.database import Storage

log = logging.getLogger(__name__)


@contextlib.contextmanager
def _process_lock(path: Path | None) -> Iterator[bool]:
    """Hold the lock file at ``path`` for the block; yields False when another
    process holds it. Without a path (or fcntl) it always yields True."""
    if path is None or fcntl is None:
        yield True
        return
    with open(path, "a") as fh:  # closing the file releases the lock
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except BlockingIOError:
            held = False
        yield held


__all__ = [
    "ADAPTER_REGISTRY",
    "NotificationCandidate",
    "PipelineScheduler",
    "ProfileScores",
    "RunResult",
    "make_default_adapter_factory",
    "start_loop",
]

#: adapter_type -> concrete adapter class (task spec item 3)
ADAPTER_REGISTRY: dict[str, type[BaseSourceAdapter]] = {"olx": OlxAdapter}

#: A run reads only part of a marketplace (its newest pages and a few older
#: ones), and OLX shows no more than the newest 50 pages, so an ad still for
#: sale drops out of sight within days. After this long unseen its own page is
#: opened, which says whether it is still for sale and at what price.
ASK_ITS_PAGE_AFTER = timedelta(days=3)

#: Where ads' own pages are not read, a listing counts as gone after this long
#: unseen, not counting breaks between checks (app off, source blocked) longer
#: than :data:`BREAK_IN_CHECKS`.
PRESUMED_GONE_AFTER = timedelta(days=7)
BREAK_IN_CHECKS = timedelta(days=1)
#: The most older result pages a check reads to make up for checks missed: as
#: many as the settings allow for one check.
CATCH_UP_PAGES = 20

#: ``meta`` keys: a source's last whole check and the breaks before it; whether
#: the ads given up too soon by earlier versions, seen in the last
#: :data:`RESTORE_SEEN_WITHIN`, were made active again (their pages say
#: which of them ended).
BREAKS_KEY = "check_breaks:{source}"
RESTORED_KEY = "gone_ads_restored:{source}"
RESTORE_SEEN_WITHIN = timedelta(days=30)
#: What an ad asked still tells the market price for this long after it is gone.
PRICES_KEPT_FOR = timedelta(days=45)
#: The daily accuracy figures, oldest first, and the ads whose price is
#: furthest from the expected one (JSON). A day is compared with the week before.
ACCURACY_KEY = "accuracy_days"
FURTHEST_KEY = "accuracy_furthest"
ACCURACY_EVERY = timedelta(hours=20)
ACCURACY_USUAL_DAYS = 7
ACCURACY_DAYS_KEPT = 90

#: ``meta`` key of the price drops found on ads' own pages since the last
#: alerts, for the next check's: [source, listing id, old, new price in EUR].
PAGE_DROPS_KEY = "page_price_drops"

#: ``meta`` key under which a source's scan positions are kept between runs.
SCAN_POSITION_KEY = "fetch_resume:{source}"

#: Profiles' budgets closer together than this many KM are searched as one:
#: another search costs a request in every check, more than the few ads between.
SEPARATE_BUDGETS_GAP_BAM = 100.0

#: How long a marketplace that blocked the app is left alone.
BLOCK_PAUSE = timedelta(hours=6)

#: Exact model codes a check looks up in the makers' catalogs, at most, and how
#: long a code a catalog did not know waits before it is asked again.
CATALOG_LOOKUPS_PER_RUN = 10
CATALOG_RETRY = timedelta(days=30)

#: Job ids used by :func:`start_loop`: the checks, and the reading of ad pages between them.
LOOP_JOB_ID = "pipeline"
PAGES_JOB_ID = "ad_pages"
#: Meta key of the spec-reading version stored ads were last read with.
PARSER_VERSION_KEY = "parser_version"

#: ``(source, listing_id)``
ListingKey = tuple[str, str]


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
    #: For a price drop: the EUR price it fell from.
    previous_price_eur: float | None = None

    def describe(self) -> str:
        price = self.listing.effective_price_eur
        price_txt = f"{price:.0f} EUR" if price is not None else "price N/A"
        return (
            f"[{self.event_type}] '{self.listing.title}' ({self.listing.source}"
            f":{self.listing.listing_id}) - {price_txt}, score "
            f"{self.final_score:.1f} for profile '{self.profile_name}': "
            f"{self.reason_summary}"
        )


@dataclass(frozen=True)
class _HeldAlert:
    """An alert an earlier check owed but did not send (see ``held_alerts``)."""

    event_type: str
    old_price_eur: float | None
    held_since: str  # ISO 8601


@dataclass
class ProfileScores:
    """Scoring outcome of one profile within a run."""

    profile_name: str
    mode: str
    scored: list[ScoredListing] = field(default_factory=list)
    excluded: list[ExcludedListing] = field(default_factory=list)


@dataclass
class _PageBudget:
    """What one source has spent on ad pages in a check."""

    pages: int = 0
    seconds: float = 0.0

    def spend(self, elapsed: timedelta) -> None:
        self.pages += 1
        self.seconds += max(0.0, elapsed.total_seconds())

    def pages_left(self, sc: SourceConfig, *, new_ads: bool) -> int:
        """Pages still to read: at most ``ad_pages_per_run`` in all, new ads'
        within ``new_ad_page_seconds_per_run`` and older ads' within what is
        left of ``ad_page_seconds_per_run``."""
        seconds = sc.new_ad_page_seconds_per_run if new_ads else sc.ad_page_seconds_per_run
        if self.seconds >= seconds:
            return 0
        left = sc.ad_pages_per_run - self.pages
        if sc.ad_page_delay > 0:
            left = min(left, int((seconds - self.seconds) // sc.ad_page_delay))
        return max(0, left)


@dataclass
class RunResult:
    """Structured summary of one pipeline run (task spec item 10)."""

    run_id: str
    started_at: datetime
    finished_at: datetime | None = None
    dry_run: bool = False
    status: Literal["success", "partial", "failed", "skipped", "interrupted"] = "success"
    enabled_sources: list[str] = field(default_factory=list)
    skipped_sources: list[str] = field(default_factory=list)
    failed_sources: list[str] = field(default_factory=list)
    incomplete_sources: list[str] = field(default_factory=list)
    raw_listings_fetched: int = 0
    parsed_listings: int = 0
    skipped_parse_errors: int = 0
    parse_errors: list[ParseError] = field(default_factory=list)
    new_listings: int = 0
    price_drops: int = 0
    updated_listings: int = 0
    unchanged_listings: int = 0
    inactive_marked: int = 0
    #: Ads whose own page said in this run that they are no longer for sale.
    gone: set[ListingKey] = field(default_factory=set)
    ad_pages_read: int = 0
    #: Ads whose page could not make them a deal: not read before the alerts,
    #: and among older ads' pages only last.
    ad_pages_ruled_out: int = 0
    profiles_executed: list[str] = field(default_factory=list)
    profile_results: list[ProfileScores] = field(default_factory=list)
    scored_count: int = 0
    excluded_count: int = 0
    deals_above_threshold: int = 0
    notification_candidates: list[NotificationCandidate] = field(default_factory=list)
    notifications_sent: int = 0
    digest_sent: bool = False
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


@dataclass
class _SourceBatch:
    """What one source delivered this run."""

    items: list[Any]
    completed: bool = True    # False: a page was lost
    exhausted: bool = False   # True: the whole marketplace was read
    resume: dict[str, Any] | None = None  # where the source's scans continue next run


# --------------------------------------------------------------------------- #
# Hardware scores for the scoring engine
# --------------------------------------------------------------------------- #


class HardwareScores:
    """Answers the scoring engine from the offline benchmark data
    (:mod:`src.services.hardware_benchmarks`), remembering each answer.

    Never raises: a name the table does not know reads as ``None`` and the
    scoring engine redistributes its weight.
    """

    def __init__(self) -> None:
        self._known: dict[tuple[str, str], BenchmarkMatch | None] = {}

    def get_cpu_score(self, name: str) -> BenchmarkMatch | None:
        return self._lookup("cpu", name)

    def get_gpu_score(self, name: str) -> BenchmarkMatch | None:
        return self._lookup("gpu", name)

    def provenance(self, listing: Listing) -> str:
        """Least exact origin among the listing's hardware scores: "heuristic"
        (estimated from the family), "offline_table" (a listed model) or "none"."""
        specs = listing.parsed_specs
        tiers = {
            match.tier
            for kind, name in (("cpu", specs.cpu.normalized_name), ("gpu", specs.gpu.normalized_name))
            if name and (match := self._lookup(kind, name)) is not None
        }
        if "family" in tiers:
            return "heuristic"
        return "offline_table" if tiers else "none"

    def _lookup(self, kind: str, name: str) -> BenchmarkMatch | None:
        key = (kind, str(name).strip().lower())
        if key not in self._known:
            try:
                self._known[key] = benchmark_score(kind, key[1])  # type: ignore[arg-type]
            except Exception as exc:  # defensive: the table never raises
                log.warning("benchmark lookup failed for %s %r: %s", kind, name, exc)
                self._known[key] = None
        return self._known[key]


# --------------------------------------------------------------------------- #
# Scheduler
# --------------------------------------------------------------------------- #


class PipelineScheduler:
    """Orchestrates one full deal-checking cycle over all enabled sources."""

    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        adapter_factory: Callable[[SourceConfig], BaseSourceAdapter] | None = None,
        notifier: Any | None = None,
        score_provider_factory: Callable[[], Any] | None = None,
        *,
        parser: ListingParser | None = None,
        now_fn: Callable[[], datetime] | None = None,
        lock_path: Path | None = None,
        catalog_lookup: Callable[..., Any] | None = None,
    ) -> None:
        i18n.use(config.language)
        self.config = config
        self.storage = storage
        self.adapter_factory = adapter_factory or make_default_adapter_factory()
        self.notifier = notifier
        self.score_provider_factory = score_provider_factory
        self.parser = parser or ListingParser(config)
        self.loop: Any | None = None  # the APScheduler, once start_loop() ran
        self._now_fn = now_fn or _utcnow
        self._run_lock = asyncio.Lock()
        #: A file every process on the same database locks around a check.
        self._lock_path = lock_path
        #: Asks a maker's catalog about an exact code (:func:`spec_catalog.look_up`);
        #: without it no catalog is asked.
        self.catalog_lookup = catalog_lookup
        self._paused_until: dict[str, datetime] = {}
        #: Sources whose ad pages OLX blocked at a shorter delay than search pages'.
        self._slower_ad_pages: set[str] = set()
        self.active_run_id: str | None = None
        #: Whether a check runs, or waits for ads being re-scored.
        self._checking = False
        #: The task running the check in progress, for :meth:`stop`.
        self._check_task: asyncio.Task[Any] | None = None
        #: Those re-scoring the stored ads, or waiting to.
        self._rescore_tasks: set[asyncio.Task[Any]] = set()
        #: How far the check in progress is (None between checks).
        self.progress: RunProgress | None = None
        #: The outcome of the last check that ran to its end, without its ads.
        self.last_result: RunResult | None = None
        # One adapter per source for a whole check (one connection, one pace),
        # and what each source may still spend on ad pages in it.
        self._adapters: dict[str, Any] = {}
        # Pages read between checks hold nothing up and have a budget of
        # their own (see :meth:`_page_budget`).
        self._page_budgets: dict[tuple[str, bool], _PageBudget] = {}
        self._catalog_asked = 0
        #: Each profile's alert score, worked out once per check and again once
        #: its ads are scored.
        self._thresholds: dict[str, float] = {}
        #: Each source's rate limiter, so that the next adapter keeps its pace.
        self._limiters: dict[str, Any] = {}
        #: Older ads whose pages the last check left to be read before the
        #: next one (:meth:`read_waiting_pages`), by source.
        self._waiting_pages: dict[str, list[Listing]] = {}
        #: Held while they are read; a check waits for it before it starts.
        self._pages_lock = asyncio.Lock()
        self._pages_task: asyncio.Task[Any] | None = None
        #: What went wrong meanwhile, for the next check's run log.
        self._between_checks: list[str] = []
        #: Ads whose page could not be read lately, and how often: asked last.
        self._unreadable: Counter[ListingKey] = Counter()

    # -- public API ---------------------------------------------------------- #

    @property
    def is_running(self) -> bool:
        """Whether a check is in progress; re-scoring (:meth:`rescore`) is none."""
        return self._checking

    def progress_snapshot(self) -> dict[str, Any] | None:
        """How far the check in progress is, as plain data; None between checks."""
        progress = self.progress
        return progress.snapshot(self._now_fn()) if progress is not None else None

    def update_config(self, config: AppConfig) -> None:
        """Apply edited settings; they take effect from the next run on."""
        i18n.use(config.language)
        interval_changed = config.check_interval_minutes != self.config.check_interval_minutes
        self.config = config
        self._thresholds.clear()
        self.parser = ListingParser(config)
        apply = getattr(self.notifier, "update_config", None)
        if callable(apply):
            apply(config)
        if interval_changed and self.loop is not None:
            self.loop.reschedule_job(
                LOOP_JOB_ID, trigger="interval", minutes=config.check_interval_minutes
            )

    async def run_once(
        self, *, dry_run: bool = False, run_id: str | None = None
    ) -> RunResult:
        """Execute one full pipeline cycle. Overlapping calls are refused,
        also from another process on the same database; ads being re-scored
        are waited for."""
        if self._checking:
            return self._skipped(run_id, dry_run, "another pipeline run is already in progress")

        self._checking, self._check_task = True, asyncio.current_task()
        try:
            async with self._run_lock:
                async with self._pages_lock:
                    pass  # ad pages being read between checks: their reader stops at the next one
                with _process_lock(self._lock_path) as held:
                    if not held:
                        return self._skipped(run_id, dry_run, "another process is running a check")
                    return await self._run_guarded(dry_run=dry_run, run_id=run_id)
        finally:
            self._checking, self._check_task = False, None

    async def stop(self) -> None:
        """Stop the check in progress in this process, if any, the reading of
        ad pages between checks and the re-scoring of stored ads, and wait
        until the check has recorded how far it got. Call it before closing the
        storage: a check stopped later cannot write its run log."""
        tasks = {
            task for task in (self._check_task, self._pages_task, *self._rescore_tasks)
            if task is not None and not task.done() and task is not asyncio.current_task()
        }
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)

    async def read_waiting_pages(self) -> int:
        """Read a few of the older ads' pages the last check left to be read
        between checks; returns how many were asked for.

        Called every minute (see :func:`start_loop`): each time, as many as it
        takes to be through them when the next check is due. It gives way to
        a check, here or in another process, after the page it is reading.
        """
        if self._run_lock.locked() or self._pages_lock.locked() or not self._waiting_pages:
            return 0

        def go_on() -> bool:
            if self._run_lock.locked():
                return False
            with _process_lock(self._lock_path) as free:  # only asked, not kept
                return free

        r = RunResult(run_id=self._new_run_id(), started_at=self._now_fn())
        asked = 0
        async with self._pages_lock:
            self._pages_task = asyncio.current_task()
            try:
                minutes = self._minutes_to_next_check()
                for sc in map(self._source, self.config.sources):
                    waiting = self._waiting_pages.pop(sc.name, [])
                    usable = waiting and sc.enabled and not self._paused(sc.name)
                    adapter = self._page_reader(r, sc) if usable else None
                    if adapter is None:
                        continue
                    few = waiting[:math.ceil(len(waiting) / minutes)]
                    read_before = r.ad_pages_read
                    _, tried = await self._read_pages(r, sc, adapter, few, new_ads=False, go_on=go_on)
                    asked += tried
                    unreadable = tried > 0 and r.ad_pages_read == read_before
                    if not unreadable and not self._paused(sc.name):
                        self._waiting_pages[sc.name] = waiting[tried:]
            finally:
                self._pages_task = None
                await self._close_adapters()
        for warning in r.warnings:
            log.warning("between checks: %s", warning)
            self._between_checks.append(f"between checks: {warning}")
        self._waiting_pages = {name: ads for name, ads in self._waiting_pages.items() if ads}
        return asked

    def _paused(self, source: str) -> bool:
        """Whether ``source`` is left alone since it blocked the app."""
        until = self._paused_until.get(source)
        return until is not None and self._now_fn() < until

    def _minutes_to_next_check(self) -> int:
        """Whole minutes until the loop's next check, at least one."""
        job = self.loop.get_job(LOOP_JOB_ID) if self.loop is not None else None
        if job is None or job.next_run_time is None:
            return 1
        return max(1, int((job.next_run_time - self._now_fn()) / timedelta(minutes=1)))

    def _skipped(self, run_id: str | None, dry_run: bool, reason: str) -> RunResult:
        result = RunResult(
            run_id=run_id or self._new_run_id(),
            started_at=self._now_fn(),
            dry_run=dry_run,
            status="skipped",
        )
        result.errors.append(f"run aborted: {reason} (overlap protection)")
        result.finished_at = self._now_fn()
        log.warning("scheduler overlap: run %s skipped: %s", result.run_id, reason)
        return result

    async def rescore(self) -> RunResult:
        """Score the stored active ads again with the current settings, as after
        a change of location. Nothing is fetched and no alert is sent. A check
        in progress in this process is waited for first; one in another
        process makes it give up.
        """
        task = asyncio.current_task()
        self._rescore_tasks.add(task)
        try:
            async with self._run_lock:
                async with self._pages_lock:
                    pass  # as for a check: what the page being read says is saved first
                return await self._rescore_stored_ads()
        finally:
            self._rescore_tasks.discard(task)

    async def _rescore_stored_ads(self) -> RunResult:
        r = RunResult(run_id=self._new_run_id(), started_at=self._now_fn())
        with _process_lock(self._lock_path) as held:
            if not held:
                r.errors.append("re-scoring skipped: another process is running a check")
            else:
                try:
                    listings = await in_slices(self._stored_listings(r, set(), borrow=True))
                    await in_slices(self._score_phase(r, listings, self._build_score_provider()))
                except Exception as exc:  # defensive: scoring records its own failures
                    log.exception("re-scoring stored ads failed")
                    r.errors.append(f"re-scoring failed: {exc}")
        if r.errors:
            r.status = "failed"
        r.finished_at = self._now_fn()
        log.info(
            "re-scored stored ads: %d scores, %d left out", r.scored_count, r.excluded_count
        )
        return r

    # -- internals ------------------------------------------------------------ #

    async def _run_guarded(self, *, dry_run: bool, run_id: str | None) -> RunResult:
        result = RunResult(
            run_id=run_id or self._new_run_id(),
            started_at=self._now_fn(),
            dry_run=dry_run,
        )
        self.active_run_id = result.run_id
        self.progress = RunProgress(result.run_id, result.started_at, self._progress_plan())
        self._adapters, self._page_budgets, self._catalog_asked = {}, {}, 0
        self._waiting_pages = {}
        self._thresholds.clear()
        result.warnings, self._between_checks = self._between_checks, []
        log.info("run %s started (dry_run=%s)", result.run_id, dry_run)
        try:
            await self._run_phases(result)
        except asyncio.CancelledError:  # the app is closing (see stop())
            result.status = "interrupted"
            result.warnings.append("the check was stopped before it finished")
            raise
        except Exception as exc:  # truly unexpected - keep the log honest
            log.exception("run %s crashed", result.run_id)
            result.errors.append(f"fatal: {exc}")
            result.status = "failed"
        finally:
            self._check_task = None  # past stopping: only the run log is left
            await self._close_adapters()
            result.finished_at = self._now_fn()
            self.active_run_id = None
            if result.status == "success" and (
                result.errors or result.failed_sources or result.incomplete_sources
            ):
                result.status = "partial"
            self._finalize(result)
            self.progress = None
            # The ads of a check take some 100 MB, until the next one is over.
            self.last_result = replace(result, profile_results=[], notification_candidates=[])
        return result

    # -- progress ----------------------------------------------------------------- #

    def _progress_plan(self) -> dict[str, tuple[float, int] | None]:
        """The most each paced step can take: (seconds, requests); None: the
        step is not part of the check."""
        sources = [self._source(sc) for sc in self.config.sources if sc.enabled]

        def paced(
            per_source: Callable[[SourceConfig], int], delay: Callable[[SourceConfig], float]
        ) -> tuple[float, int]:
            return (
                sum(per_source(sc) * delay(sc) for sc in sources),
                sum(per_source(sc) for sc in sources),
            )

        def ad_pages(new_ads: bool) -> tuple[float, int]:
            return paced(
                lambda sc: _PageBudget().pages_left(sc, new_ads=new_ads),
                lambda sc: sc.ad_page_delay,
            )

        return {
            "search": paced(
                lambda sc: sc.max_pages * len(self._budgets()) + sc.older_pages_per_run,
                lambda sc: sc.delay_between_requests_seconds,
            ),
            "ad_pages": ad_pages(True),
            # Shares the budget: shrinks once new ads' pages are read.
            "older_ad_pages": ad_pages(False) if self.loop is None else None,
        }

    def _step(self, key: str, total: int | None = None, *, total_is_bound: bool = False) -> None:
        if self.progress is not None:
            self.progress.start(key, total, total_is_bound=total_is_bound)

    def _step_done(self, n: int = 1) -> None:
        if self.progress is not None:
            self.progress.advance(n)

    def _step_dropped(self, n: int) -> None:
        if self.progress is not None and n > 0:
            self.progress.drop(n)

    async def _run_phases(self, r: RunResult) -> None:
        # 1) Active search profiles ----------------------------------------- #
        profiles: list[SearchProfile] = list(self.config.active_profiles)
        if not profiles:
            r.warnings.append(
                "no active search profiles - nothing will be scored this run"
            )

        # 2) Fetch from enabled sources -------------------------------------- #
        batches = await self._fetch_phase(r)

        # 3) Parse ----------------------------------------------------------- #
        self._step("save")
        listings = await in_slices(self._parse_phase(r, {name: b.items for name, b in batches.items()}))
        listings = await in_slices(self._with_stored_details(r, listings))

        # 4) Store + 5/6) new & price-drop detection -------------------------- #
        new_keys, drops = await in_slices(self._store_phase(r, listings))
        self._sweep_phase(r, batches)
        self._save_scan_positions(r, batches)
        fetched_keys = {_key(l) for l in listings}
        self._restore_given_up(r)
        listings = listings + await in_slices(self._stored_listings(r, fetched_keys))
        # An ad stays new until a check gets through its alerts with what its
        # page says, so the ads of a check that stopped before its alerts, or
        # that had no time left for their pages, are new here too.
        new_keys = self._unalerted(r, new_keys)
        # New ads' pages come before scoring: an ad is alerted as new only
        # while it is new.
        listings, waiting = await self._ad_page_phase(r, listings, new_keys, new_ads=True)
        await self._catalog_phase(r, listings, lambda l: _key(l) in new_keys)
        listings = await in_slices(self._borrow_phase(r, listings))

        # 7) Score per profile ------------------------------------------------- #
        self._step("scoring")
        market = await in_slices(self._score_phase(r, listings, self._build_score_provider()))

        # 9) Candidates + 11) send --------------------------------------------- #
        # In one go up to the digest: a check stopped halfway through would send
        # an alert again, or never.
        self._step("alerts")
        on_pages = self._drops_on_pages()
        r.price_drops += len(on_pages.keys() - drops.keys())
        self._notification_phase(
            r, fetched_keys | on_pages.keys(), new_keys, {**on_pages, **drops}, dry_run=r.dry_run
        )
        if on_pages and not r.dry_run:
            self.storage.set_meta(PAGE_DROPS_KEY, "[]")
        self._alerts_done(r, new_keys - waiting)
        self._digest_phase(r)

        # 12) Older ads' pages, with what is left of the budget: they cannot
        # make an alert now, so they do not hold the alerts up. Neither do the
        # pages of ads not seen for some days, which say whether they are still
        # for sale. When checks run on their own the pages are only picked here
        # and read between checks.
        # Their specs are saved; the next check scores them. Between checks, new
        # ads that still wait for their page go first: that check can alert them.
        between = waiting if self.loop is not None else set()
        await self._ad_page_phase(
            r, listings, new_keys - between, new_ads=False, first=between, market=market
        )
        await self._catalog_phase(r, listings, lambda l: _key(l) not in new_keys)

    # -- fetch ------------------------------------------------------------------ #

    async def _fetch_phase(self, r: RunResult) -> dict[str, _SourceBatch]:
        out: dict[str, _SourceBatch] = {}
        self._step("search", self._progress_plan()["search"][1], total_is_bound=True)
        for sc in self.config.sources:
            if not sc.enabled:
                r.skipped_sources.append(sc.name)
                log.info("source %s disabled; skipping", sc.name)
                continue
            r.enabled_sources.append(sc.name)
            if self._paused(sc.name):
                r.failed_sources.append(sc.name)
                hours = (self._paused_until[sc.name] - self._now_fn()) / timedelta(hours=1)
                r.errors.append(
                    f"source '{sc.name}' blocked the app; not asking again for {hours:.1f} h"
                )
                continue
            try:
                adapter = self._adapter(sc)
            except Exception as exc:
                r.failed_sources.append(sc.name)
                r.errors.append(f"adapter init for source '{sc.name}': {exc}")
                log.error("adapter init failed for %s: %s", sc.name, exc)
                continue

            try:
                fetched = await adapter.fetch_raw_listings(plan=self._fetch_plan(sc))
            except Exception as exc:
                r.failed_sources.append(sc.name)
                r.errors.append(f"fetch failed for source '{sc.name}': {exc}")
                log.error("fetch failed for %s: %s", sc.name, exc)
                continue

            if isinstance(fetched, FetchResult):
                batch = _SourceBatch(
                    list(fetched.listings),
                    completed=fetched.completed and not fetched.blocked,
                    exhausted=fetched.exhausted,
                    resume=fetched.resume,
                )
                problems = list(fetched.errors)
                for msg in problems:
                    r.warnings.append(f"{sc.name}: {msg}")
                if fetched.blocked:
                    self._paused_until[sc.name] = self._now_fn() + BLOCK_PAUSE
                    r.warnings.append(
                        f"{sc.name}: blocked during fetch; partial results kept"
                    )
            elif isinstance(fetched, list):
                batch, problems = _SourceBatch(fetched), []
            else:  # defensive against rogue adapters
                r.failed_sources.append(sc.name)
                r.errors.append(
                    f"adapter for '{sc.name}' returned unsupported type "
                    f"{type(fetched).__name__}"
                )
                continue

            if not batch.items:
                # A marketplace without a single laptop means the fetch or the
                # page reading broke, never that there is nothing for sale.
                batch.completed = False
                r.failed_sources.append(sc.name)
                r.errors.append(
                    f"source '{sc.name}' returned no listings"
                    + (f": {'; '.join(problems)}" if problems else "")
                )
            elif not batch.completed:
                r.incomplete_sources.append(sc.name)

            out[sc.name] = batch
            r.raw_listings_fetched += len(batch.items)
            log.info("source %s: %d raw listing(s)", sc.name, len(batch.items))
        return out

    def _fetch_plan(self, sc: SourceConfig) -> FetchPlan:
        """What a fetch from ``sc`` needs to know to read only what matters.

        The active profiles' budgets and age limit (a limit applies only if
        every active profile has one), the only cities ads may be from, the
        ads already stored with their dates and where the previous runs'
        scans of older pages stopped.
        """
        ages = [p.filters.max_listing_age_hours for p in self.config.active_profiles]
        oldest_hours = max(ages) if ages and None not in ages else None
        return FetchPlan(
            price_ranges=self._budgets(),
            city_ids=self.config.location.only_city_ids,
            posted_after=(
                None if oldest_hours is None
                else self._now_fn() - timedelta(hours=oldest_hours)
            ),
            known_ads=self._stored_ads(sc.name),
            resume=self._scan_position(sc.name),
            on_page=self._step_done,
        )

    def _budgets(self) -> tuple[PriceRange, ...]:
        """The active profiles' budgets, cheapest first, those that overlap or
        lie close together (:data:`SEPARATE_BUDGETS_GAP_BAM`) joined."""
        budgets = sorted(
            {(p.filters.price_min, p.filters.price_max) for p in self.config.active_profiles},
            key=lambda budget: budget[0] or 0.0,
        )
        joined: list[PriceRange] = []
        for lowest, highest in budgets or [(None, None)]:
            if joined:
                start, end = joined[-1]
                if end is None or (lowest or 0.0) - end < SEPARATE_BUDGETS_GAP_BAM:
                    joined[-1] = (start, None if None in (end, highest) else max(end, highest))
                    continue
            joined.append((lowest, highest))
        return tuple(joined)

    def _stored_ads(self, source: str) -> dict[str, datetime | None]:
        try:
            return self.storage.listing_dates(source)
        except Exception as exc:  # the fetch can do without
            log.warning("stored listing dates for %s unavailable: %s", source, exc)
            return {}

    def _scan_position(self, source: str) -> dict[str, Any] | None:
        try:
            saved = self.storage.get_meta(SCAN_POSITION_KEY.format(source=source))
            position = json.loads(saved) if saved else None
        except Exception as exc:  # a lost position only restarts the scan
            log.warning("scan position for %s unreadable: %s", source, exc)
            return None
        return position if isinstance(position, dict) else None

    def _save_scan_positions(self, r: RunResult, batches: Mapping[str, _SourceBatch]) -> None:
        """Remember where each source's scans of older pages continue."""
        for source_name, batch in batches.items():
            if batch.resume is None:
                continue
            try:
                self.storage.set_meta(
                    SCAN_POSITION_KEY.format(source=source_name),
                    json.dumps(batch.resume, sort_keys=True),
                )
            except Exception as exc:  # the scan restarts from the top instead
                r.warnings.append(f"scan position for '{source_name}' not saved: {exc}")

    def _adapter(self, sc: SourceConfig) -> Any:
        """The check's adapter for ``sc``: made on first use, closed at the end
        of the check, so a source's search and ad pages share one connection
        and one pace."""
        adapter = self._adapters.get(sc.name)
        if adapter is None:
            adapter = self._adapters[sc.name] = self.adapter_factory(self._source(sc))
            limiter, previous = getattr(adapter, "rate_limiter", None), self._limiters.get(sc.name)
            if limiter is not None:
                if previous is not None:
                    limiter.continue_from(previous)
                self._limiters[sc.name] = limiter
        return adapter

    def _source(self, sc: SourceConfig) -> SourceConfig:
        """``sc`` as this check uses it: with the older pages of the checks
        missed since the last one too, and ad pages as far apart as search pages
        once OLX blocked them at a shorter delay (until the app restarts)."""
        older = min(sc.older_pages_per_run * self._checks_due(sc.name), CATCH_UP_PAGES)
        changes: dict[str, Any] = {"older_pages_per_run": older}
        if sc.name in self._slower_ad_pages:
            changes["ad_page_delay_seconds"] = None
        return sc.model_copy(update=changes)

    def _checks_due(self, source: str) -> int:
        """How many checks there was time for since the last whole one, this one
        included; just this one once ``source`` has blocked the app."""
        try:
            last = json.loads(self.storage.get_meta(BREAKS_KEY.format(source=source)) or "{}").get("last_check")
            if last is None or source in self._paused_until:
                return 1
            passed = self._now_fn() - datetime.fromisoformat(last)
        except Exception as exc:  # the check can do without
            log.warning("time of the last check of %s unreadable: %s", source, exc)
            return 1
        return max(1, round(passed / timedelta(minutes=self.config.check_interval_minutes)))

    async def _close_adapters(self) -> None:
        adapters, self._adapters = list(self._adapters.values()), {}
        for adapter in adapters:
            await self._close_adapter(adapter)

    @staticmethod
    async def _close_adapter(adapter: Any) -> None:
        close = getattr(adapter, "aclose", None)
        if callable(close):
            try:
                await close()
            except Exception as exc:  # cleanup must not fail the run
                log.warning("closing source adapter failed: %s", exc)

    # -- parse -------------------------------------------------------------------- #

    def _parse_phase(
        self, r: RunResult, raw_by_source: Mapping[str, Sequence[Any]]
    ) -> Steps[list[Listing]]:
        listings: list[Listing] = []
        for source_name, items in raw_by_source.items():
            sc = self.config.get_source(source_name)
            try:
                pr: ParseResult = yield from self.parser.parse_steps(list(items), sc)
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
    ) -> Steps[tuple[set[ListingKey], dict[ListingKey, tuple[float, float]]]]:
        """Persist the listings; report the new ones and the (old, new) EUR
        prices of those that got cheaper."""
        new_keys: set[ListingKey] = set()
        drops: dict[ListingKey, tuple[float, float]] = {}
        for listing in listings:
            yield
            key = _key(listing)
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
                    drops[key] = (old, listing.effective_price_eur or 0.0)
                    r.price_drops += 1
            else:  # 'unchanged'
                r.unchanged_listings += 1
        return new_keys, drops

    def _unalerted(self, r: RunResult, new_keys: set[ListingKey]) -> set[ListingKey]:
        """The ads still new: this check's, those a check that stopped before
        its alerts had saved, and those still waiting for their page."""
        try:
            stored = self.storage.unalerted_listings()
        except Exception as exc:  # defensive: then only this check's ads are new
            r.warnings.append(f"ads not yet through a check's alerts could not be read: {exc}")
            return set(new_keys)
        carried = stored - new_keys
        if carried:
            log.info("%d ad(s) from earlier checks are still new: their check stopped before "
                     "its alerts, or their page is still to be read", len(carried))
        return new_keys | stored

    def _alerts_done(self, r: RunResult, keys: set[ListingKey]) -> None:
        """The new ads have been through this check's alerts with what their
        page says: no longer new."""
        try:
            self.storage.clear_unalerted(keys)
        except Exception as exc:  # defensive: the next check treats them as new again
            r.warnings.append(f"new ads could not be marked as through the alerts: {exc}")

    def _sweep_phase(self, r: RunResult, batches: Mapping[str, _SourceBatch]) -> None:
        """Deactivate listings that disappeared (PRD §16)."""
        for source_name, batch in batches.items():
            if not batch.completed:
                continue  # a missing listing may be on the page that was lost
            seen = {str(getattr(raw, "listing_id", "") or "") for raw in batch.items} - {""}
            try:
                cutoff = self._given_up_before(source_name)
                if batch.exhausted:
                    cutoff = None  # every ad there is was seen
                elif self._asks_ad_pages(r, source_name):
                    continue  # an unseen ad's own page says whether it is gone
                r.inactive_marked += int(
                    self.storage.mark_missing_inactive(seen, source_name, not_seen_since=cutoff) or 0
                )
            except Exception as exc:  # defensive
                r.warnings.append(f"inactive sweep failed for '{source_name}': {exc}")

    def _asks_ad_pages(self, r: RunResult, source: str) -> bool:
        sc = self.config.get_source(source)
        return (
            sc is not None and sc.enabled and sc.ad_pages_per_run > 0
            and self._page_reader(r, sc) is not None
        )

    def _given_up_before(self, source: str) -> datetime:
        """Ads last seen before this count as gone: :data:`PRESUMED_GONE_AFTER`
        ago, and as much longer as no checks ran since. Call it once in every
        whole check, as it also notes the break before this one."""
        now, key = self._now_fn(), BREAKS_KEY.format(source=source)
        saved = json.loads(self.storage.get_meta(key) or "{}")
        breaks = [tuple(map(datetime.fromisoformat, b)) for b in saved.get("breaks", [])]
        last = datetime.fromisoformat(saved["last_check"]) if "last_check" in saved else now
        if now - last > BREAK_IN_CHECKS:
            breaks.append((last, now))
        cutoff = now - PRESUMED_GONE_AFTER
        recent = []
        for start, end in sorted(breaks, reverse=True):
            if end <= cutoff:
                break
            recent.append((start.isoformat(), end.isoformat()))
            cutoff -= end - start
        self.storage.set_meta(key, json.dumps({"last_check": now.isoformat(), "breaks": recent}))
        return cutoff

    def _restore_given_up(self, r: RunResult) -> None:
        """Once per source: earlier versions gave up every ad unseen for a
        week, though most were still for sale (on 23 December 2026, 13 of 14
        opened). Make them active again; their pages say which ones ended."""
        for sc in self.config.sources:
            key = RESTORED_KEY.format(source=sc.name)
            try:
                if self.storage.get_meta(key) or not self._asks_ad_pages(r, sc.name):
                    continue
                now = self._now_fn()
                restored = self.storage.restore_expired(sc.name, seen_since=now - RESTORE_SEEN_WITHIN)
                self.storage.set_meta(key, now.isoformat())
            except Exception as exc:  # defensive: the next check tries again
                r.warnings.append(f"{sc.name}: ads given up too soon not restored: {exc}")
                continue
            if restored:
                log.info("%s: %d ad(s) given up only for not being seen are active again; "
                         "their pages say which ones ended", sc.name, restored)

    # -- ad pages ------------------------------------------------------------------- #

    def _with_stored_details(self, r: RunResult, listings: Sequence[Listing]) -> Steps[list[Listing]]:
        """Freshly parsed ads with what their own pages said when read earlier.

        A search result carries only some characteristics; without this, the
        next run would forget the CPU an ad page named.
        """
        read = self._read_ad_pages(r, {l.source for l in listings})
        out = []
        for l in listings:
            out.append(self.parser.with_details(l, read.get(l.source, {}).get(l.listing_id)))
            yield
        return out

    def _read_ad_pages(self, r: RunResult, sources: set[str]) -> dict[str, dict[str, AdDetails]]:
        out: dict[str, dict[str, AdDetails]] = {}
        for source in sources:
            try:
                out[source] = self.storage.ad_details(source)
            except Exception as exc:  # defensive: specs then come from the search result alone
                r.warnings.append(f"{source}: stored ad pages could not be read: {exc}")
                out[source] = {}
        return out

    async def _ad_page_phase(
        self,
        r: RunResult,
        listings: Sequence[Listing],
        new_keys: set[ListingKey],
        *,
        new_ads: bool,
        first: set[ListingKey] = frozenset(),
        market: MarketPrices | None = None,
    ) -> tuple[list[Listing], set[ListingKey]]:
        """Read the pages of in-budget ads whose CPU or GPU is unknown or vague.

        The page names them far more often than the search result does. Each
        ad's page is read once, paced like the search requests, within the
        source's budget for the check (:meth:`_PageBudget.pages_left`). A
        check reads new ads' pages (``new_ads``) before its alerts and older
        ads' pages after them, with what is left; the ads in ``first`` before
        the rest, then newest ads first. An ad whose page could not make it a
        deal for any active profile (see :mod:`src.services.best_case`) is
        left out of new ads' pages and comes last among older ads'. Between
        the two come the older ads not seen for :data:`ASK_ITS_PAGE_AFTER`,
        to learn whether they are still for sale: today's deals first, then
        those unseen the longest. While checks run on their own, older ads'
        pages are not read here but left for :meth:`read_waiting_pages`.
        ``market`` is what these ads ask, if already worked out.

        Returns the listings with what their pages said, without those that
        are no longer for sale, and the new ads whose
        page is worth reading but waits for a later check: out of budget, or
        their source blocked or failing.
        """
        out = list(listings)
        position = {_key(l): i for i, l in enumerate(out)}
        read = self._read_ad_pages(r, {sc.name for sc in self.config.sources})
        plans: list[tuple[SourceConfig, Any, list[Listing], int]] = []
        for sc in map(self._source, self.config.sources):
            pages = self._page_budget(sc, new_ads=new_ads).pages_left(sc, new_ads=new_ads)
            if not sc.enabled or pages == 0:
                continue
            if sc.name in r.failed_sources or self._paused(sc.name):
                if not new_ads:
                    continue
                pages = 0  # new ads wait for their source to come back
            adapter = self._page_reader(r, sc)
            if adapter is None:
                continue
            done = read.get(sc.name, {})
            unclear = [
                l for l in out
                if l.source == sc.name
                and (_key(l) in new_keys) == new_ads
                and self._needs_ad_page(l, done)
            ]
            worth = await in_slices(self._could_be_deals(r, unclear, out, market))
            r.ad_pages_ruled_out += len(unclear) - len(worth)
            queue = sorted(worth, key=lambda l: l.posted_at or l.first_seen_at, reverse=True)
            queue.sort(key=lambda l: _key(l) not in first)
            if not new_ads:
                # What is left goes to pages that cannot make a deal: they
                # still name the CPU and GPU the deals page shows.
                kept = {_key(l) for l in worth}
                unseen = [l for l in self._long_unseen(r, sc, out, new_keys) if _key(l) not in kept]
                queue += unseen
                kept |= {_key(l) for l in unseen}
                queue += sorted(
                    (l for l in unclear if _key(l) not in kept),
                    key=lambda l: l.posted_at or l.first_seen_at,
                    reverse=True,
                )
            queue.sort(key=lambda l: self._unreadable[_key(l)])
            plans.append((sc, adapter, queue, pages))
        if not new_ads and self.loop is not None:
            self._waiting_pages = {sc.name: queue[:pages] for sc, _, queue, pages in plans if queue}
            return out, set()
        self._step(
            "ad_pages" if new_ads else "older_ad_pages",
            sum(min(len(queue), pages) for _, _, queue, pages in plans),
        )
        waiting: set[ListingKey] = set()
        for sc, adapter, queue, pages in plans:
            tried = 0
            if queue and pages:
                changed, tried = await self._read_pages(
                    r, sc, adapter, queue[:pages], new_ads=new_ads
                )
                for listing in changed:
                    out[position[_key(listing)]] = listing
            if new_ads:
                waiting.update(_key(l) for l in queue[tried:])
        out = [l for l in out if _key(l) not in r.gone]
        if waiting:
            log.info("%d new ad(s) still wait for their page to be read; they stay new",
                     len(waiting))
        return out, waiting

    def _page_reader(self, r: RunResult, sc: SourceConfig) -> Any | None:
        """The check's adapter for ``sc``, if it reads ad pages."""
        try:
            adapter = self._adapter(sc)
        except Exception as exc:
            r.warnings.append(f"{sc.name}: ad pages not read: {exc}")
            return None
        return adapter if getattr(adapter, "reads_ad_pages", False) else None

    def _page_budget(self, sc: SourceConfig, *, new_ads: bool) -> _PageBudget:
        """What ``sc`` has spent on ad pages since the check started. Older
        ads' pages share the check's budget with new ads' when the check reads
        them itself; read between checks, they have the same again."""
        return self._page_budgets.setdefault((sc.name, new_ads or self.loop is None), _PageBudget())

    def _long_unseen(
        self, r: RunResult, sc: SourceConfig, listings: Sequence[Listing], new_keys: set[ListingKey]
    ) -> list[Listing]:
        """``sc``'s ads not seen for :data:`ASK_ITS_PAGE_AFTER`: those this
        check scores as deals first, then those unseen the longest."""
        before = self._now_fn() - ASK_ITS_PAGE_AFTER
        deals = {
            _key(sl.listing) for pr in r.profile_results for sl in pr.scored
            if sl.final_score >= self._notify_threshold(sl.profile_name)
        }
        unseen = [
            (l.last_seen_at or l.first_seen_at or before, l) for l in listings
            if l.source == sc.name and l.url and _key(l) not in new_keys
        ]
        unseen = [(seen, l) for seen, l in unseen if seen <= before]
        unseen.sort(key=lambda pair: (_key(pair[1]) not in deals, pair[0]))
        return [l for _, l in unseen]

    async def _read_pages(
        self,
        r: RunResult,
        sc: SourceConfig,
        adapter: Any,
        wanted: Sequence[Listing],
        *,
        new_ads: bool,
        go_on: Callable[[], bool] = lambda: True,
    ) -> tuple[list[Listing], int]:
        """Read each ad's page in turn until the budget, the source or ``go_on``
        says stop. An ad that is no longer for sale is marked gone (and in
        ``r.gone``); any other counts as seen now, at the price its page asks.

        Returns the listings whose specs or price a page changed, and how many of
        ``wanted``, from the first, had their page read or failed to; the
        rest were not asked for, or the source refused them.
        """
        changed: list[Listing] = []
        failed = in_a_row = read = asked = 0
        budget = self._page_budget(sc, new_ads=new_ads)
        for listing in wanted:
            if budget.pages_left(sc, new_ads=new_ads) == 0 or not go_on():
                break  # out of time for this check: the rest wait for the next one
            asked += 1
            self._step_done()
            started = self._now_fn()
            try:
                details = await adapter.fetch_ad_details(listing.listing_id, listing.url)
            except BlockedError as exc:
                self._paused_until[sc.name] = self._now_fn() + BLOCK_PAUSE
                r.warnings.append(f"{sc.name}: blocked while reading ad pages; stopped: {exc}")
                if sc.ad_page_delay < sc.delay_between_requests_seconds:
                    self._slower_ad_pages.add(sc.name)
                    slower = (
                        f"{sc.name}: blocked with ad pages {sc.ad_page_delay:g} s apart; they are "
                        f"{sc.delay_between_requests_seconds:g} s apart, as search pages are, "
                        "until the app restarts"
                    )
                    log.warning(slower)
                    r.warnings.append(slower)
                break
            except RateLimitExceeded:
                break
            except Exception as exc:
                budget.spend(self._now_fn() - started)
                failed += 1
                in_a_row += 1
                self._unreadable[_key(listing)] += 1
                log.warning("%s: ad page of %s not read: %s", sc.name, listing.listing_id, exc)
                if in_a_row == 3:  # the page format probably changed: stop asking
                    break
                continue
            budget.spend(self._now_fn() - started)
            in_a_row = 0
            read += 1
            r.ad_pages_read += 1
            del self._unreadable[_key(listing)]
            try:
                self.storage.save_ad_details(details)
                if not details.found:
                    self.storage.mark_gone(listing.source, listing.listing_id)
                    r.gone.add(_key(listing))
                    r.inactive_marked += 1
                    continue
                priced = self.parser.with_price(listing, details.price)
                seen = priced.model_copy(update={"last_seen_at": details.fetched_at})
                self.storage.seen_on_its_page(seen, now=details.fetched_at)
                fresh = self.parser.with_details(seen, details)
                if fresh is not seen:
                    self.storage.update_specs(fresh)
                if fresh is not seen or priced is not listing:
                    changed.append(fresh)
                old = listing.effective_price_eur
                if priced is not listing and old is not None and self._is_price_drop(old, priced):
                    self._note_page_drop(listing, old, priced.effective_price_eur or 0.0)
            except Exception as exc:  # defensive: the listing keeps its earlier specs
                r.warnings.append(f"{sc.name}: ad page of {listing.listing_id} not saved: {exc}")
        self._step_dropped(len(wanted) - asked)
        if failed:
            r.warnings.append(f"{sc.name}: {failed} ad page(s) could not be read")
        log.info(
            "%s: read %d ad page(s), %d changed specs or price, %d no longer for sale; "
            "%d could not make a deal (read last)",
            sc.name, read, len(changed), sum(key[0] == sc.name for key in r.gone),
            r.ad_pages_ruled_out,
        )
        return changed, read + failed

    def _drops_on_pages(self) -> dict[ListingKey, tuple[float, float]]:
        """The price drops read on ads' own pages since the last alerts."""
        try:
            saved = json.loads(self.storage.get_meta(PAGE_DROPS_KEY) or "[]")
            return {(source, listing_id): (old, new) for source, listing_id, old, new in saved}
        except Exception as exc:  # defensive: these drops go unannounced
            log.warning("price drops found on ad pages unreadable: %s", exc)
            return {}

    def _note_page_drop(self, listing: Listing, old_eur: float, new_eur: float) -> None:
        drops = self._drops_on_pages()
        first_old, _ = drops.get(_key(listing), (old_eur, 0.0))
        drops[_key(listing)] = (first_old, new_eur)
        self.storage.set_meta(PAGE_DROPS_KEY, json.dumps([[*key, *drop] for key, drop in drops.items()]))

    def _could_be_deals(
        self, r: RunResult, listings: Sequence[Listing], on_offer: Sequence[Listing], market: MarketPrices | None
    ) -> Steps[list[Listing]]:
        """The listings whose page could make them a deal for some active
        profile, at the prices the ads ``on_offer`` ask; all of them if that
        cannot be worked out."""
        if not listings:
            return []
        bars = [
            ProfileBar(
                profile=p,
                mode=p.mode,
                alert_score=self._notify_threshold(p.name),
            )
            for p in self.config.active_profiles
        ]
        try:
            if market is None:
                gone = yield from self._gone_lately()
                market = yield from market_prices_steps([*on_offer, *gone], self._build_score_provider())
            keep = yield from could_be_a_deal_steps(listings, bars, self.config, market=market, now=self._now_fn())
        except Exception as exc:  # defensive: reading too many pages beats reading none
            r.warnings.append(f"could not tell which ad pages are worth reading: {exc}")
            return list(listings)
        return [l for l in listings if _key(l) in keep]

    def _needs_ad_page(self, listing: Listing, done: Mapping[str, AdDetails]) -> bool:
        """In some active profile's budget, page not read yet, CPU or GPU unclear."""
        if listing.listing_id in done or not listing.url or listing.is_accessory_or_parts:
            return False
        specs = listing.parsed_specs
        # A CPU assumed from the model line may be wrong; one taken from ads
        # for the same exact code is as good as the ad naming it.
        cpu_known = specs.cpu.model and (not specs.cpu.inferred_from or specs.cpu.inferred_exact)
        if cpu_known and specs.gpu.normalized_name:
            return False
        price = listing.price_bam
        if price is None:
            return False
        return any(
            (p.filters.price_min is None or price >= p.filters.price_min)
            and (p.filters.price_max is None or price <= p.filters.price_max)
            for p in self.config.active_profiles
        )

    async def _catalog_phase(
        self, r: RunResult, listings: Sequence[Listing], wanted: Callable[[Listing], bool]
    ) -> None:
        """Look up the exact model codes of ``wanted`` ads in the makers'
        catalogs (:mod:`src.sources.spec_catalog`), those of ads that do not
        name their CPU first, and HP's before others; the borrow phase compares
        the ads with the answers kept. Last come the codes whose answer dates
        from before the app read all it reads now."""
        left = CATALOG_LOOKUPS_PER_RUN - self._catalog_asked
        if left <= 0 or self.catalog_lookup is None:
            return
        icecat = self.config.catalog.icecat_username
        now = self._now_fn()
        try:
            known = self.storage.catalog_answers()
        except Exception as exc:  # defensive: the codes are asked another time
            r.warnings.append(f"catalog answers unreadable: {exc}")
            return
        unnamed: dict[str, bool] = {}  # code -> whether an ad for it leaves its CPU out
        outdated: set[str] = set()
        for listing in listings:
            if not wanted(listing) or listing.is_accessory_or_parts:
                continue
            cpu = listing.parsed_specs.cpu
            cpu_unnamed = not cpu.model or bool(cpu.inferred_from)
            for model in laptop_models(listing.title, listing.description):
                answer = known.get(model.key)
                if not model.exact or not spec_catalog.catalog_for(model.key, icecat=bool(icecat)):
                    continue
                if answer and answer["found"]:
                    if set(spec_catalog.PARTS) <= answer["parts"].keys():
                        continue
                    outdated.add(model.key)
                elif answer and now - datetime.fromisoformat(answer["looked_up_at"]) < CATALOG_RETRY:
                    continue
                unnamed[model.key] = unnamed.get(model.key, False) or cpu_unnamed
        # HP's own list knows nearly every code it is asked, Icecat a third.
        # Stable, so new ads' order is kept.
        codes = sorted(unnamed, key=lambda code: (code in outdated, not unnamed[code], not code.startswith("hp ")))
        refused: set[str] = set()
        async with httpx.AsyncClient(timeout=20.0) as client:
            for code in codes[:left]:
                catalog = spec_catalog.catalog_for(code, icecat=bool(icecat))
                if catalog in refused:
                    continue
                if self._catalog_asked:
                    await asyncio.sleep(spec_catalog.DELAY_SECONDS)
                self._catalog_asked += 1
                answer = await self.catalog_lookup(client, code, icecat_username=icecat)
                if answer is None:  # not this check: its other codes would fail too
                    refused.add(catalog)
                    r.warnings.append(f"{catalog} could not be asked about {code}; a later check asks again")
                    continue
                try:
                    self.storage.save_catalog_answer(
                        code, source=answer.source, found=answer.found, cpu=answer.cpu,
                        gpu=answer.gpu, parts=answer.parts(), facts=answer.facts, looked_up_at=now,
                    )
                except Exception as exc:  # defensive: asked again next check
                    r.warnings.append(f"catalog answer for {code} not saved: {exc}")
                log.info("catalog %s for %s: %s", catalog, code, answer.cpu if answer.found else "not found")

    def _catalog_answers(self) -> dict[str, spec_catalog.CatalogAnswer]:
        """Exact code -> what a catalog said, for the codes a catalog knew."""
        fields = set(spec_catalog.PARTS)
        return {
            code: spec_catalog.CatalogAnswer(
                a["source"], found=True, cpu=a["cpu"], gpu=a["gpu"], facts=dict(a.get("facts") or {}),
                **{k: v for k, v in (a.get("parts") or {}).items() if k in fields},
            )
            for code, a in self.storage.catalog_answers().items() if a["found"]
        }

    def _check_against_makers(
        self, listing: Listing, answers: Mapping[str, spec_catalog.CatalogAnswer], scores: Any, tally: Counter[str],
    ) -> Listing:
        """``listing`` compared with the maker's specs for its laptop, if known
        (:mod:`src.services.catalog_check`); ``tally`` counts what was found."""
        found = maker_specs(listing, answers)
        if found is None:
            return listing
        scoring = self.config.scoring
        hardware, spec = scoring.unknown_hardware_confidence_penalty, scoring.missing_spec_confidence_penalty
        checked = check_against_maker(
            listing, *found, scores=scores,
            missing_costs={"cpu": hardware, "gpu": hardware, "ram": spec, "storage": spec},
        )
        result = checked.parsed_specs.catalog
        if result is not None:
            tally["ads"] += 1
            tally.update(f"took {part}" for part in result.taken)
            tally.update(f"upgraded {part}" for part in result.upgraded)
            tally.update(f"disagree on {part}" for part in result.disagreed)
        return checked

    def _borrow_phase(self, r: RunResult, listings: Sequence[Listing]) -> Steps[list[Listing]]:
        """``listings`` checked against the maker's specs for their laptop
        (:mod:`src.services.catalog_check`), then with the CPU and GPU they
        still leave out taken from other ads for the same laptop (see
        :mod:`src.services.model_inference`).

        Every stored ad that names its hardware is evidence, expired ones too.
        What an earlier check took is worked out again, as the evidence
        changes, and changed specs are saved, so the dashboard shows them.
        """
        try:
            evidence = yield from ModelEvidence.gather_steps((yield from self._evidence_listings(listings)))
            answers = self._catalog_answers()
            scores = self._build_score_provider()
        except Exception as exc:  # defensive: the ads are scored as they are
            log.exception("model evidence not gathered")
            r.warnings.append(f"hardware not taken from other ads: {exc}")
            return list(listings)
        out: list[Listing] = []
        failed = 0
        tally: Counter[str] = Counter()
        for listing in listings:
            yield
            try:
                specs = listing.parsed_specs
                borrowed = (specs.cpu.inferred_from or specs.gpu.inferred_from or specs.ram_channels_from
                            or specs.catalog is not None)
                plain = self.parser.refresh_specs(listing) if borrowed else listing
                checked = self._check_against_makers(plain, answers, scores, tally)
                new = borrow_hardware(checked, evidence)
                if (new.parsed_specs, new.confidence) != (listing.parsed_specs, listing.confidence):
                    self.storage.update_specs(new)
            except Exception as exc:  # borrowing must never cost an ad its score
                failed += 1
                log.warning("hardware of %s not taken from other ads: %s", listing.listing_id, exc)
                new = listing
            out.append(new)
        if failed:
            r.warnings.append(f"hardware of {failed} listing(s) could not be taken from other ads")
        if tally:
            log.info(
                "maker's specs: %d ads checked; %s", tally.pop("ads", 0),
                ", ".join(f"{k} {v}" for k, v in sorted(tally.items())) or "nothing taken, no disagreement",
            )
        return out

    def _evidence_listings(self, listings: Sequence[Listing]) -> Steps[list[Listing]]:
        """Every stored ad, expired ones too, as this check has them."""
        by_key = {_key(l): l for l in (yield from self.storage.all_listings_steps())}
        by_key.update((_key(l), l) for l in listings)
        return list(by_key.values())

    def _stored_listings(
        self, r: RunResult, fetched_keys: set[ListingKey], *, borrow: bool = False
    ) -> Steps[list[Listing]]:
        """Active listings from earlier runs, to be scored again (PRD §15).

        After an update to spec reading, their specs are read again from their
        stored text and page, so the better reading reaches them too, and changed specs
        are saved; with ``borrow``, hardware is then taken from other ads
        again (a check does that for all its ads later). Otherwise their
        stored specs are already what reading and borrowing would give, and
        both are skipped.
        """
        try:
            stored = [l for l in (yield from self.storage.active_listings_steps()) if _key(l) not in fetched_keys]
        except Exception as exc:  # defensive
            r.warnings.append(f"earlier listings could not be re-scored: {exc}")
            return []
        version = parser_version()
        try:
            current = self.storage.get_meta(PARSER_VERSION_KEY) == version
        except Exception:  # defensive: then read them again
            current = False
        if current:
            return stored
        out: list[Listing] = []
        failed = 0
        pages = self._read_ad_pages(r, {l.source for l in stored})
        for listing in stored:
            yield
            try:
                page = pages[listing.source].get(listing.listing_id)
                fresh = self.parser.refresh_specs(self.parser.with_details(listing, page))
                if fresh is not listing:
                    self.storage.update_specs(fresh)
                listing = fresh
            except Exception as exc:  # a re-read must never cost the listing its score
                failed += 1
                log.warning("specs of %s not re-read: %s", listing.listing_id, exc)
            out.append(listing)
        if failed:
            r.warnings.append(f"specs of {failed} earlier listing(s) could not be re-read")
        else:
            try:
                self.storage.set_meta(PARSER_VERSION_KEY, version)
            except Exception as exc:  # defensive: they are read again next check
                r.warnings.append(f"spec reading version not saved: {exc}")
        return (yield from self._borrow_phase(r, out)) if borrow else out

    def _previous_effective_eur(self, listing: Listing) -> float | None:
        """Best comparable EUR price stored from a previous run."""
        try:
            row = self.storage.get_listing(listing.listing_id, listing.source)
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
        return self.config.exchange_rates.to_eur(
            row.get("price_bam"), str(row.get("currency") or "BAM")
        )

    @staticmethod
    def _is_price_drop(old_eur: float, listing: Listing) -> bool:
        new = listing.effective_price_eur
        return new is not None and old_eur > 0 and new < old_eur - 1e-9

    # -- scoring ------------------------------------------------------------------------- #

    def _build_score_provider(self) -> Any:
        if self.score_provider_factory is not None:
            try:
                return self.score_provider_factory()
            except Exception as exc:
                log.warning("score_provider_factory failed: %s", exc)
                return None
        return HardwareScores()

    def _score_phase(
        self, r: RunResult, listings: Sequence[Listing], provider: Any
    ) -> Steps[MarketPrices | None]:
        """Score ``listings`` for every active profile; what ads ask comes back."""
        config = self.config  # settings saved meanwhile count from the next check on
        try:
            self.storage.retire_other_profiles([p.name for p in config.active_profiles])
        except Exception as exc:  # defensive
            r.warnings.append(f"scores of inactive profiles not retired: {exc}")
        market = (yield from self._market_prices(r, listings, provider)) if config.active_profiles else None
        for profile in config.active_profiles:
            try:
                sr: ScoringResult = yield from score_listings_steps(
                    listings, profile, provider, config, now=self._now_fn(), market=market,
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
            yield from self._save_score_history(r, sr, ScoringEngine(profile, app_config=config).weights, provider)
        self._thresholds.clear()
        yield from self._accuracy_phase(r, listings, market)
        return market

    def _market_prices(
        self, r: RunResult, listings: Sequence[Listing], provider: Any
    ) -> Steps[MarketPrices | None]:
        """What ads for such laptops ask, learnt from this check's ads (every
        active one) and those gone lately, so prices are judged against it;
        None judges them by each profile's budget alone."""
        try:
            gone = yield from self._gone_lately()
            market = yield from market_prices_steps([*listings, *gone], provider)
        except Exception as exc:  # defensive: the budget can still judge prices
            r.warnings.append(f"market prices not worked out, prices judged by budget alone: {exc}")
            log.exception("market prices could not be fitted")
            return None
        if market is None:
            log.info(
                "market prices: fewer than %d priced ads with a known CPU, prices judged by budget alone",
                MIN_ADS,
            )
        else:
            log.info(
                "market prices: learnt from %d ads, typical miss ±%.0f%%",
                market.ads, (math.exp(market.typical_miss) - 1.0) * 100.0,
            )
        return market

    def _accuracy_phase(
        self, r: RunResult, listings: Sequence[Listing], market: MarketPrices | None
    ) -> Steps[None]:
        """Once a day: how well ads are read and prices predicted
        (:mod:`src.services.accuracy`), kept for the Logs page, with a warning
        for each figure clearly worse than in the days before."""
        now = self._now_fn()
        try:
            days = json.loads(self.storage.get_meta(ACCURACY_KEY) or "[]")
            if days and now - datetime.fromisoformat(days[-1]["at"]) < ACCURACY_EVERY:
                return
            figures = yield from accuracy.measure_steps(listings, market)
            for name, (usual, today) in accuracy.what_got_worse(
                figures, [day["figures"] for day in days[-ACCURACY_USUAL_DAYS:]]
            ).items():
                r.warnings.append(f"accuracy got worse: {accuracy.FIGURES[name][0]}: {today:.1f}%, usually {usual:.1f}%")
            days.append({"at": now.isoformat(timespec="seconds"), "figures": figures})
            self.storage.set_meta(ACCURACY_KEY, json.dumps(days[-ACCURACY_DAYS_KEPT:]))
            self.storage.set_meta(
                FURTHEST_KEY, json.dumps(accuracy.furthest_from_expected(market, listings), ensure_ascii=False))
        except Exception as exc:  # measuring must never cost a check anything
            r.warnings.append(f"accuracy not measured: {exc}")
            log.exception("accuracy could not be measured")

    def _gone_lately(self) -> Steps[list[Listing]]:
        return self.storage.gone_listings_steps(seen_since=self._now_fn() - PRICES_KEPT_FOR)

    def _save_score_history(
        self, r: RunResult, sr: ScoringResult, weights: Mapping[str, float], provider: Any
    ) -> Steps[None]:
        try:
            self.storage.retire_scores(sr.profile_name, [_key(x.listing) for x in sr.excluded_listings])
        except Exception as exc:  # defensive
            r.warnings.append(f"scores of excluded listings not retired: {exc}")
        provenance = getattr(provider, "provenance", None)
        for sl in sr.scored_listings:
            yield
            origin = provenance(sl.listing) if callable(provenance) else None
            try:
                self.storage.save_score(
                    self._to_domain_score_result(sl, weights, origin), source=sl.listing.source
                )
            except Exception as exc:
                r.warnings.append(
                    f"score history save failed for "
                    f"{sl.listing.source}:{sl.listing.listing_id}: {exc}"
                )

    def _to_domain_score_result(
        self, sl: ScoredListing, weights: Mapping[str, float], hardware_source: str | None
    ) -> ScoreResult:
        """Bridge engine ScoredListing -> domain ScoreResult for storage."""
        from ..models.domain import ComponentScore, FilterOutcome

        components = [
            ComponentScore(
                key=key,
                weight_pct=round(weights[key], 2),
                value=float(value),
                evidence="",
            )
            for key, value in sl.component_scores.items()
            if value is not None and key in weights
        ]
        cpu = sl.component_scores.get("cpu_score")
        gpu = sl.component_scores.get("gpu_score")
        if hardware_source is None:  # an injected provider that does not say
            hardware_source = "none" if cpu is None and gpu is None else "offline_table"
        return ScoreResult(
            listing_id=sl.listing.listing_id,
            profile_name=sl.profile_name,
            final_score=sl.final_score,
            components=components,
            filter_outcome=FilterOutcome(profile_name=sl.profile_name, passed=True),
            cpu_score=cpu,
            gpu_score=gpu,
            performance_score=sl.performance_score,
            hardware_data_source=hardware_source,
            confidence=sl.confidence,
            explanation=" ".join(sl.reasons),
            score_low=sl.score_low,
            score_high=sl.score_high,
            scored_at=self._now_fn(),
        )

    # -- notifications ------------------------------------------------------------------------ #

    def _notification_phase(
        self,
        r: RunResult,
        fetched_keys: set[ListingKey],
        new_keys: set[ListingKey],
        drops: Mapping[ListingKey, tuple[float, float]],
        *,
        dry_run: bool,
    ) -> None:
        cfg = self.config.notification
        read = self._held_alerts(r)
        held = read or {}
        owed_new = {key for key, h in held.items() if h.event_type == "new_deal"}
        # Each listing is announced at most once, for the profile it suits best.
        best_by_key: dict[ListingKey, ScoredListing] = {}
        for pr in r.profile_results:
            for sl in pr.scored:
                key = _key(sl.listing)
                if key not in fetched_keys and key not in held and key not in new_keys:
                    continue
                if sl.final_score < self._notify_threshold(sl.profile_name):
                    continue
                if key not in best_by_key or sl.final_score > best_by_key[key].final_score:
                    best_by_key[key] = sl
        r.deals_above_threshold = sum(1 for key in best_by_key if key in fetched_keys)

        candidates: list[NotificationCandidate] = []
        for key, sl in best_by_key.items():
            if sl.listing.is_accessory_or_parts:
                continue  # accessory/parts ads are never deals (PRD §17)
            if not self._hardware_is_fast_enough(sl):
                continue
            threshold = self._notify_threshold(sl.profile_name)
            drop = drops.get(key)
            if drop is None and key in held and held[key].old_price_eur:
                drop = (held[key].old_price_eur, sl.listing.effective_price_eur or 0.0)
            old_eur, new_eur = drop or (0.0, 0.0)
            pct = (old_eur - new_eur) / old_eur * 100.0 if old_eur else 0.0
            if drop is not None and cfg.notify_price_drops and pct >= cfg.min_price_drop_percent:
                if self._drop_alert_is_recent(sl.listing):
                    continue
                event = "price_drop"
                reason = (
                    f"price dropped {pct:.1f}% (was ~{old_eur:.0f} EUR); score "
                    f"{sl.final_score:.1f} >= {threshold:.1f}"
                )
            elif key in new_keys or key in owed_new or not cfg.notify_only_new_listings:
                if self._already_notified(sl.listing):
                    log.info("already notified about %s:%s", *key)
                    continue
                event = "new_deal"
                is_new = key in new_keys or key in owed_new
                reason = (
                    f"{'new listing' if is_new else 'listing'} above score threshold "
                    f"({sl.final_score:.1f} >= {threshold:.1f})"
                )
            else:
                continue
            if key in held:
                reason += ", held over from an earlier check"
            candidates.append(
                NotificationCandidate(
                    event_type=event,
                    profile_name=sl.profile_name,
                    listing=sl.listing,
                    scored_listing=sl,
                    final_score=sl.final_score,
                    reason_summary=" ".join([f"{reason}.", *sl.reasons]),
                    previous_price_eur=old_eur if event == "price_drop" else None,
                )
            )

        candidates.sort(key=lambda c: c.final_score, reverse=True)
        cap = cfg.max_notifications_per_run
        over_cap, candidates = candidates[cap:], candidates[:cap]
        r.notification_candidates = candidates

        undelivered = self._deliver(r, candidates, dry_run=dry_run)
        if over_cap:
            r.warnings.append(
                f"{len(over_cap)} alert(s) over the per-run cap of {cap}"
                + ("; held for the next check" if undelivered is not None else "")
            )
        # Only a check that sends alerts changes which ones are owed.
        if undelivered is not None and read is not None:
            self._save_held(r, held, candidates, [*over_cap, *undelivered])

    def _deliver(
        self, r: RunResult, candidates: Sequence[NotificationCandidate], *, dry_run: bool
    ) -> list[NotificationCandidate] | None:
        """Send the candidates; return those no channel delivered.

        ``None`` when this check sends nothing at all: a dry run, alerts
        switched off or no notifier.
        """
        cfg = self.config.notification
        if dry_run:
            if candidates:
                log.info("dry-run: %d notification candidate(s) NOT sent", len(candidates))
            return None
        if not cfg.enabled:
            if candidates:
                log.info("notifications disabled; %d candidate(s) not sent", len(candidates))
            return None
        if self.notifier is None:
            if candidates:
                r.warnings.append(
                    "notification candidates generated but no notifier configured"
                )
            return None
        if not candidates:
            return []

        batch = getattr(self.notifier, "notify_batch", None)
        if cfg.batch_notifications and callable(batch):
            return self._send(r, batch, candidates, candidates)
        undelivered: list[NotificationCandidate] = []
        for cand in candidates:
            undelivered += self._send(r, self.notifier.notify, cand, [cand])
        return undelivered

    def _send(
        self,
        r: RunResult,
        dispatch: Callable[[Any], Any],
        payload: Any,
        candidates: Sequence[NotificationCandidate],
    ) -> list[NotificationCandidate]:
        """Dispatch ``payload``; return the candidates no channel delivered."""
        names = ", ".join(f"{c.listing.source}:{c.listing.listing_id}" for c in candidates)
        try:
            outcome = dispatch(payload)
        except Exception as exc:
            r.errors.append(f"notifier failed for {names}: {exc}")
            log.error("notifier error: %s", exc)
            return list(candidates)
        delivered = getattr(outcome, "sent_count", None)
        if delivered is None:  # a plain notifier, which keeps no history itself
            r.notifications_sent += len(candidates)
            for cand in candidates:
                self._log_notification(cand)
            return []
        r.notifications_sent += int(delivered)
        failed = getattr(outcome, "failed", None)
        if failed:
            r.errors.append(f"no notification channel could deliver {names}")
            if isinstance(failed, (list, tuple)):
                return [c for c in candidates if any(c is f for f in failed)]
            return list(candidates)
        for channel in getattr(outcome, "channels_failed", {}):
            r.warnings.append(f"{channel} could not deliver {names}")
        return []

    # -- held alerts ----------------------------------------------------------- #

    def _held_alerts(self, r: RunResult) -> dict[ListingKey, _HeldAlert] | None:
        """Alerts earlier checks owed; ``None`` when they could not be read."""
        try:
            return {
                (row["source"], row["listing_id"]): _HeldAlert(
                    event_type=row.get("event_type") or "new_deal",
                    old_price_eur=row.get("old_price_eur"),
                    held_since=row["held_since"],
                )
                for row in self.storage.held_alerts()
            }
        except Exception as exc:  # defensive: then they stay as they are
            r.warnings.append(f"held alerts could not be read: {exc}")
            return None

    def _save_held(
        self,
        r: RunResult,
        held: Mapping[ListingKey, _HeldAlert],
        attempted: Sequence[NotificationCandidate],
        owed: Sequence[NotificationCandidate],
    ) -> None:
        """Keep the alerts this check owed but did not send, for a later one.

        A held alert that this check did not owe again is dropped: its ad no
        longer qualifies, was announced or is gone. If a profile could not be
        scored, though, held alerts could not all be judged, and only those
        this check tried to send are replaced.
        """
        keep: dict[ListingKey, _HeldAlert] = {}
        if set(r.profiles_executed) != {p.name for p in self.config.active_profiles}:
            tried = {_key(c.listing) for c in attempted}
            keep = {key: h for key, h in held.items() if key not in tried}
        now = self._now_fn().isoformat()
        for cand in owed:
            key = _key(cand.listing)
            before = held.get(key)
            keep[key] = _HeldAlert(
                event_type=cand.event_type,
                old_price_eur=cand.previous_price_eur,
                held_since=before.held_since if before is not None else now,
            )
        if keep == dict(held):
            return
        try:
            self.storage.replace_held_alerts(
                {
                    "source": source,
                    "listing_id": listing_id,
                    "event_type": h.event_type,
                    "old_price_eur": h.old_price_eur,
                    "held_since": h.held_since,
                }
                for (source, listing_id), h in keep.items()
            )
        except Exception as exc:  # defensive: the same alerts are owed next check
            r.warnings.append(f"held alerts not saved: {exc}")

    # -- digest ---------------------------------------------------------------- #

    def _digest_phase(self, r: RunResult) -> None:
        """Send the daily or weekly digest when its time has passed (``digest``)."""
        if r.dry_run:
            return
        cfg = self.config.notification
        now = self._now_fn()
        try:
            raw = self.storage.get_meta(digest.DUE_AFTER_KEY)
            due_after = datetime.fromisoformat(raw) if raw else None
        except Exception as exc:  # defensive: the next check tries again
            r.warnings.append(f"digest state could not be read: {exc}")
            return
        sending = cfg.enabled and cfg.digest.frequency != "off" and self.notifier is not None
        if not sending or due_after is None:
            # Nothing is owed while it is off: once turned on, the first
            # digest comes at its next time, not with the next check.
            self._save_digest_time(r, digest.DUE_AFTER_KEY, now)
            return
        tz = digest.zone(self.config.timezone)
        if not digest.is_due(cfg.digest, now, tz, due_after):
            return
        if set(r.profiles_executed) != {p.name for p in self.config.active_profiles}:
            r.warnings.append("the digest waits for a check that scores every profile")
            return
        send = getattr(self.notifier, "send_digest", None)
        if not callable(send):
            r.warnings.append("the notifier cannot send a digest")
            self._save_digest_time(r, digest.DUE_AFTER_KEY, now)
            return
        sections = digest.pick_deals(
            r.profile_results,
            cfg.digest.deals_per_profile,
            admit=lambda sl: not sl.listing.is_accessory_or_parts
            and self._hardware_is_fast_enough(sl),
        )
        text = format_deal_digest(
            sections, frequency=cfg.digest.frequency, when=now.astimezone(tz)
        )
        try:
            outcome = dict(send(text) or {})
        except Exception as exc:
            r.errors.append(f"digest not sent: {exc}")
            log.error("digest error: %s", exc)
            return
        if not any(outcome.values()):
            r.errors.append(
                "no notification channel could deliver the digest; the next check tries again"
            )
            return
        for channel, ok in outcome.items():
            if not ok:
                r.warnings.append(f"{channel} could not deliver the digest")
        r.digest_sent = True
        self._save_digest_time(r, digest.DUE_AFTER_KEY, now)
        self._save_digest_time(r, digest.SENT_AT_KEY, now)

    def _save_digest_time(self, r: RunResult, key: str, when: datetime) -> None:
        try:
            self.storage.set_meta(key, when.isoformat())
        except Exception as exc:  # defensive: at worst a digest is sent twice
            r.warnings.append(f"digest state not saved: {exc}")

    # -- notification rules (PRD §13, §16) ------------------------------------ #

    def _notify_threshold(self, profile_name: str) -> float:
        if profile_name not in self._thresholds:
            self._thresholds[profile_name] = alert_score(self.config, self.storage, profile_name)
        return self._thresholds[profile_name]

    def _hardware_is_fast_enough(self, sl: ScoredListing) -> bool:
        cfg = self.config.notification
        for key, minimum in (
            ("cpu_score", cfg.minimum_cpu_score),
            ("gpu_score", cfg.minimum_gpu_score),
        ):
            score = sl.component_scores.get(key)
            if minimum is not None and (score is None or score < minimum):
                return False
        return True

    def _already_notified(self, listing: Listing) -> bool:
        """Whether this ad, or an identical earlier one, was announced."""
        check = self.storage.was_notified
        try:
            return check(listing.listing_id, source=listing.source) or any(
                check(dup["listing_id"], source=dup["source"])
                for dup in self.storage.find_duplicates(listing)
            )
        except Exception as exc:  # defensive
            log.warning("notification history check failed: %s", exc)
            return False

    def _drop_alert_is_recent(self, listing: Listing) -> bool:
        """Whether a price drop of this listing was announced within the cooldown."""
        since = self._now_fn() - timedelta(hours=self.config.notification.cooldown_hours)
        try:
            return any(
                row["reason"] == "price_drop"
                and row["source"] == listing.source
                and datetime.fromisoformat(row["sent_at"]) > since
                for row in self.storage.notification_history(listing.listing_id)
            )
        except Exception as exc:  # defensive
            log.warning("notification history check failed: %s", exc)
            return False

    def _log_notification(self, cand: NotificationCandidate) -> None:
        try:
            self.storage.log_notification(
                cand.listing.listing_id,
                cand.profile_name,
                "scheduler",
                cand.final_score,
                cand.listing.price_bam,
                reason=cand.event_type,
                source=cand.listing.source,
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
        try:
            self.storage.log_run(
                RunLogEntry(
                    started_at=r.started_at,
                    finished_at=r.finished_at,
                    status=r.status,
                    listings_fetched=r.raw_listings_fetched,
                    listings_new=r.new_listings,
                    price_changes=r.updated_listings,
                    deals_above_threshold=r.deals_above_threshold,
                    notifications_sent=r.notifications_sent,
                    errors=r.errors + [f"warning: {w}" for w in r.warnings] + _parse_problems(r),
                )
            )
        except Exception as exc:
            r.warnings.append(f"run-log persistence failed: {exc}")

    @staticmethod
    def _new_run_id() -> str:
        return uuid.uuid4().hex[:12]


def _key(listing: Listing) -> ListingKey:
    return (listing.source, listing.listing_id)


def _parse_problems(r: RunResult) -> list[str]:
    """Run-log lines about listings that could not be read (PRD §15, §17)."""
    reasons = Counter(e.reason for e in r.parse_errors)
    return [f"warning: {n} listing(s) skipped: {reason}" for reason, n in reasons.most_common()]


# --------------------------------------------------------------------------- #
# Optional loop helper (thin; intentionally untested - wired in main.py later)
# --------------------------------------------------------------------------- #


def start_loop(  # pragma: no cover - wiring helper
    scheduler: PipelineScheduler,
    *,
    interval_minutes: int | None = None,
):
    """Return a started APScheduler running ``scheduler.run_once`` on interval
    and ``scheduler.read_waiting_pages`` every minute between the runs.

    The first run starts right away; a run that is still going when the next
    one is due delays it instead of overlapping (PRD §4).
    """
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    minutes = interval_minutes or scheduler.config.check_interval_minutes

    async def _job() -> None:
        try:
            await scheduler.run_once()
        except asyncio.CancelledError:
            # The app is closing (PipelineScheduler.stop); the check has logged
            # it. Without this the scheduler logs it as a failed job.
            log.info("check stopped: the app is closing")

    async def _pages_job() -> None:
        with contextlib.suppress(asyncio.CancelledError):  # likewise
            await scheduler.read_waiting_pages()

    sched = AsyncIOScheduler()
    sched.add_job(
        _job,
        "interval",
        minutes=minutes,
        id=LOOP_JOB_ID,
        next_run_time=datetime.now(timezone.utc),
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )
    sched.add_job(
        _pages_job, "interval", minutes=1, id=PAGES_JOB_ID,
        max_instances=1, coalesce=True, misfire_grace_time=None,
    )
    sched.start()
    scheduler.loop = sched
    return sched
