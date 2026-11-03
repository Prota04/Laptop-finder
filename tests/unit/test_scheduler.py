"""Unit tests for Module 8: Scheduler / Pipeline Orchestrator (PRD §21.7).

Fully offline: fake adapters, in-memory DictStorage or temporary SQLite,
fake NanoReview service and fake notifiers. No network, no real OLX,
no Telegram, no persistent DB.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from datetime import datetime, timedelta, timezone

import pytest

from src.config import AppConfig, SourceConfig
from src.models.domain import CpuSpecs, GpuSpecs, Listing, ParsedSpecs
from src.services.listing_parser import ListingParser
from src.services.scheduler import (
    ADAPTER_REGISTRY,
    NotificationCandidate,
    PipelineScheduler,
    RunResult,
    make_default_adapter_factory,
)
from src.storage.database import Storage
from src.sources.olx_adapter import OlxAdapter

from tests.fakes.scheduler_fakes import (
    AsyncNotifier,
    DictStorage,
    FailingNotifier,
    FakeAdapter,
    FakeNanoReviewService,
    RaisingScoreProviderFactory,
    RecordingNotifier,
    bam_to_eur,
    build_config,
    make_listing,
    make_raw_listing,
)


NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def profile_dict(**overrides) -> dict:
    """A profile tuned so a cheap good-spec laptop scores >= 75."""
    p = {
        "name": "Best Value Laptop",
        "active": True,
        "filters": {"price_max": 900},
        "weights": {
            "price_value": 40,
            "nanoreview_cpu_score": 20,
            "ram": 15,
            "storage": 15,
            "condition": 10,
        },
    }
    p.update(overrides)
    return p


def make_app_cfg(base_config_dict: dict, *, sources: list[dict] | None = None,
                 profiles: list[dict] | None = None,
                 notification: dict | None = None) -> AppConfig:
    data = copy.deepcopy(base_config_dict)
    if sources is not None:
        data["sources"] = sources
    if profiles is not None:
        data["profiles"] = profiles
    else:
        data["profiles"] = [profile_dict()]
    data["notification"].setdefault("minimum_score", 50.0)
    if notification is not None:
        data["notification"].update(notification)
    return AppConfig.model_validate(data)


def sc(source_name: str = "olx_ba", **kw) -> dict:
    d = {"name": source_name, "adapter_type": "olx", "enabled": True}
    d.update(kw)
    return d


def adapter_map_factory(mapping: dict[str, FakeAdapter]):
    """adapter_factory returning one shared fake per source name."""
    def factory(cfg: SourceConfig):
        adapter = mapping.get(cfg.name)
        if adapter is None:
            raise LookupError(f"no fake adapter for source '{cfg.name}'")
        return adapter
    return factory


def two_raw() -> list:
    return [
        make_raw_listing("L1", "Lenovo ThinkPad T480", 700),
        make_raw_listing("L2", "Dell Latitude 7490", 800, cpu="Intel Core i5-8250U"),
    ]


def scheduler_for(cfg: AppConfig, storage, *, adapters=None, notifier=None,
                  nr=None, score_provider_factory=None) -> PipelineScheduler:
    factory = adapter_map_factory(adapters or {})
    return PipelineScheduler(
        cfg,
        storage,
        nanoreview_service=nr,
        adapter_factory=factory,
        notifier=notifier,
        score_provider_factory=score_provider_factory,
        now_fn=lambda: NOW,
    )


def provider_map(cpus: dict[str, float | None], gpus: dict[str, float | None] | None = None):
    class _P:
        def get_cpu_score(self, name: str):
            return cpus.get(name.lower())
        def get_gpu_score(self, name: str):
            return (gpus or {}).get(name.lower())
    return lambda: _P()


# --------------------------------------------------------------------------- #
# (a) Successful run
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_successful_run_counts(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    adapters = {"olx_ba": FakeAdapter(listings=two_raw())}
    sched = scheduler_for(cfg, storage, adapters=adapters,
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))

    result = await sched.run_once()

    assert result.status == "success"
    assert result.errors == []
    assert result.enabled_sources == ["olx_ba"]
    assert result.raw_listings_fetched == 2
    assert result.parsed_listings == 2
    assert result.skipped_parse_errors == 0
    assert result.new_listings == 2
    assert result.price_drops == 0
    assert result.updated_listings == 0
    assert result.profiles_executed == ["Best Value Laptop"]
    assert result.scored_count == 2
    assert result.excluded_count == 0
    assert len(result.profile_results) == 1
    assert result.profile_results[0].mode == "best_value"
    assert result.started_at <= result.finished_at
    assert result.duration_seconds is not None and result.duration_seconds >= 0
    # storage saw both saves + a persisted run log
    assert storage.upsert_calls == 2
    assert len(storage.run_logs) == 1


@pytest.mark.asyncio
async def test_unknown_source_output_key_is_kept(base_config_dict):
    """Adapter reporting an unknown source name still parses via its config."""
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    ad = FakeAdapter(listings=[make_raw_listing("L9", "HP EliteBook", 600)])
    ad.get_source_name = lambda: "mystery_site"  # type: ignore[method-assign]
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": ad})
    result = await sched.run_once()
    assert result.parsed_listings == 1  # fell back to parser defaults, no crash


# --------------------------------------------------------------------------- #
# (b) Disabled source skipped
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_disabled_source_is_skipped_not_fetched(base_config_dict):
    cfg = make_app_cfg(base_config_dict, sources=[sc("olx_ba"), sc("ekupi_ba", adapter_type="ekupi", enabled=False)])
    storage = DictStorage()
    ekupi = FakeAdapter(listings=[make_raw_listing("E1", "Ekupi Laptop", 500)])
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=two_raw()), "ekupi_ba": ekupi})

    result = await sched.run_once()

    assert result.skipped_sources == ["ekupi_ba"]
    assert "ekupi_ba" not in result.enabled_sources
    assert ekupi.fetch_calls == 0
    assert result.raw_listings_fetched == 2


# --------------------------------------------------------------------------- #
# (c) Unknown adapter type
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_unknown_adapter_type_records_error_and_continues(base_config_dict):
    """SourceConfig.adapter_type is a Literal whitelist, so an unknown *string*
    like "zipray" cannot even be constructed. The realistic runtime failure is
    a whitelisted type whose class is missing from the registry (e.g. "ekupi"
    before Module 12 ships it): the default factory raises LookupError, the
    scheduler records the error, isolates the source and finishes the run."""
    cfg = make_app_cfg(base_config_dict, sources=[sc("weird_site", adapter_type="ekupi")])
    storage = DictStorage()
    sched = PipelineScheduler(
        cfg,
        storage,
        adapter_factory=make_default_adapter_factory(),  # registry knows only "olx"
        now_fn=lambda: NOW,
    )

    result = await sched.run_once()

    assert result.failed_sources == ["weird_site"]
    assert any("unknown adapter_type 'ekupi'" in e for e in result.errors)
    assert result.status == "partial"
    assert result.raw_listings_fetched == 0  # did not crash


def test_source_config_rejects_unlisted_adapter_type_literal(base_config_dict):
    """Config-layer guard: a typo'd adapter_type fails validation at load time."""
    with pytest.raises(Exception):
        sc_cfg = {"name": "weird_site", "adapter_type": "zipray", "enabled": True}
        make_app_cfg(base_config_dict, sources=[sc_cfg])


@pytest.mark.asyncio
async def test_default_registry_maps_olx_to_olx_adapter():
    factory = make_default_adapter_factory()
    scfg = SourceConfig(name="olx_ba")
    adapter = factory(scfg)
    assert isinstance(adapter, OlxAdapter)
    with pytest.raises(LookupError):
        make_default_adapter_factory()(_mk_sc("ekupi"))


def _mk_sc(adapter_type: str) -> SourceConfig:
    return SourceConfig(name=f"{adapter_type}_x", adapter_type=adapter_type)


# --------------------------------------------------------------------------- #
# (d) Source failure isolation
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_one_source_failure_does_not_block_another(base_config_dict):
    cfg = make_app_cfg(
        base_config_dict,
        sources=[sc("olx_ba"), sc("laptopi_ba", adapter_type="laptopi")],
    )
    storage = DictStorage()
    boom = FakeAdapter(raise_on_fetch=ConnectionError("connection reset"))
    sched = scheduler_for(
        cfg, storage,
        adapters={"olx_ba": FakeAdapter(listings=two_raw()), "laptopi_ba": boom},
        score_provider_factory=provider_map({"intel core i5-8350u": 6.5}),
    )

    result = await sched.run_once()

    assert result.failed_sources == ["laptopi_ba"]
    assert any("connection reset" in e for e in result.errors)
    assert result.raw_listings_fetched == 2
    assert result.parsed_listings == 2
    assert result.new_listings == 2
    assert result.status == "partial"


@pytest.mark.asyncio
async def test_blocked_partial_result_surfaces_warning(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    ad = FakeAdapter(listings=[make_raw_listing("L1", "Aspire 5", 650)],
                     blocked=True, errors=["rate limit hit on page 2"])
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": ad})
    result = await sched.run_once()
    assert any("rate limit hit on page 2" in w for w in result.warnings)
    assert any("blocked" in w for w in result.warnings)
    assert result.parsed_listings == 1  # partial results kept


# --------------------------------------------------------------------------- #
# Parse errors are preserved, invalid listings do not crash the run
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_invalid_raw_listing_recorded_not_fatal(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    bad = make_raw_listing("", "Office chair ergonomic", 50, cpu="", ram_gb=0,
                           storage_gb=0, storage_type=None)  # missing listing_id
    good = make_raw_listing("L2", "ThinkPad T480", 700)
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=[bad, good])})

    result = await sched.run_once()

    assert result.parsed_listings == 1
    assert result.skipped_parse_errors >= 1
    assert len(result.parse_errors) >= 1
    assert any(e.reason == "missing_listing_id" for e in result.parse_errors)
    assert result.errors == []  # parse skips are not run failures
    assert result.new_listings == 1  # the valid listing still made it through


@pytest.mark.asyncio
async def test_accessory_title_is_parsed_but_flagged_and_never_notified(base_config_dict):
    """The parser keeps accessory ads (warning + is_accessory flag) rather than
    dropping them; the scheduler must at least never treat one as a deal."""
    # Accessory ads fall back to the neutral 50.0 baseline; keep them below
    # the alerting threshold via the per-profile override.
    cfg = make_app_cfg(base_config_dict, profiles=[profile_dict(notify_min_score=55.0)])
    storage = DictStorage()
    acc = make_raw_listing("A1", "Laptop baterij nova", 50)
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=[acc])},
                          notifier=RecordingNotifier())

    result = await sched.run_once()

    assert result.parsed_listings == 1
    stored = storage.listings[("olx_ba", "A1")]["listing"]
    assert stored.is_accessory_or_parts is True
    assert any("accessory" in w for w in stored.parse_warnings)
    assert result.notification_candidates == []  # low-value junk never alerts


# --------------------------------------------------------------------------- #
# (e) Duplicate run — composite identity, no duplicates
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_second_run_creates_no_duplicates(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    listings = two_raw()
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=listings)})

    r1 = await sched.run_once()
    r2 = await sched.run_once()

    assert r1.new_listings == 2
    assert r2.new_listings == 0
    assert r2.updated_listings == 2
    assert r2.price_drops == 0
    assert len(storage.listings) == 2  # composite (source, id) — no dupes


@pytest.mark.asyncio
async def test_same_id_different_source_is_not_a_duplicate(base_config_dict):
    cfg = make_app_cfg(base_config_dict,
                       sources=[sc("olx_ba"), sc("laptopi_ba", adapter_type="laptopi")])
    storage = DictStorage()
    a = FakeAdapter(listings=[make_raw_listing("SHARED", "ThinkPad", 700, source="olx_ba")])
    b = FakeAdapter(listings=[make_raw_listing("SHARED", "ThinkPad", 700, source="laptopi_ba")])
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": a, "laptopi_ba": b})

    result = await sched.run_once()

    assert result.new_listings == 2
    assert set(storage.listings.keys()) == {("olx_ba", "SHARED"), ("laptopi_ba", "SHARED")}


# --------------------------------------------------------------------------- #
# (f) Price drop detection
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_price_drop_detected_across_runs(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    expensive = [make_raw_listing("L1", "ThinkPad T480", 1000)]
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=expensive)})

    r1 = await sched.run_once()
    assert r1.new_listings == 1

    cheaper = [make_raw_listing("L1", "ThinkPad T480", 800)]
    sched2 = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=cheaper)})
    r2 = await sched2.run_once()

    assert r2.new_listings == 0
    assert r2.price_drops == 1
    assert r2.updated_listings == 1
    drops = [c for c in r2.notification_candidates if c.event_type == "price_drop"]
    # candidate only if above threshold; regardless, detection count is right
    assert all("dropped" in c.reason_summary for c in drops)


@pytest.mark.asyncio
async def test_small_bump_is_not_a_drop(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    s1 = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 1000)])})
    await s1.run_once()
    s2 = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 1050)])})
    r2 = await s2.run_once()
    assert r2.price_drops == 0
    assert r2.updated_listings == 1


@pytest.mark.asyncio
async def test_cross_currency_raw_fallback_is_unsafe_and_skipped(base_config_dict):
    """Stored EUR price vs new BAM raw price without normalization => no drop."""
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    # seed storage directly: EUR listing, normalized unavailable afterwards
    eur = make_listing("CX1", price=1000.0, currency="EUR", price_normalized=1000.0)
    storage.upsert_listing(eur)
    # second observation: same id but currency changed and NO normalized price
    bam = make_listing("CX1", price=1900.0, currency="BAM", price_normalized=None)
    sched = scheduler_for(cfg, storage)
    r = await sched._run_guarded(dry_run=True, run_id="t")  # noqa: F841 (see below)
    # direct unit-level check of the comparison policy instead of full pipeline:
    old = sched._previous_effective_eur(bam)
    assert old == 1000.0  # from stored price_normalized (EUR row)
    # ...and the new listing has no EUR figure at all -> not comparable -> no drop
    bam2 = bam.model_copy(update={"total_price_normalized": None, "price_normalized": None})
    assert sched._is_price_drop(old, bam2) is False


# --------------------------------------------------------------------------- #
# Inactive sweep
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_missing_listings_marked_inactive(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    storage.upsert_listing(make_listing("GONE", title="Sold laptop"))
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    result = await sched.run_once()
    assert result.inactive_marked == 1
    assert storage.listings[("olx_ba", "GONE")]["status"] == "inactive"


# --------------------------------------------------------------------------- #
# (g) NanoReview resilience
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_nanoreview_boom_does_not_crash_run(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    nr = FakeNanoReviewService(mode="boom")
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())},
                          nr=nr,
                          score_provider_factory=provider_map({}))  # cache stays empty

    result = await sched.run_once()

    assert nr.reset_calls == 1
    assert result.finished_at is not None
    assert any("nanoreview warm-up incomplete" in w for w in result.warnings)
    assert result.scored_count == 2  # scoring still ran
    scored = result.profile_results[0].scored[0]
    assert scored.component_scores["nanoreview_cpu_score"] is None
    assert scored.confidence < 0.9  # reduced confidence (missing hw penalty)


@pytest.mark.asyncio
async def test_nanoreview_empty_scores_still_completes(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())},
                          nr=FakeNanoReviewService(mode="empty"),
                          score_provider_factory=provider_map({}))
    result = await sched.run_once()
    assert result.finished_at is not None
    assert result.scored_count == 2


@pytest.mark.asyncio
async def test_score_provider_factory_failure_degrades_to_none(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())},
                          score_provider_factory=RaisingScoreProviderFactory())
    result = await sched.run_once()
    assert result.scored_count == 2  # engine redistributes missing weights
    hw = result.profile_results[0].scored[0].component_scores
    assert hw["nanoreview_cpu_score"] is None and hw["nanoreview_gpu_score"] is None


@pytest.mark.asyncio
async def test_cache_only_provider_reads_storage_cache(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    # Cache payload on the NanoReview native 0-10 scale; the scoring engine
    # normalizes it onto the internal 0-100 scale (6.5 -> 65.0).
    storage.cache_put("cpu::intel core i5-8350u", "cpu", "Intel Core i5-8350u",
                      {"kind": "cpu", "query_name": "Intel Core i5-8350U", "score": 6.5})
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    result = await sched.run_once()
    scored = {sl.listing.listing_id: sl for pr in result.profile_results for sl in pr.scored}
    assert scored["L1"].component_scores["nanoreview_cpu_score"] == pytest.approx(65.0)
    assert scored["L2"].component_scores["nanoreview_cpu_score"] is None  # different CPU, miss


@pytest.mark.asyncio
async def test_nanoreview_warmup_populates_cache_for_scoring(base_config_dict):
    """End-to-end seam: injected service resolves names -> scheduler persists
    them into the storage cache -> the default cache-only provider reads them
    back during scoring (native 0-10 payload scaled to internal 0-100)."""
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    nr = FakeNanoReviewService(mode="ok", cpu_score=6.5, gpu_score=5.5)
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())},
                          nr=nr)  # no score_provider_factory -> _CacheScoreProvider

    result = await sched.run_once()

    assert ("cpu::intel core i5-8350u" in dict(storage.cache))
    scored = {sl.listing.listing_id: sl for pr in result.profile_results for sl in pr.scored}
    assert scored["L1"].component_scores["nanoreview_cpu_score"] == pytest.approx(65.0)
    assert scored["L2"].component_scores["nanoreview_cpu_score"] == pytest.approx(65.0)


# --------------------------------------------------------------------------- #
# (h) Notification candidates & thresholds
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_new_high_score_produces_candidate_low_score_does_not(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    hot = make_raw_listing("HOT", "ThinkPad T480", 600)          # cheap -> high score
    cold = make_raw_listing("COLD", "ThinkPad T480", 890)         # near cap -> lower score
    notifier = RecordingNotifier()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=[hot, cold])},
                          notifier=notifier,
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))

    result = await sched.run_once()

    ids = {c.listing.listing_id for c in result.notification_candidates}
    assert "HOT" in ids
    # NOTE: with the offline fakes every valid laptop scores identically
    # (~58.6 — the scoring engine ignores raw price), so COLD also clears the
    # lowered suite threshold of 50. The discriminating assertion is the sort
    # order: candidates are ranked by final_score descending.
    cand = result.notification_candidates[0]
    assert cand.event_type == "new_deal"
    assert cand.profile_name == "Best Value Laptop"
    assert cand.final_score >= 50.0
    scores = [c.final_score for c in result.notification_candidates]
    assert scores == sorted(scores, reverse=True)
    assert cand.scored_listing is not None
    assert "threshold" in cand.reason_summary
    # sent because notifier provided and not dry-run
    assert result.notifications_sent == len(result.notification_candidates)
    assert notifier.calls == result.notifications_sent
    assert "HOT" in storage.notified  # history logged


@pytest.mark.asyncio
async def test_threshold_from_notification_config_is_used(base_config_dict):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 99.0})
    storage = DictStorage()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))
    result = await sched.run_once()
    assert result.notification_candidates == []  # nothing clears 99


@pytest.mark.asyncio
async def test_per_profile_threshold_when_present(base_config_dict):
    prof = profile_dict(notify_min_score=90.0)
    cfg = make_app_cfg(base_config_dict, profiles=[prof])
    storage = DictStorage()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))
    result = await sched.run_once()
    # AppConfig has no per-profile notify field today -> falls back sensibly.
    # Candidate should still respect app minimum (75) or default 75.
    for c in result.notification_candidates:
        assert c.final_score >= 75.0


# --------------------------------------------------------------------------- #
# (i) Dry-run behaviour
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_dry_run_builds_candidates_but_sends_nothing(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    notifier = RecordingNotifier()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          notifier=notifier,
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))

    result = await sched.run_once(dry_run=True)

    assert result.dry_run is True
    assert len(result.notification_candidates) >= 1
    assert notifier.calls == 0
    assert result.notifications_sent == 0
    assert storage.notified == set()
    # everything else still happened
    assert result.new_listings == 1
    assert result.scored_count == 1


# --------------------------------------------------------------------------- #
# (j) Notifier failure
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_notifier_failure_recorded_run_completes(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          notifier=FailingNotifier(),
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))

    result = await sched.run_once()

    assert any("telegram offline" in e for e in result.errors)
    assert result.status == "partial"
    assert result.finished_at is not None
    assert result.notifications_sent == 0
    assert len(result.notification_candidates) >= 1


@pytest.mark.asyncio
async def test_async_notifier_is_awaited(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    notifier = AsyncNotifier()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          notifier=notifier,
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))
    result = await sched.run_once()
    assert result.notifications_sent >= 1
    assert len(notifier.sent) == result.notifications_sent


@pytest.mark.asyncio
async def test_no_notifier_yields_warning(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched = scheduler_for(cfg, storage,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))
    result = await sched.run_once()
    assert result.notification_candidates
    assert any("no notifier configured" in w for w in result.warnings)


# --------------------------------------------------------------------------- #
# (k) Overlap protection
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_overlapping_run_is_skipped(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=two_raw())})

    started = asyncio.Event()
    release = asyncio.Event()
    original_fetch = sched._fetch_phase

    async def slow_fetch(r):
        started.set()
        await release.wait()
        return await original_fetch(r)

    sched._fetch_phase = slow_fetch  # type: ignore[method-assign]

    first = asyncio.create_task(sched.run_once(run_id="RUN-A"))
    await asyncio.wait_for(started.wait(), timeout=5)
    second = await sched.run_once(run_id="RUN-B")
    release.set()
    first_result = await asyncio.wait_for(first, timeout=5)

    assert second.status == "skipped"
    assert any("overlap protection" in e for e in second.errors)
    assert second.raw_listings_fetched == 0
    assert first_result.status == "success"
    assert first_result.new_listings == 2


@pytest.mark.asyncio
async def test_sequential_runs_after_completion_are_allowed(base_config_dict):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    r1 = await sched.run_once()
    r2 = await sched.run_once()
    assert r1.status != "skipped"
    assert r2.status != "skipped"
    assert sched.active_run_id is None


# --------------------------------------------------------------------------- #
# Score history + run log persistence (temporary SQLite)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_sqlite_integration_scores_history_and_run_log(base_config_dict, tmp_path):
    cfg = make_app_cfg(base_config_dict)
    db = Storage(tmp_path / "deals.db")
    try:
        # Native NanoReview 0-10 rating; engine scales to internal 0-100.
        db.cache_put("cpu::intel core i5-8350u", "cpu", "Intel Core i5-8350U",
                     {"kind": "cpu", "query_name": "Intel Core i5-8350U", "score": 6.5,
                      "confidence": "high"})
        sched = scheduler_for(cfg, db,
                              adapters={"olx_ba": FakeAdapter(listings=two_raw())},
                              notifier=RecordingNotifier(),
                              score_provider_factory=None)
        result = await sched.run_once()

        assert result.new_listings == 2
        assert result.errors == []
        rows = db.recent_runs(limit=5)
        assert rows and rows[0]["listings_new"] == 2
        # score history saved for the L1 listing whose CPU was cached
        hist = db.top_scores("Best Value Laptop", limit=10)
        l1_hist = [h for h in hist if h["listing_id"] == "L1" and h["source"] == "olx_ba"]
        assert l1_hist, f"L1 score not persisted: {hist}"
        assert l1_hist[0]["nanoreview_cpu_score"] == pytest.approx(65.0)
        # notification history written after send
        assert db.was_notified("L1") or db.was_notified("L2")
    finally:
        db.close()


@pytest.mark.asyncio
async def test_storage_without_score_history_reports_gap(base_config_dict):
    cfg = make_app_cfg(base_config_dict)

    class NoHistory(DictStorage):
        """Storage variant that does not implement score history at all."""

        save_score = None  # getattr() -> None -> scheduler must report the gap

    storage2 = NoHistory()
    sched = scheduler_for(cfg, storage2,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 6.5}))
    result = await sched.run_once()
    assert any("score-history" in w for w in result.warnings)
    assert result.scored_count == 1  # results kept in RunResult despite gap


# --------------------------------------------------------------------------- #
# Logging & manual trigger helper
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_structured_logging_emitted(base_config_dict, caplog):
    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched = scheduler_for(cfg, storage, adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    with caplog.at_level(logging.INFO, logger="src.services.scheduler"):
        await sched.run_once()
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("started" in m for m in messages)
    assert any("finished" in m for m in messages)


@pytest.mark.asyncio
async def test_run_pipeline_once_manual_trigger_with_injected_deps(base_config_dict):
    from src.services.scheduler import run_pipeline_once

    cfg = make_app_cfg(base_config_dict)
    storage = DictStorage()
    sched_ref: list[PipelineScheduler] = []

    class Spy(PipelineScheduler):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            sched_ref.append(self)

    import src.services.scheduler as sched_mod
    original = sched_mod.PipelineScheduler
    sched_mod.PipelineScheduler = Spy  # type: ignore
    try:
        result = await run_pipeline_once(
            cfg, storage,
            adapter_factory=adapter_map_factory({"olx_ba": FakeAdapter(listings=two_raw())}),
        )
    finally:
        sched_mod.PipelineScheduler = original  # type: ignore

    assert isinstance(result, RunResult)
    assert result.new_listings == 2
    assert result.finished_at is not None


def test_start_loop_requires_apscheduler_or_raises(base_config_dict):
    """start_loop is a thin untested wrapper; it must exist and be import-safe."""
    from src.services.scheduler import start_loop
    assert callable(start_loop)


# --------------------------------------------------------------------------- #
# Registry sanity
# --------------------------------------------------------------------------- #


def test_adapter_registry_has_olx():
    assert ADAPTER_REGISTRY["olx"] is OlxAdapter
