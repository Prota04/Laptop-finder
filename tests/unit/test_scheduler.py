"""Unit tests for Module 8: Scheduler / Pipeline Orchestrator (PRD §21.7).

Fully offline: fake adapters, a temporary SQLite database and fake
notifiers. No network, no real OLX, no persistent DB.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from src.config import AppConfig, SourceConfig
from src.models.domain import AdDetails, CpuSpecs, GpuSpecs, Listing, ParsedSpecs
from src.services.listing_parser import ListingParser, parse_specs, spec_confidence
from src.services.scheduler import (
    ACCURACY_KEY,
    ADAPTER_REGISTRY,
    FURTHEST_KEY,
    PARSER_VERSION_KEY,
    NotificationCandidate,
    PipelineScheduler,
    RunResult,
    make_default_adapter_factory,
)
from src.storage.database import Storage
from src.sources.olx_adapter import OlxAdapter

from tests.fakes.score_reads import current_scores
from tests.fakes.scheduler_fakes import (
    FailingNotifier,
    FakeAdapter,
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
            "cpu_score": 20,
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
                  score_provider_factory=None) -> PipelineScheduler:
    factory = adapter_map_factory(adapters or {})
    return PipelineScheduler(
        cfg,
        storage,
        adapter_factory=factory,
        notifier=notifier,
        score_provider_factory=score_provider_factory,
        now_fn=lambda: NOW,
    )


@pytest.fixture()
def db(tmp_path):
    with Storage(tmp_path / "deals.db") as storage:
        yield storage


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
async def test_successful_run_counts(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    adapters = {"olx_ba": FakeAdapter(listings=two_raw())}
    sched = scheduler_for(cfg, db, adapters=adapters,
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))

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
    # both ads saved, and the run logged
    assert db.count_active_listings() == 2
    assert len(db.recent_runs()) == 1


@pytest.mark.asyncio
async def test_unknown_source_output_key_is_kept(base_config_dict, db):
    """Adapter reporting an unknown source name still parses via its config."""
    cfg = make_app_cfg(base_config_dict)
    ad = FakeAdapter(listings=[make_raw_listing("L9", "HP EliteBook", 600)])
    ad.get_source_name = lambda: "mystery_site"  # type: ignore[method-assign]
    sched = scheduler_for(cfg, db, adapters={"olx_ba": ad})
    result = await sched.run_once()
    assert result.parsed_listings == 1  # fell back to parser defaults, no crash


# --------------------------------------------------------------------------- #
# (b) Disabled source skipped
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_disabled_source_is_skipped_not_fetched(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, sources=[sc("olx_ba"), sc("ekupi_ba", adapter_type="ekupi", enabled=False)])
    ekupi = FakeAdapter(listings=[make_raw_listing("E1", "Ekupi Laptop", 500)])
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=two_raw()), "ekupi_ba": ekupi})

    result = await sched.run_once()

    assert result.skipped_sources == ["ekupi_ba"]
    assert "ekupi_ba" not in result.enabled_sources
    assert ekupi.fetch_calls == 0
    assert result.raw_listings_fetched == 2


# --------------------------------------------------------------------------- #
# (c) Unknown adapter type
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_unknown_adapter_type_records_error_and_continues(base_config_dict, db):
    """SourceConfig.adapter_type is a Literal whitelist, so an unknown *string*
    like "zipray" cannot even be constructed. The realistic runtime failure is
    a whitelisted type whose class is missing from the registry (e.g. "ekupi"
    before Module 12 ships it): the default factory raises LookupError, the
    scheduler records the error, isolates the source and finishes the run."""
    cfg = make_app_cfg(base_config_dict, sources=[sc("weird_site", adapter_type="ekupi")])
    sched = PipelineScheduler(
        cfg,
        db,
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
async def test_one_source_failure_does_not_block_another(base_config_dict, db):
    cfg = make_app_cfg(
        base_config_dict,
        sources=[sc("olx_ba"), sc("laptopi_ba", adapter_type="laptopi")],
    )
    boom = FakeAdapter(raise_on_fetch=ConnectionError("connection reset"))
    sched = scheduler_for(
        cfg, db,
        adapters={"olx_ba": FakeAdapter(listings=two_raw()), "laptopi_ba": boom},
        score_provider_factory=provider_map({"intel core i5-8350u": 65.0}),
    )

    result = await sched.run_once()

    assert result.failed_sources == ["laptopi_ba"]
    assert any("connection reset" in e for e in result.errors)
    assert result.raw_listings_fetched == 2
    assert result.parsed_listings == 2
    assert result.new_listings == 2
    assert result.status == "partial"


@pytest.mark.asyncio
async def test_blocked_partial_result_surfaces_warning(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    ad = FakeAdapter(listings=[make_raw_listing("L1", "Aspire 5", 650)],
                     blocked=True, errors=["rate limit hit on page 2"])
    sched = scheduler_for(cfg, db, adapters={"olx_ba": ad})
    result = await sched.run_once()
    assert any("rate limit hit on page 2" in w for w in result.warnings)
    assert any("blocked" in w for w in result.warnings)
    assert result.parsed_listings == 1  # partial results kept


# --------------------------------------------------------------------------- #
# Parse errors are preserved, invalid listings do not crash the run
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_invalid_raw_listing_recorded_not_fatal(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    bad = make_raw_listing("", "Office chair ergonomic", 50, cpu="", ram_gb=0,
                           storage_gb=0, storage_type=None)  # missing listing_id
    good = make_raw_listing("L2", "ThinkPad T480", 700)
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=[bad, good])})

    result = await sched.run_once()

    assert result.parsed_listings == 1
    assert result.skipped_parse_errors >= 1
    assert len(result.parse_errors) >= 1
    assert any(e.reason == "missing_listing_id" for e in result.parse_errors)
    assert result.errors == []  # parse skips are not run failures
    assert result.new_listings == 1  # the valid listing still made it through


@pytest.mark.asyncio
async def test_accessory_title_is_parsed_but_flagged_and_never_notified(base_config_dict, db):
    """The parser keeps accessory ads (warning + is_accessory flag) rather than
    dropping them; the scheduler must at least never treat one as a deal."""
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    acc = make_raw_listing("A1", "Laptop baterij nova", 50, cpu="", ram_gb=0, storage_gb=0)
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=[acc])},
                          notifier=RecordingNotifier())

    result = await sched.run_once()

    assert result.parsed_listings == 1
    (stored,) = db.all_listings()
    assert stored.is_accessory_or_parts is True
    assert any("accessory" in w for w in stored.parse_warnings)
    assert result.notification_candidates == []  # low-value junk never alerts


# --------------------------------------------------------------------------- #
# (e) Duplicate run — composite identity, no duplicates
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_second_run_creates_no_duplicates(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    listings = two_raw()
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=listings)})

    r1 = await sched.run_once()
    r2 = await sched.run_once()

    assert r1.new_listings == 2
    assert r2.new_listings == 0
    assert r2.updated_listings == 0  # the same prices: nothing changed
    assert r2.price_drops == 0
    assert len(db.all_listings()) == 2  # composite (source, id) — no dupes


@pytest.mark.asyncio
async def test_same_id_different_source_is_not_a_duplicate(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict,
                       sources=[sc("olx_ba"), sc("laptopi_ba", adapter_type="laptopi")])
    a = FakeAdapter(listings=[make_raw_listing("SHARED", "ThinkPad", 700, source="olx_ba")])
    b = FakeAdapter(listings=[make_raw_listing("SHARED", "ThinkPad", 700, source="laptopi_ba")])
    sched = scheduler_for(cfg, db, adapters={"olx_ba": a, "laptopi_ba": b})

    result = await sched.run_once()

    assert result.new_listings == 2
    assert {(l.source, l.listing_id) for l in db.all_listings()} == {
        ("olx_ba", "SHARED"), ("laptopi_ba", "SHARED"),
    }


# --------------------------------------------------------------------------- #
# (f) Price drop detection
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_price_drop_detected_across_runs(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    expensive = [make_raw_listing("L1", "ThinkPad T480", 1000)]
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=expensive)})

    r1 = await sched.run_once()
    assert r1.new_listings == 1

    cheaper = [make_raw_listing("L1", "ThinkPad T480", 800)]
    sched2 = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=cheaper)})
    r2 = await sched2.run_once()

    assert r2.new_listings == 0
    assert r2.price_drops == 1
    assert r2.updated_listings == 1
    drops = [c for c in r2.notification_candidates if c.event_type == "price_drop"]
    # candidate only if above threshold; regardless, detection count is right
    assert all("dropped" in c.reason_summary for c in drops)


@pytest.mark.asyncio
async def test_small_bump_is_not_a_drop(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    s1 = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 1000)])})
    await s1.run_once()
    s2 = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 1050)])})
    r2 = await s2.run_once()
    assert r2.price_drops == 0
    assert r2.updated_listings == 1


@pytest.mark.asyncio
async def test_cross_currency_raw_fallback_is_unsafe_and_skipped(base_config_dict, db):
    """Stored EUR price vs new BAM raw price without normalization => no drop."""
    cfg = make_app_cfg(base_config_dict)
    # seed the database directly: EUR listing, normalized unavailable afterwards
    eur = make_listing("CX1", price=1000.0, currency="EUR", price_normalized=1000.0)
    db.upsert_listing(eur)
    # second observation: same id but currency changed and NO normalized price
    bam = make_listing("CX1", price=1900.0, currency="BAM", price_normalized=None)
    sched = scheduler_for(cfg, db)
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
async def test_missing_listings_marked_inactive(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    db.upsert_listing(make_listing("GONE", title="Sold laptop"))
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    result = await sched.run_once()
    assert result.inactive_marked == 1
    assert db.get_listing("GONE", "olx_ba")["status"] == "expired"


# --------------------------------------------------------------------------- #
# (g) Hardware scores from the benchmark table
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_a_check_scores_hardware_from_the_benchmark_table(base_config_dict, db):
    from src.services.hardware_benchmarks import benchmark_score

    sched = scheduler_for(make_app_cfg(base_config_dict), db,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    result = await sched.run_once()
    scored = {sl.listing.listing_id: sl for pr in result.profile_results for sl in pr.scored}
    for listing_id, cpu in (("L1", "Intel Core i5-8350U"), ("L2", "Intel Core i5-8250U")):
        assert scored[listing_id].component_scores["cpu_score"] == benchmark_score("cpu", cpu).score


def test_the_table_provider_says_where_scores_come_from():
    from src.services.scheduler import HardwareScores

    provider = HardwareScores()
    assert provider.get_cpu_score("Mystery Chip 9000") is None

    def listing(cpu: str | None, gpu: str | None = None) -> Listing:
        return make_listing(cpu_name=cpu, gpu_name=gpu)

    assert provider.provenance(listing("Intel Core i5-8250U")) == "offline_table"   # listed
    assert provider.provenance(listing("Intel Core i5 11th Gen")) == "heuristic"    # estimated
    assert provider.provenance(listing("Intel Core i5-8250U", "Intel Core i5-1334U Graphics")) in (
        "offline_table", "heuristic")
    assert provider.provenance(listing("Mystery Chip 9000")) == "none"
    assert provider.provenance(listing(None)) == "none"


@pytest.mark.asyncio
async def test_score_provider_factory_failure_degrades_to_none(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    sched = scheduler_for(cfg, db,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())},
                          score_provider_factory=RaisingScoreProviderFactory())
    result = await sched.run_once()
    assert result.scored_count == 2  # engine redistributes missing weights
    hw = result.profile_results[0].scored[0].component_scores
    assert hw["cpu_score"] is None and hw["gpu_score"] is None


# --------------------------------------------------------------------------- #
# Prices against what ads with the same hardware ask
# --------------------------------------------------------------------------- #


def _price_reasons(result) -> dict[str, str]:
    return {sl.listing.listing_id: sl.reasons[0] for pr in result.profile_results for sl in pr.scored}


@pytest.mark.asyncio
async def test_only_a_profiles_best_ads_are_announced(base_config_dict, db):
    """A share of its ads, so the bar is as high in every profile."""
    cfg = make_app_cfg(base_config_dict, notification={
        "minimum_score": 0.0, "alert_best_percent": 5.0, "max_notifications_per_run": 100})
    notifier = RecordingNotifier()
    ads = [make_raw_listing(f"L{i}", f"ThinkPad T480 i5-8250U 16GB broj {i}", 600 + i) for i in range(60)]
    await sqlite_scheduler(cfg, db, ads, notifier=notifier).run_once()
    assert [c.listing.listing_id for c in notifier.sent] == ["L0", "L1", "L2"]


@pytest.mark.asyncio
async def test_a_check_measures_once_a_day_and_warns(base_config_dict, db):
    ads = [make_raw_listing(f"L{i}", f"ThinkPad T480 i5-8250U 16GB 256GB SSD br {i}", 300 + i) for i in range(30)]
    cfg = make_app_cfg(base_config_dict)
    check = lambda later: sqlite_scheduler(cfg, db, ads, now=NOW + later).run_once()
    kept = lambda: json.loads(db.get_meta(ACCURACY_KEY) or "[]")

    first = await check(timedelta(0))
    assert not [w for w in first.warnings if "accuracy" in w]
    assert len(kept()) == 1 and kept()[0]["figures"]["cpu"] == 100.0
    await check(timedelta(hours=1))
    assert len(kept()) == 1  # measured today

    day = kept()[0]
    db.set_meta(ACCURACY_KEY, json.dumps([{**day, "figures": {"ram": 100.0, "storage": 105.0}}] * 3))
    run = await check(timedelta(days=1))
    assert [w for w in run.warnings if "accuracy" in w] == [
        "accuracy got worse: Ads whose storage is known: 100.0%, usually 105.0%"]
    assert len(kept()) == 4 and json.loads(db.get_meta(FURTHEST_KEY)) is not None


@pytest.mark.asyncio
async def test_a_check_judges_prices_against_its_own_ads(base_config_dict, monkeypatch, db):
    from tests.unit.test_market_price import FixedMarket

    learnt_from: list[list[str]] = []

    def fake_fit(listings, provider):
        learnt_from.append(sorted(l.listing_id for l in listings))
        yield
        return FixedMarket(ratio=0.5)

    monkeypatch.setattr("src.services.scheduler.market_prices_steps", fake_fit)
    sched = scheduler_for(make_app_cfg(base_config_dict), db,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    result = await sched.run_once()
    assert learnt_from == [["L1", "L2"]]  # once per check, from every ad, for all profiles
    for reason in _price_reasons(result).values():
        assert reason.startswith("Strong price:") and "50% below what ads for similar laptops ask" in reason


@pytest.mark.asyncio
async def test_what_ads_gone_lately_asked_still_counts(base_config_dict, monkeypatch, db):
    learnt_from: list[list[str]] = []

    def fake_fit(listings, provider):
        learnt_from.append(sorted(l.listing_id for l in listings))
        yield

    monkeypatch.setattr("src.services.scheduler.market_prices_steps", fake_fit)
    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw()).run_once()
    db.mark_gone("olx_ba", "L2")
    seen = datetime.fromisoformat(db.get_listing("L2", "olx_ba")["last_seen_at"])
    for days in (2, 50):
        await sqlite_scheduler(cfg, db, two_raw()[:1], now=seen + timedelta(days=days)).run_once()
    assert learnt_from == [["L1", "L2"], ["L1", "L2"], ["L1"]]


@pytest.mark.asyncio
async def test_when_the_market_cannot_be_worked_out_the_budget_judges(base_config_dict, monkeypatch, db):
    def broken(listings, provider):
        raise RuntimeError("fit broke")

    monkeypatch.setattr("src.services.scheduler.market_prices_steps", broken)
    sched = scheduler_for(make_app_cfg(base_config_dict), db,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    result = await sched.run_once()
    assert result.scored_count == 2
    assert any("market prices not worked out" in w for w in result.warnings)
    assert not any("similar hardware" in r for r in _price_reasons(result).values())


@pytest.mark.asyncio
async def test_with_too_few_ads_the_budget_judges(base_config_dict, db):
    sched = scheduler_for(make_app_cfg(base_config_dict), db,
                          adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    result = await sched.run_once()
    assert result.scored_count == 2
    assert not any("market" in w for w in result.warnings)
    assert not any("similar hardware" in r for r in _price_reasons(result).values())


# --------------------------------------------------------------------------- #
# (h) Notification candidates & thresholds
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_new_high_score_produces_candidate_low_score_does_not(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    hot = make_raw_listing("HOT", "ThinkPad T480", 600)          # cheap -> high score
    cold = make_raw_listing("COLD", "ThinkPad T480", 890)         # near cap -> lower score
    notifier = RecordingNotifier()
    sched = scheduler_for(cfg, db,
                          adapters={"olx_ba": FakeAdapter(listings=[hot, cold])},
                          notifier=notifier,
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))

    result = await sched.run_once()

    ids = {c.listing.listing_id for c in result.notification_candidates}
    assert "HOT" in ids
    assert "COLD" not in ids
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
    assert db.was_notified("HOT")  # history logged


@pytest.mark.asyncio
async def test_threshold_from_notification_config_is_used(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 99.0})
    sched = scheduler_for(cfg, db,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))
    result = await sched.run_once()
    assert result.notification_candidates == []  # nothing clears 99


@pytest.mark.asyncio
async def test_per_profile_threshold_when_present(base_config_dict, db):
    prof = profile_dict(notify_min_score=90.0)
    cfg = make_app_cfg(base_config_dict, profiles=[prof])
    sched = scheduler_for(cfg, db,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))
    result = await sched.run_once()
    assert result.scored_count == 1
    assert result.notification_candidates == []  # above the app-wide 50, below its own 90


# --------------------------------------------------------------------------- #
# (i) Dry-run behaviour
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_dry_run_builds_candidates_but_sends_nothing(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    notifier = RecordingNotifier()
    sched = scheduler_for(cfg, db,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          notifier=notifier,
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))

    result = await sched.run_once(dry_run=True)

    assert result.dry_run is True
    assert len(result.notification_candidates) >= 1
    assert notifier.calls == 0
    assert result.notifications_sent == 0
    assert not db.was_notified("L1")
    # everything else still happened
    assert result.new_listings == 1
    assert result.scored_count == 1


# --------------------------------------------------------------------------- #
# (j) Notifier failure
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_notifier_failure_recorded_run_completes(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    sched = scheduler_for(cfg, db,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          notifier=FailingNotifier(),
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))

    result = await sched.run_once()

    assert any("notifier offline" in e for e in result.errors)
    assert result.status == "partial"
    assert result.finished_at is not None
    assert result.notifications_sent == 0
    assert len(result.notification_candidates) >= 1


@pytest.mark.asyncio
async def test_no_notifier_yields_warning(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    sched = scheduler_for(cfg, db,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))
    result = await sched.run_once()
    assert result.notification_candidates
    assert any("no notifier configured" in w for w in result.warnings)


# --------------------------------------------------------------------------- #
# (k) Overlap protection
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_overlapping_run_is_skipped(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=two_raw())})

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
async def test_sequential_runs_after_completion_are_allowed(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=two_raw())})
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
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    db = Storage(tmp_path / "deals.db")
    try:
        sched = scheduler_for(cfg, db,
                              adapters={"olx_ba": FakeAdapter(listings=two_raw())},
                              notifier=RecordingNotifier(),
                              score_provider_factory=None)
        result = await sched.run_once()

        assert result.new_listings == 2
        assert result.errors == []
        rows = db.recent_runs(limit=5)
        assert rows and rows[0]["listings_new"] == 2
        # score history saved, with the CPU's score from the benchmark table
        from src.services.hardware_benchmarks import benchmark_score

        hist = current_scores(db, "Best Value Laptop", limit=10)
        l1_hist = [h for h in hist if h["listing_id"] == "L1" and h["source"] == "olx_ba"]
        assert l1_hist, f"L1 score not persisted: {hist}"
        assert l1_hist[0]["cpu_score"] == benchmark_score("cpu", "Intel Core i5-8350U").score
        # notification history written after send
        assert db.was_notified("L1") or db.was_notified("L2")
    finally:
        db.close()


@pytest.mark.asyncio
async def test_a_storage_failure_is_reported_not_skipped(base_config_dict, db, monkeypatch):
    def broken(*a, **k):
        raise AttributeError("'Storage' object has no attribute 'save_score'")

    monkeypatch.setattr(db, "save_score", broken)
    sched = scheduler_for(make_app_cfg(base_config_dict), db,
                          adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                          score_provider_factory=provider_map({"intel core i5-8350u": 65.0}))
    result = await sched.run_once()
    assert any("score history save failed for olx_ba:L1" in w for w in result.warnings)
    assert result.scored_count == 1  # results kept in RunResult all the same


# --------------------------------------------------------------------------- #
# Logging & manual trigger helper
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_structured_logging_emitted(base_config_dict, caplog, db):
    cfg = make_app_cfg(base_config_dict)
    sched = scheduler_for(cfg, db, adapters={"olx_ba": FakeAdapter(listings=two_raw())})
    with caplog.at_level(logging.INFO, logger="src.services.scheduler"):
        await sched.run_once()
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("started" in m for m in messages)
    assert any("finished" in m for m in messages)


def test_start_loop_requires_apscheduler_or_raises(base_config_dict):
    """start_loop is a thin untested wrapper; it must exist and be import-safe."""
    from src.services.scheduler import start_loop
    assert callable(start_loop)


# --------------------------------------------------------------------------- #
# Registry sanity
# --------------------------------------------------------------------------- #


def test_adapter_registry_has_olx():
    assert ADAPTER_REGISTRY["olx"] is OlxAdapter


# --------------------------------------------------------------------------- #
# Regressions: what used to keep deals from ever being announced
# --------------------------------------------------------------------------- #


def sqlite_scheduler(cfg, db, listings, *, notifier=None, now=NOW, **fake) -> PipelineScheduler:
    return PipelineScheduler(
        cfg, db,
        adapter_factory=adapter_map_factory({"olx_ba": FakeAdapter(listings=listings, **fake)}),
        notifier=notifier,
        now_fn=lambda: now,
    )


@pytest.mark.asyncio
async def test_price_drop_is_announced(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    notifier = RecordingNotifier()
    for price in (800, 600):
        result = await sqlite_scheduler(
            cfg, db, [make_raw_listing("L1", "ThinkPad T480", price)], notifier=notifier
        ).run_once()
    assert result.price_drops == 1
    assert [c.event_type for c in notifier.sent] == ["new_deal", "price_drop"]
    assert "dropped 25.0%" in notifier.sent[-1].reason_summary
    assert db.recent_runs()[0]["price_changes"] == 1


@pytest.mark.asyncio
async def test_small_price_drop_is_not_announced(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    for price in (800, 790):  # 1.25 %, below min_price_drop_percent = 5
        result = await sqlite_scheduler(
            cfg, db, [make_raw_listing("L1", "ThinkPad T480", price)], notifier=RecordingNotifier()
        ).run_once()
    assert result.price_drops == 1
    assert result.notification_candidates == []


@pytest.mark.asyncio
async def test_repeated_price_drops_respect_the_cooldown(base_config_dict, db):
    from src.services.notification_service import NotificationService

    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    now = datetime.now(timezone.utc)  # the history is stamped with the real time
    events = []
    for price in (800, 700, 600):
        result = await sqlite_scheduler(
            cfg, db, [make_raw_listing("L1", "ThinkPad T480", price)],
            notifier=NotificationService(cfg, db), now=now,
        ).run_once()
        events.append([c.event_type for c in result.notification_candidates])
    assert events == [["new_deal"], ["price_drop"], []]


@pytest.mark.asyncio
async def test_notification_history_is_written_once(base_config_dict, db):
    from src.services.notification_service import NotificationService

    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    result = await sqlite_scheduler(
        cfg, db, [make_raw_listing("L1", "ThinkPad T480", 600)],
        notifier=NotificationService(cfg, db),
    ).run_once()
    assert result.notifications_sent == 1
    assert [h["channel"] for h in db.notification_history("L1")] == ["console"]


@pytest.mark.asyncio
async def test_undelivered_notification_is_not_counted_as_sent(base_config_dict, db):
    from src.services.notification_service import NotificationService

    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    result = await sqlite_scheduler(
        cfg, db, [make_raw_listing("L1", "ThinkPad T480", 600)],
        notifier=NotificationService(cfg, db, channels=["email"]),
    ).run_once()
    assert result.notifications_sent == 0
    assert any("no notification channel" in e for e in result.errors)


@pytest.mark.asyncio
async def test_batch_mode_sends_one_summary(base_config_dict, db, caplog):
    from src.services.notification_service import NotificationService

    cfg = make_app_cfg(
        base_config_dict, notification={"minimum_score": 0.0, "batch_notifications": True}
    )
    with caplog.at_level(logging.INFO, logger="olx_tracker.notifier"):
        result = await sqlite_scheduler(
            cfg, db, two_raw(), notifier=NotificationService(cfg, db)
        ).run_once()
    assert result.notifications_sent == 2
    assert caplog.text.count("deal notification") == 1
    assert "2 OLX deals found" in caplog.text


def capped(base_config_dict, cap: int = 1, **notification):
    return make_app_cfg(
        base_config_dict,
        notification={"minimum_score": 0.0, "max_notifications_per_run": cap, **notification},
    )


def held_ids(db) -> list[str]:
    return [h["listing_id"] for h in db.held_alerts()]


@pytest.mark.asyncio
async def test_alerts_over_the_cap_are_sent_by_the_next_check(base_config_dict, db):
    cfg = capped(base_config_dict)
    notifier = RecordingNotifier()
    first = await sqlite_scheduler(cfg, db, two_raw(), notifier=notifier).run_once()
    assert len(notifier.sent) == 1
    (waiting,) = held_ids(db)
    assert waiting != notifier.sent[0].listing.listing_id
    assert any("over the per-run cap of 1; held for the next check" in w for w in first.warnings)

    # Nothing is new in the next check, yet the held deal is announced.
    second = await sqlite_scheduler(cfg, db, two_raw(), notifier=notifier).run_once()
    assert second.new_listings == 0
    assert [c.listing.listing_id for c in second.notification_candidates] == [waiting]
    assert second.notification_candidates[0].event_type == "new_deal"
    assert "held over from an earlier check" in second.notification_candidates[0].reason_summary
    assert held_ids(db) == []

    third = await sqlite_scheduler(cfg, db, two_raw(), notifier=notifier).run_once()
    assert third.notification_candidates == []
    assert len(notifier.sent) == 2


@pytest.mark.asyncio
async def test_held_alerts_wait_behind_better_deals(base_config_dict, db):
    cfg = capped(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw(), notifier=RecordingNotifier()).run_once()
    (waiting,) = held_ids(db)
    # A new, cheaper deal takes the only slot; the held one waits on.
    cheap = make_raw_listing("L3", "Lenovo ThinkPad T490", 300)
    result = await sqlite_scheduler(
        cfg, db, [*two_raw(), cheap], notifier=RecordingNotifier()
    ).run_once()
    assert [c.listing.listing_id for c in result.notification_candidates] == ["L3"]
    assert held_ids(db) == [waiting]


@pytest.mark.asyncio
async def test_held_alert_is_sent_while_its_ad_is_listed_but_not_fetched(base_config_dict, db):
    cfg = capped(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw(), notifier=RecordingNotifier()).run_once()
    (waiting,) = held_ids(db)
    other = next(raw for raw in two_raw() if raw.listing_id != waiting)
    # A partial read: the held ad was not on the pages read, but is still listed.
    result = await sqlite_scheduler(
        cfg, db, [other], notifier=RecordingNotifier(), errors=["page 2 failed"]
    ).run_once()
    assert [c.listing.listing_id for c in result.notification_candidates] == [waiting]
    assert result.deals_above_threshold == 1  # counts only what this check read
    assert held_ids(db) == []


@pytest.mark.asyncio
async def test_held_alert_of_a_sold_laptop_is_dropped(base_config_dict, db):
    cfg = capped(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw(), notifier=RecordingNotifier()).run_once()
    (waiting,) = held_ids(db)
    other = next(raw for raw in two_raw() if raw.listing_id != waiting)
    result = await sqlite_scheduler(cfg, db, [other], notifier=RecordingNotifier()).run_once()
    assert result.inactive_marked == 1
    assert result.notification_candidates == []
    assert held_ids(db) == []


# --------------------------------------------------------------------------- #
# A check stopped partway, as when the app is closed during it
# --------------------------------------------------------------------------- #


class HangingPages(FakeAdapter):
    """Searches, then hangs on its first ad page."""

    reads_ad_pages = True

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.reading = asyncio.Event()

    async def fetch_ad_details(self, listing_id: str, url: str) -> AdDetails:
        self.reading.set()
        await asyncio.Event().wait()
        raise AssertionError("never reached")


class PagesBeforeAlerts(FakeAdapter):
    """Records each ad page read and how many alerts had gone out by then."""

    reads_ad_pages = True

    def __init__(self, *args, notifier: RecordingNotifier, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.notifier = notifier
        self.read: list[tuple[str, int]] = []

    async def fetch_ad_details(self, listing_id: str, url: str) -> AdDetails:
        self.read.append((listing_id, len(self.notifier.sent)))
        return AdDetails(source="olx_ba", listing_id=listing_id, fetched_at=NOW)


async def stop_during_ad_pages(cfg, db, listings, notifier) -> None:
    """Run a check that saves ``listings`` and stop it at its first ad page."""
    adapter = HangingPages(listings=listings)
    sched = PipelineScheduler(cfg, db, adapter_factory=adapter_map_factory({"olx_ba": adapter}),
                              notifier=notifier, now_fn=lambda: NOW)
    task = asyncio.create_task(sched.run_once())
    await adapter.reading.wait()
    await sched.stop()
    assert task.cancelled()


def vague_thinkpad():
    """An ad whose page is worth reading: no CPU named, within the budget."""
    return make_raw_listing("L1", "Lenovo ThinkPad T480", 700, cpu=None)


@pytest.mark.asyncio
async def test_a_stopped_check_is_recorded_as_interrupted(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    await stop_during_ad_pages(cfg, db, [vague_thinkpad()], RecordingNotifier())
    (run,) = db.recent_runs()
    assert run["status"] == "interrupted"
    assert run["listings_new"] == 1
    assert "stopped before it finished" in run["errors_json"]


@pytest.mark.asyncio
async def test_the_ads_of_a_stopped_check_are_new_in_the_next_one(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    notifier = RecordingNotifier()
    await stop_during_ad_pages(cfg, db, [vague_thinkpad()], notifier)
    assert notifier.sent == []
    assert db.unalerted_listings() == {("olx_ba", "L1")}

    # The next check's search does not reach the ad (it stops before its page),
    # yet the ad is new there: its page is read before the alerts, and it is alerted.
    other = make_raw_listing("L2", "Dell Latitude 7490", 800)
    adapter = PagesBeforeAlerts(listings=[other], errors=["page 2 failed"], notifier=notifier)
    sched = PipelineScheduler(cfg, db, adapter_factory=adapter_map_factory({"olx_ba": adapter}),
                              notifier=notifier, now_fn=lambda: NOW)
    second = await sched.run_once()
    assert second.new_listings == 1  # L2: only ads saved by this check count as found new
    assert adapter.read == [("L1", 0)]
    alerted = {c.listing.listing_id: c for c in notifier.sent}
    assert set(alerted) == {"L1", "L2"}
    assert alerted["L1"].event_type == "new_deal"
    assert "new listing above score threshold" in alerted["L1"].reason_summary
    assert db.unalerted_listings() == set()


@pytest.mark.asyncio
async def test_a_check_that_gets_through_its_alerts_leaves_no_ad_new(base_config_dict, db):
    # An ad under the alert score when first seen is not alerted as new later,
    # once it qualifies: that is a listing, no longer a new one.
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 99.0})
    notifier = RecordingNotifier()
    await sqlite_scheduler(cfg, db, two_raw(), notifier=notifier).run_once()
    assert notifier.sent == [] and db.unalerted_listings() == set()

    lower = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    result = await sqlite_scheduler(lower, db, two_raw(), notifier=notifier).run_once()
    assert result.notification_candidates == []


@pytest.mark.asyncio
async def test_stop_without_a_check_in_progress_does_nothing(base_config_dict, db):
    sched = sqlite_scheduler(make_app_cfg(base_config_dict), db, two_raw())
    await sched.stop()
    result = await sched.run_once()
    await sched.stop()
    assert result.status == "success"


@pytest.mark.asyncio
async def test_held_alert_that_no_longer_qualifies_is_dropped(base_config_dict, db):
    await sqlite_scheduler(
        capped(base_config_dict), db, two_raw(), notifier=RecordingNotifier()
    ).run_once()
    assert len(held_ids(db)) == 1
    stricter = capped(base_config_dict, minimum_score=99.0)
    result = await sqlite_scheduler(stricter, db, two_raw(), notifier=RecordingNotifier()).run_once()
    assert result.notification_candidates == []
    assert held_ids(db) == []


@pytest.mark.asyncio
async def test_dry_run_and_switched_off_alerts_leave_held_alerts_alone(base_config_dict, db):
    await sqlite_scheduler(
        capped(base_config_dict), db, two_raw(), notifier=RecordingNotifier()
    ).run_once()
    (waiting,) = held_ids(db)
    dry = await sqlite_scheduler(
        capped(base_config_dict), db, [make_raw_listing("L3", "ThinkPad T490", 300), *two_raw()],
        notifier=RecordingNotifier(),
    ).run_once(dry_run=True)
    assert any(w.endswith("over the per-run cap of 1") for w in dry.warnings)
    off = capped(base_config_dict, enabled=False)
    await sqlite_scheduler(off, db, two_raw(), notifier=RecordingNotifier()).run_once()
    assert held_ids(db) == [waiting]


@pytest.mark.asyncio
async def test_undelivered_alert_is_sent_by_a_later_check(base_config_dict, db):
    from src.services.notification_service import NotificationService

    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    raw = [make_raw_listing("L1", "ThinkPad T480", 600)]
    failed = await sqlite_scheduler(
        cfg, db, raw, notifier=NotificationService(cfg, db, channels=["email"])
    ).run_once()
    assert failed.notifications_sent == 0
    assert held_ids(db) == ["L1"]

    sent = await sqlite_scheduler(cfg, db, raw, notifier=NotificationService(cfg, db)).run_once()
    assert sent.notifications_sent == 1
    assert held_ids(db) == []


@pytest.mark.asyncio
async def test_notifier_crash_holds_the_alert(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    raw = [make_raw_listing("L1", "ThinkPad T480", 600)]
    await sqlite_scheduler(cfg, db, raw, notifier=FailingNotifier()).run_once()
    assert held_ids(db) == ["L1"]


@pytest.mark.asyncio
async def test_held_price_drop_keeps_the_price_it_fell_from(base_config_dict, db):
    cheap = lambda price: [  # noqa: E731
        make_raw_listing("L1", "Lenovo ThinkPad T480", price),
        make_raw_listing("L2", "Dell Latitude 7490", price, cpu="Intel Core i5-8250U"),
    ]
    await sqlite_scheduler(capped(base_config_dict, cap=5), db, cheap(800),
                           notifier=RecordingNotifier()).run_once()
    cfg = capped(base_config_dict)
    first = await sqlite_scheduler(cfg, db, cheap(600), notifier=RecordingNotifier()).run_once()
    assert [c.event_type for c in first.notification_candidates] == ["price_drop"]
    (held,) = db.held_alerts()
    assert held["event_type"] == "price_drop"
    assert held["old_price_eur"] == pytest.approx(bam_to_eur(800), abs=0.01)

    second = await sqlite_scheduler(cfg, db, cheap(600), notifier=RecordingNotifier()).run_once()
    (cand,) = second.notification_candidates
    assert (cand.listing.listing_id, cand.event_type) == (held["listing_id"], "price_drop")
    assert "dropped 25.0%" in cand.reason_summary
    assert held_ids(db) == []


@pytest.mark.asyncio
async def test_held_alerts_survive_a_profile_that_could_not_be_scored(
    base_config_dict, db, monkeypatch
):
    import src.services.scheduler as scheduler_module

    cfg = capped(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw(), notifier=RecordingNotifier()).run_once()
    (waiting,) = held_ids(db)

    def broken(*_a, **_k):
        raise RuntimeError("scoring broke")

    monkeypatch.setattr(scheduler_module, "score_listings_steps", broken)
    result = await sqlite_scheduler(cfg, db, two_raw(), notifier=RecordingNotifier()).run_once()
    assert result.notification_candidates == []
    assert held_ids(db) == [waiting]


@pytest.mark.asyncio
async def test_listing_below_one_profiles_threshold_can_pass_anothers(base_config_dict, db):
    strict = profile_dict(name="Strict", notify_min_score=95.0)
    relaxed = profile_dict(name="Relaxed", notify_min_score=10.0)
    cfg = make_app_cfg(
        {**base_config_dict, "scoring": {"default_profile": "Strict"}}, profiles=[strict, relaxed]
    )
    result = await sqlite_scheduler(
        cfg, db, [make_raw_listing("L1", "ThinkPad T480", 600)], notifier=RecordingNotifier()
    ).run_once()
    assert [c.profile_name for c in result.notification_candidates] == ["Relaxed"]


@pytest.mark.asyncio
async def test_minimum_hardware_score_is_respected(base_config_dict, tmp_path):
    for minimum, expected in ((60.0, 1), (70.0, 0)):
        cfg = make_app_cfg(
            base_config_dict,
            notification={"minimum_score": 0.0, "minimum_cpu_score": minimum},
        )
        with Storage(tmp_path / f"deals-{minimum:.0f}.db") as db:
            result = await scheduler_for(
                cfg, db,
                adapters={"olx_ba": FakeAdapter(listings=[make_raw_listing("L1", "T480", 600)])},
                notifier=RecordingNotifier(),
                score_provider_factory=provider_map({"intel core i5-8350u": 65.0}),
            ).run_once()
        assert len(result.notification_candidates) == expected


@pytest.mark.asyncio
async def test_seen_listing_can_be_announced_when_allowed(base_config_dict, db):
    listing = [make_raw_listing("L1", "ThinkPad T480", 600)]
    strict = make_app_cfg(base_config_dict, notification={"minimum_score": 99.0})
    await sqlite_scheduler(strict, db, listing, notifier=RecordingNotifier()).run_once()

    for only_new, expected in ((True, 0), (False, 1)):
        cfg = make_app_cfg(
            base_config_dict,
            notification={"minimum_score": 0.0, "notify_only_new_listings": only_new},
        )
        result = await sqlite_scheduler(cfg, db, listing, notifier=RecordingNotifier()).run_once()
        assert len(result.notification_candidates) == expected


@pytest.mark.asyncio
async def test_ad_announced_for_one_profile_is_not_announced_for_another(base_config_dict, db):
    listing = [make_raw_listing("L1", "ThinkPad T480", 600)]

    def only(name: str) -> AppConfig:
        return make_app_cfg(
            {**base_config_dict, "scoring": {"default_profile": name}},
            profiles=[profile_dict(name=name)],
            notification={"minimum_score": 0.0, "notify_only_new_listings": False},
        )

    first = await sqlite_scheduler(only("Office"), db, listing, notifier=RecordingNotifier()).run_once()
    assert [c.profile_name for c in first.notification_candidates] == ["Office"]
    second = await sqlite_scheduler(only("Gaming"), db, listing, notifier=RecordingNotifier()).run_once()
    assert second.notification_candidates == []


@pytest.mark.asyncio
async def test_repost_of_an_announced_ad_is_not_announced_again(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    for listing_id, title in (("L1", "ThinkPad T480"), ("L2", "Thinkpad T480!")):
        result = await sqlite_scheduler(
            cfg, db, [make_raw_listing(listing_id, title, 600)], notifier=RecordingNotifier()
        ).run_once()
        assert result.new_listings == 1
    assert result.notification_candidates == []


@pytest.mark.asyncio
async def test_hardware_scores_and_their_origin_are_saved(base_config_dict, db):
    from src.services.hardware_benchmarks import benchmark_score

    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, [make_raw_listing("L1", "ThinkPad T480", 600)]).run_once()
    stored = current_scores(db, "Best Value Laptop")[0]
    match = benchmark_score("cpu", "Intel Core i5-8350U")
    assert stored["cpu_score"] == match.score
    assert stored["hardware_data_source"] == ("offline_table" if match.tier == "exact" else "heuristic")


@pytest.mark.asyncio
async def test_no_listings_is_not_a_success(base_config_dict, db):
    result = await sqlite_scheduler(
        make_app_cfg(base_config_dict), db, [], errors=["page not recognised"]
    ).run_once()
    assert result.status != "success"
    assert "page not recognised" in db.recent_runs()[0]["errors_json"]


@pytest.mark.asyncio
async def test_partial_fetch_expires_nothing(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw()).run_once()
    result = await sqlite_scheduler(cfg, db, two_raw()[:1], errors=["page 2 lost"]).run_once()
    assert result.status == "partial"
    assert result.inactive_marked == 0
    assert db.count_active_listings() == 2


@pytest.mark.asyncio
async def test_listing_pushed_off_the_first_pages_stays_active(base_config_dict, db):
    class FirstPages(FakeAdapter):
        async def fetch_raw_listings(self, **kw):
            fetched = await super().fetch_raw_listings(**kw)
            fetched.exhausted = False
            return fetched

    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw()).run_once()
    today = datetime.now(timezone.utc)
    # The second ad is not seen again. The app is off from day 1 to day 10,
    # which does not count towards the week after which it is given up.
    active = {}
    for hours in (0, 24, *range(240, 432, 12)):
        now = today + timedelta(hours=hours)
        await PipelineScheduler(
            cfg, db, now_fn=lambda: now,
            adapter_factory=adapter_map_factory({"olx_ba": FirstPages(listings=two_raw()[:1])}),
        ).run_once()
        active[hours] = db.count_active_listings()
    assert active[240] == active[372] == 2
    assert active[396] == 1  # 7.5 days with checks


class PlanRecorder(FakeAdapter):
    """Remembers each fetch plan; reports ``resume`` as its scan position."""

    def __init__(self, *args, resume=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.plans: list = []
        self.resume = resume

    async def fetch_raw_listings(self, *, plan=None, **kw):
        self.plans.append(plan)
        fetched = await super().fetch_raw_listings(**kw)
        fetched.resume = self.resume
        return fetched


@pytest.mark.asyncio
async def test_fetch_plan_covers_the_active_profiles(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, profiles=[
        profile_dict(filters={
            "price_min": 400, "price_max": 1100, "max_listing_age_hours": 72}),
        profile_dict(name="Work", filters={
            "price_min": 1500, "price_max": 2500, "max_listing_age_hours": 240}),
        profile_dict(name="Off", active=False, filters={"price_max": 9000}),
    ])
    adapter = PlanRecorder(listings=two_raw())
    sched = scheduler_for(cfg, db, adapters={"olx_ba": adapter})
    await sched.run_once()
    await sched.run_once()
    first, second = adapter.plans
    assert first.price_ranges == ((400, 1100), (1500, 2500))
    assert first.posted_after == NOW - timedelta(hours=240)
    assert first.known_ads == {}
    assert set(second.known_ads) == {"L1", "L2"}


@pytest.mark.parametrize("budgets, searched", [
    ([(1500, 2500), (300, 800)], ((300, 800), (1500, 2500))),
    ([(300, 800), (700, 1200), (400, 500)], ((300, 1200),)),
    ([(300, 1000), (1001, 2000)], ((300, 2000),)),  # a second search costs more than it saves
    ([(None, 400), (1500, None)], ((None, 400), (1500, None))),
    ([(300, 800), (None, None)], ((None, None),)),
    ([(1500, 2500), (1600, None)], ((1500, None),)),
])
def test_only_budgets_with_a_gap_are_searched_separately(base_config_dict, db, budgets, searched):
    profiles = [
        profile_dict(name=f"P{i}" if i else "Best Value Laptop", filters={
            key: value for key, value in (("price_min", lo), ("price_max", hi)) if value is not None
        })
        for i, (lo, hi) in enumerate(budgets)
    ]
    sched = scheduler_for(make_app_cfg(base_config_dict, profiles=profiles), db)
    assert sched._budgets() == searched
    # The progress bar allows for each search's newest pages.
    sc = sched.config.sources[0]
    assert sched._progress_plan()["search"][1] == sc.max_pages * len(searched) + sc.older_pages_per_run


@pytest.mark.parametrize("off, pages", [(timedelta(minutes=9), 2), (timedelta(hours=1), 12), (timedelta(days=7), 20)])
def test_after_a_break_a_check_reads_the_older_pages_it_missed(base_config_dict, db, off, pages):
    db.set_meta("check_breaks:olx_ba", json.dumps({"last_check": (NOW - off).isoformat(), "breaks": []}))
    sched = scheduler_for(make_app_cfg(base_config_dict), db)
    sc = sched.config.sources[0]
    assert (sched.config.check_interval_minutes, sc.older_pages_per_run) == (10, 2)
    assert sched._source(sc).older_pages_per_run == pages
    sched._paused_until["olx_ba"] = NOW  # OLX has blocked the app before
    assert sched._source(sc).older_pages_per_run == 2


@pytest.mark.asyncio
async def test_fetch_plan_has_the_dates_the_last_run_read(base_config_dict, db):
    posted, renewed = NOW - timedelta(days=5), NOW - timedelta(hours=1)
    ads = two_raw()  # L2 has no date
    ads[0].fields["posted_text"] = posted.isoformat()
    adapter = PlanRecorder(listings=ads)
    sched = scheduler_for(make_app_cfg(base_config_dict), db, adapters={"olx_ba": adapter})
    await sched.run_once()
    ads[0].fields["posted_text"] = renewed.isoformat()
    await sched.run_once()
    await sched.run_once()
    assert [p.known_ads for p in adapter.plans] == [
        {}, {"L1": posted, "L2": None}, {"L1": renewed, "L2": None},
    ]


@pytest.mark.asyncio
async def test_a_profile_without_a_limit_lifts_it(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, profiles=[
        profile_dict(filters={"price_min": 300, "max_listing_age_hours": 48}),
        profile_dict(name="Open", filters={"price_min": 200, "price_max": 800}),
    ])
    adapter = PlanRecorder(listings=two_raw())
    await scheduler_for(cfg, db, adapters={"olx_ba": adapter}).run_once()
    plan = adapter.plans[0]
    assert plan.price_ranges == ((200, None),)
    assert plan.posted_after is None


@pytest.mark.asyncio
@pytest.mark.parametrize("location, city_ids", [
    ({"places": ["Tuzla", "Brčko"], "mode": "strict"}, {37, 75}),
    ({"places": ["Tuzla"], "mode": "area"}, set()),  # ads near Tuzla count too
    ({"places": [], "mode": "strict"}, set()),
])
async def test_fetch_plan_names_the_only_places_ads_may_be_from(
    base_config_dict, db, location, city_ids
):
    cfg = make_app_cfg({**base_config_dict, "location": location})
    adapter = PlanRecorder(listings=two_raw())
    await scheduler_for(cfg, db, adapters={"olx_ba": adapter}).run_once()
    assert adapter.plans[0].city_ids == city_ids


@pytest.mark.asyncio
async def test_scan_position_is_kept_between_runs(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    position = {"search": "category_id=39", "next_page": 7}
    adapter = PlanRecorder(listings=two_raw(), resume=position)
    sched = scheduler_for(cfg, db, adapters={"olx_ba": adapter})
    await sched.run_once()
    adapter.resume = None  # e.g. blocked before the scan: the old position stays
    await sched.run_once()
    await sched.run_once()
    assert [p.resume for p in adapter.plans] == [None, position, position]


@pytest.mark.asyncio
async def test_earlier_listings_are_scored_again(base_config_dict, db):
    generous = make_app_cfg(base_config_dict, profiles=[profile_dict(filters={"price_max": 900})])
    await sqlite_scheduler(generous, db, two_raw()).run_once()  # 700 and 800 BAM
    assert len(current_scores(db, "Best Value Laptop")) == 2

    tight = make_app_cfg(base_config_dict, profiles=[profile_dict(filters={"price_max": 750})])
    sched = sqlite_scheduler(tight, db, two_raw()[:1], errors=["page 2 lost"])
    await sched.run_once()
    assert [s["listing_id"] for s in current_scores(db, "Best Value Laptop")] == ["L1"]


@pytest.mark.asyncio
async def test_profile_mode_is_used(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, profiles=[profile_dict(mode="cheapest_acceptable")])
    result = await scheduler_for(
        cfg, db, adapters={"olx_ba": FakeAdapter(listings=two_raw())}
    ).run_once()
    assert result.profile_results[0].mode == "cheapest_acceptable"


@pytest.mark.asyncio
async def test_stored_weights_are_the_profiles_own(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, profiles=[profile_dict(weights={"price_value": 3, "ram": 1})])
    await sqlite_scheduler(cfg, db, two_raw()[:1]).run_once()
    import json

    components = json.loads(current_scores(db, "Best Value Laptop")[0]["components_json"])
    assert {c["key"]: c["weight_pct"] for c in components} == {"price_value": 75.0, "ram": 25.0}


@pytest.mark.asyncio
async def test_adapters_are_closed(base_config_dict, db):
    closed = []

    class Closing(FakeAdapter):
        async def aclose(self):
            closed.append(True)

    for adapter in (Closing(listings=two_raw()), Closing(raise_on_fetch=RuntimeError("x"))):
        await scheduler_for(
            make_app_cfg(base_config_dict), db, adapters={"olx_ba": adapter}
        ).run_once()
    assert closed == [True, True]


@pytest.mark.asyncio
async def test_loop_starts_at_once_and_follows_the_interval(base_config_dict, db):
    from src.services.scheduler import LOOP_JOB_ID, PAGES_JOB_ID, start_loop

    sched = scheduler_for(
        make_app_cfg(base_config_dict), db,
        adapters={"olx_ba": FakeAdapter(listings=two_raw())},
    )
    loop = start_loop(sched)
    try:
        for _ in range(100):
            if db.recent_runs():
                break
            await asyncio.sleep(0.02)
        assert len(db.recent_runs()) == 1

        sched.update_config(make_app_cfg({**base_config_dict, "check_interval_minutes": 45}))
        assert loop.get_job(LOOP_JOB_ID).trigger.interval == timedelta(minutes=45)
        assert loop.get_job(PAGES_JOB_ID).trigger.interval == timedelta(minutes=1)
    finally:
        loop.shutdown(wait=False)


@pytest.mark.asyncio
async def test_a_source_that_blocked_the_app_is_left_alone(base_config_dict, db):
    from src.services.scheduler import BLOCK_PAUSE

    cfg = make_app_cfg(base_config_dict)
    sched = sqlite_scheduler(cfg, db, [], blocked=True)
    adapter = sched.adapter_factory(cfg.sources[0])
    await sched.run_once()
    result = await sched.run_once()
    assert adapter.fetch_calls == 1
    assert result.status == "partial"
    assert any("blocked the app" in e for e in result.errors)

    sched._now_fn = lambda: NOW + BLOCK_PAUSE
    await sched.run_once()
    assert adapter.fetch_calls == 2


@pytest.mark.asyncio
async def test_earlier_listings_get_their_specs_read_again(base_config_dict, db):
    import json

    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw()).run_once()
    # As an older parser left it: no graphics named.
    stored = next(l for l in db.active_listings() if l.listing_id == "L2")
    db.update_specs(stored.model_copy(
        update={"parsed_specs": stored.parsed_specs.model_copy(update={"gpu": GpuSpecs()})}
    ))
    db.set_meta("parser_version", "older")
    seen = db.get_listing("L2", "olx_ba")["last_seen_at"]

    # L2 is not on the pages fetched this time; a lost page keeps it active.
    result = await sqlite_scheduler(
        cfg, db, two_raw()[:1], errors=["page 2 lost"], now=NOW + timedelta(hours=1)
    ).run_once()

    row = db.get_listing("L2", "olx_ba")
    assert json.loads(row["parsed_specs_json"])["gpu"]["normalized_name"] == "Intel UHD Graphics 620"
    assert row["last_seen_at"] == seen
    scored = {sl.listing.listing_id: sl for sl in result.profile_results[0].scored}
    assert scored["L2"].listing.parsed_specs.gpu.from_cpu is True


@pytest.mark.asyncio
async def test_a_stored_ad_page_is_read_again_too(base_config_dict, db):
    """An update may read more from pages that are kept."""
    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw()).run_once()
    db.save_ad_details(AdDetails(
        source="olx_ba", listing_id="L2", attributes={"Garancija (mjeseci)": "24"}, fetched_at=NOW))
    db.set_meta("parser_version", "older")
    await sqlite_scheduler(cfg, db, two_raw()[:1], errors=["page 2 lost"], now=NOW + timedelta(hours=1)).run_once()
    assert json.loads(db.get_listing("L2", "olx_ba")["parsed_specs_json"])["warranty_months"] == 24


@pytest.mark.asyncio
async def test_a_listing_whose_specs_cannot_be_reread_is_still_scored(base_config_dict, db):
    class BrokenParser(ListingParser):
        def refresh_specs(self, listing):
            raise RuntimeError("boom")

    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw()).run_once()
    db.set_meta("parser_version", "older")
    sched = sqlite_scheduler(cfg, db, two_raw()[:1], errors=["page 2 lost"])
    sched.parser = BrokenParser(cfg)
    result = await sched.run_once()
    assert {sl.listing.listing_id for sl in result.profile_results[0].scored} == {"L1", "L2"}
    assert any("could not be re-read" in w for w in result.warnings)
    assert db.get_meta("parser_version") == "older"  # read again next check


@pytest.mark.asyncio
async def test_earlier_listings_are_read_again_only_after_the_parser_changed(base_config_dict, db):
    from src.services.listing_parser import parser_version

    calls = []

    class CountingParser(ListingParser):
        def refresh_specs(self, listing):
            calls.append(listing.listing_id)
            return super().refresh_specs(listing)

    cfg = make_app_cfg(base_config_dict)
    await sqlite_scheduler(cfg, db, two_raw()).run_once()
    assert db.get_meta("parser_version") == parser_version()

    sched = sqlite_scheduler(cfg, db, two_raw()[:1], errors=["page 2 lost"])
    sched.parser = CountingParser(cfg)
    result = await sched.run_once()
    assert calls == []  # same parser: the stored specs are current
    assert {sl.listing.listing_id for sl in result.profile_results[0].scored} == {"L1", "L2"}

    db.set_meta("parser_version", "older")
    await sched.run_once()
    assert calls == ["L2"]
    assert db.get_meta("parser_version") == parser_version()


@pytest.mark.asyncio
async def test_rescore_scores_stored_ads_for_new_settings_without_a_check(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    notifier = RecordingNotifier()
    scheduler = sqlite_scheduler(cfg, db, two_raw(), notifier=notifier)
    await scheduler.run_once()
    adapter = scheduler.adapter_factory(cfg.sources[0])
    fetched, sent, runs = adapter.fetch_calls, len(notifier.sent), len(db.recent_runs())

    def scored() -> set[str]:
        return {s["listing_id"] for s in current_scores(db, "Best Value Laptop", limit=10)}

    assert scored() == {"L1", "L2"}  # both ads are in Sarajevo
    scheduler.update_config(AppConfig.model_validate(
        {**cfg.model_dump(mode="json"), "location": {"place": "Tuzla", "mode": "strict"}}
    ))
    result = await scheduler.rescore()
    assert result.status == "success" and result.excluded_count == 2
    assert scored() == set()

    scheduler.update_config(cfg)
    result = await scheduler.rescore()
    assert result.scored_count == 2 and scored() == {"L1", "L2"}
    # Nothing was fetched or sent, and no check was logged.
    assert (adapter.fetch_calls, len(notifier.sent), len(db.recent_runs())) == (fetched, sent, runs)


@pytest.mark.asyncio
async def test_rescore_waits_for_a_running_check(base_config_dict, db):
    scheduler = sqlite_scheduler(make_app_cfg(base_config_dict), db, two_raw())
    async with scheduler._run_lock:
        task = asyncio.create_task(scheduler.rescore())
        await asyncio.sleep(0)
        assert not task.done()
    assert (await task).status == "success"


def many_raw(n: int = 40):
    return [make_raw_listing(f"M{i}", f"ThinkPad T480 broj {i}", 400 + 10 * i) for i in range(n)]


@pytest.fixture
def every_step(monkeypatch):
    """Lets whatever waits run after every step, not every 10 ms."""
    monkeypatch.setattr("src.utils.pacing.SLICE_SECONDS", 0.0)


async def scoring_started(db, work):
    """Waits until ``work``, a check or a re-scoring, has saved a few scores, not all."""
    saved, save = [], db.save_score
    db.save_score = lambda *a, **k: (saved.append(1), save(*a, **k))[1]
    while len(saved) < 5:
        assert not work.done()
        await asyncio.sleep(0)
    db.save_score = save


@pytest.mark.asyncio
async def test_a_check_due_while_ads_are_scored_again_waits_for_it(base_config_dict, db, every_step):
    scheduler = sqlite_scheduler(make_app_cfg(base_config_dict), db, many_raw())
    await scheduler.run_once()
    rescore = asyncio.create_task(scheduler.rescore())
    await scoring_started(db, rescore)
    assert not scheduler.is_running  # the dashboard shows no check, and starts one when asked
    check = asyncio.create_task(scheduler.run_once())
    await asyncio.sleep(0)
    assert scheduler.is_running and not rescore.done()
    assert (await scheduler.run_once()).status == "skipped"  # a second one still is
    assert (await check).status == "success" and rescore.done() and rescore.result().status == "success"
    assert not scheduler.is_running


@pytest.mark.asyncio
async def test_settings_saved_while_ads_are_scored_count_from_the_next_time(base_config_dict, db, every_step):
    cfg = make_app_cfg(base_config_dict)
    scheduler = sqlite_scheduler(cfg, db, many_raw())
    await scheduler.run_once()
    elsewhere = AppConfig.model_validate(
        {**cfg.model_dump(mode="json"), "location": {"place": "Tuzla", "mode": "strict"}})
    first = asyncio.create_task(scheduler.rescore())
    await scoring_started(db, first)
    scheduler.update_config(elsewhere)
    second = asyncio.create_task(scheduler.rescore())
    assert (await first).scored_count == 40  # every ad by the settings it began with
    assert (await second).excluded_count == 40


@pytest.mark.asyncio
async def test_stopping_while_ads_are_scored_again(base_config_dict, db, every_step):
    scheduler = sqlite_scheduler(make_app_cfg(base_config_dict), db, many_raw())
    await scheduler.run_once()
    task = asyncio.create_task(scheduler.rescore())
    await scoring_started(db, task)
    await scheduler.stop()
    assert task.cancelled() and not scheduler._run_lock.locked()
    assert not db._conn.in_transaction
    assert len(current_scores(db, "Best Value Laptop", limit=100)) == 40  # each ad has one score, old or new
    assert (await scheduler.run_once()).status == "success"


@pytest.mark.asyncio
async def test_a_check_stopped_while_scoring_alerts_its_new_ads_next_time(base_config_dict, db, every_step):
    cfg = make_app_cfg(base_config_dict, notification={
        "minimum_score": 0.0, "alert_best_percent": 0, "max_notifications_per_run": 100})
    notifier = RecordingNotifier()
    scheduler = sqlite_scheduler(cfg, db, many_raw(), notifier=notifier)
    task = asyncio.create_task(scheduler.run_once())
    await scoring_started(db, task)
    await scheduler.stop()
    assert task.cancelled() and notifier.sent == []
    assert db.recent_runs()[0]["status"] == "interrupted"
    result = await scheduler.run_once()
    assert result.new_listings == 0 and len(notifier.sent) == 40


@pytest.mark.asyncio
async def test_alerts_are_not_cut_in_two(base_config_dict, db, every_step):
    """From the first alert to the note that the ads were alerted, nothing else runs."""
    cfg = make_app_cfg(base_config_dict, notification={
        "minimum_score": 0.0, "alert_best_percent": 0, "max_notifications_per_run": 100})
    turns: list[int] = []

    class Notifier(RecordingNotifier):
        def notify(self, candidate):
            turns.append(len(ticks))
            super().notify(candidate)

    ticks: list[int] = []
    scheduler = sqlite_scheduler(cfg, db, many_raw(), notifier=Notifier())
    done = scheduler._alerts_done
    scheduler._alerts_done = lambda *a: (turns.append(len(ticks)), done(*a))
    check = asyncio.create_task(scheduler.run_once())
    while not check.done():
        ticks.append(1)
        await asyncio.sleep(0)
    assert len(turns) == 41 and len(set(turns)) == 1 and len(ticks) > 200


@pytest.mark.asyncio
async def test_check_and_rescore_skip_while_another_process_holds_the_lock(
    base_config_dict, db, tmp_path
):
    fcntl = pytest.importorskip("fcntl")
    lock = tmp_path / "deals.db.lock"
    adapter = FakeAdapter(listings=two_raw())
    scheduler = PipelineScheduler(
        make_app_cfg(base_config_dict), db,
        adapter_factory=adapter_map_factory({"olx_ba": adapter}),
        now_fn=lambda: NOW, lock_path=lock,
    )
    with open(lock, "a") as other:  # flock treats a second open file like another process
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check = await scheduler.run_once()
        rescore = await scheduler.rescore()
    assert check.status == "skipped" and adapter.fetch_calls == 0
    assert any("another process is running a check" in e for e in check.errors)
    assert rescore.status == "failed" and rescore.scored_count == 0
    assert any("another process is running a check" in e for e in rescore.errors)
    # Released: both run, and they release the lock again.
    assert (await scheduler.run_once()).status == "success"
    assert (await scheduler.rescore()).status == "success"
    with open(lock, "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.asyncio
async def test_rescore_scores_hardware_from_the_benchmark_table(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    scheduler = sqlite_scheduler(cfg, db, two_raw())
    await scheduler.run_once()
    first = {s["listing_id"]: (s["cpu_score"], s["hardware_data_source"]) for s in current_scores(db, "Best Value Laptop")}
    assert len(first) == 2 and all(cpu for cpu, _ in first.values())
    assert (await scheduler.rescore()).status == "success"
    again = {s["listing_id"]: (s["cpu_score"], s["hardware_data_source"]) for s in current_scores(db, "Best Value Laptop")}
    assert again == first


# --------------------------------------------------------------------------- #
# Hardware taken from other ads for the same laptop
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_a_check_compares_ads_with_the_makers_catalog(base_config_dict, db, monkeypatch):
    from src.sources import spec_catalog
    from src.sources.spec_catalog import CatalogAnswer

    monkeypatch.setattr(spec_catalog, "DELAY_SECONDS", 0)
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    ads = [
        make_raw_listing("L3", "HP ProBook 4 G1i 14 B9YX8ET", 700, cpu="Intel Core Ultra 5 225U"),
        make_raw_listing("L1", "HP ProBook 4 G1i 14 B9YX6ET", 800, cpu=""),
        make_raw_listing("L2", "HP ProBook 4 G1i 14 B9YX7ET", 750, cpu=""),
        make_raw_listing("L4", "HP 15-fd0127dx", 650, cpu=""),  # a model name: PartSurfer does not know them
    ]
    answers = {
        "hp b9yx6et": CatalogAnswer("partsurfer", True, cpu="Intel Core Ultra 7 255U", ram_gb=32,
                                    facts={"battery": "56 Wh"}),
        "hp b9yx7et": CatalogAnswer("partsurfer", False),
        "hp b9yx8et": CatalogAnswer("partsurfer", True, cpu="Intel Core Ultra 5 225U", ram_gb=8),
    }
    asked: list[str] = []

    async def look_up(client, code, *, icecat_username):
        asked.append(code)
        return answers.get(code)

    def check(now=NOW):
        scheduler = sqlite_scheduler(cfg, db, ads, now=now)
        scheduler.catalog_lookup = look_up
        return scheduler.run_once()

    def stored(listing_id: str) -> dict:
        return json.loads(db.get_listing(listing_id, source="olx_ba")["parsed_specs_json"])

    assert (await check()).status == "success"
    # Every exact code is asked, those of ads that leave their CPU out first.
    assert asked == ["hp b9yx6et", "hp b9yx7et", "hp b9yx8et"]
    cpu = stored("L1")["cpu"]
    assert (cpu["normalized_name"], cpu["inferred_from"], cpu["inferred_exact"]) == (
        "Intel Core Ultra 7 255U", "HP's parts list for the HP B9YX6ET", True)
    assert stored("L1")["catalog"]["taken"] == ["cpu"] and stored("L1")["catalog"]["facts"] == {"battery": "56 Wh"}
    assert stored("L2")["cpu"]["model"] is None and stored("L2")["catalog"] is None
    # L3 says 16 GB, HP 8 GB: an upgrade, the ad's counts at a quarter of the
    # cost of unknown RAM. L1 says 16 GB, HP 32 GB: the lower counts, at half.
    l3 = stored("L3")
    assert l3["ram_gb"] == 16 and l3["catalog"]["upgraded"] == {"ram": ["16 GB", "8 GB"]}
    assert l3["catalog"]["disagreed"] == {}
    for listing_id, price, cost in (("L3", 700.0, 0.15 / 4), ("L1", 800.0, 0.15 / 2)):
        row = db.get_listing(listing_id, source="olx_ba")
        plain = spec_confidence(parse_specs(row["title"], row["description"], {}), price)
        if listing_id == "L1":  # its CPU came from the catalog too
            plain = spec_confidence(parse_specs(row["title"] + " Core Ultra 7 255U", row["description"], {}), price)
        assert row["confidence"] == pytest.approx(plain - cost, abs=0.005)  # kept to 2 places
    assert stored("L1")["ram_gb"] == 16 and stored("L1")["catalog"]["disagreed"] == {"ram": ["16 GB", "32 GB"]}
    kept = db.catalog_answers()
    assert kept["hp b9yx6et"]["facts"] == {"battery": "56 Wh"} and kept["hp b9yx6et"]["parts"]["ram_gb"] == 32
    assert not kept["hp b9yx7et"]["found"]

    # Answers are kept: a code is not asked again, one the catalog did not
    # know only after a month, and nothing is kept when it cannot be asked.
    await check(NOW + timedelta(days=29))
    assert asked == ["hp b9yx6et", "hp b9yx7et", "hp b9yx8et"]
    assert stored("L3")["catalog"]["upgraded"] == {"ram": ["16 GB", "8 GB"]}  # worked out again
    del answers["hp b9yx7et"]
    result = await check(NOW + timedelta(days=31))
    assert asked[3:] == ["hp b9yx7et"]
    assert any("partsurfer could not be asked about hp b9yx7et" in w for w in result.warnings)
    assert db.catalog_answers()["hp b9yx7et"]["looked_up_at"] == kept["hp b9yx7et"]["looked_up_at"]


@pytest.mark.asyncio
async def test_the_catalog_that_knows_most_codes_is_asked_first(base_config_dict, db, monkeypatch):
    """HP's own list answers nearly every code, Icecat a third; ads without a CPU still come first."""
    from src.sources import spec_catalog
    from src.sources.spec_catalog import CatalogAnswer

    monkeypatch.setattr(spec_catalog, "DELAY_SECONDS", 0)
    cfg = make_app_cfg({**base_config_dict, "catalog": {"icecat_username": "me"}})
    ads = [
        make_raw_listing("L1", "HP ProBook 4 G1i 14 B9YX8ET", 700, cpu="Intel Core Ultra 5 225U"),
        make_raw_listing("L2", "Lenovo IdeaPad Slim 3 83K101N2HV", 750, cpu=""),
        make_raw_listing("L3", "Acer Aspire Lite NX.JSVEU.00P", 750, cpu=""),
        make_raw_listing("L4", "HP ProBook 4 G1i 14 B9YX6ET", 800, cpu=""),
    ]
    asked: list[str] = []

    async def look_up(client, code, *, icecat_username):
        asked.append(code)
        return CatalogAnswer("x", False)

    scheduler = sqlite_scheduler(cfg, db, ads)
    scheduler.catalog_lookup = look_up
    await scheduler.run_once()
    assert asked == ["hp b9yx6et", "lenovo 83k101n2hv", "hp b9yx8et"]


@pytest.mark.asyncio
async def test_a_code_answered_before_the_app_read_as_much_is_asked_again_last(base_config_dict, db, monkeypatch):
    from src.sources import spec_catalog
    from src.sources.spec_catalog import CatalogAnswer

    monkeypatch.setattr(spec_catalog, "DELAY_SECONDS", 0)
    cfg = make_app_cfg(base_config_dict)
    db.save_catalog_answer("hp b9yx8et", source="partsurfer", found=True, parts={"ram_gb": 16})
    asked: list[str] = []

    async def look_up(client, code, *, icecat_username):
        asked.append(code)
        return CatalogAnswer("partsurfer", True, ram_gb=16, ram_channels=1)

    for _ in range(2):
        scheduler = sqlite_scheduler(cfg, db, [
            make_raw_listing("L1", "HP ProBook 4 G1i 14 B9YX8ET 16GB", 700, cpu=""),
            make_raw_listing("L4", "HP ProBook 4 G1i 14 B9YX6ET 16GB", 800, cpu="Intel Core Ultra 5 225U"),
        ])
        scheduler.catalog_lookup = look_up
        await scheduler.run_once()
    assert asked == ["hp b9yx6et", "hp b9yx8et"]  # once
    assert json.loads(db.get_listing("L1", "olx_ba")["parsed_specs_json"])["ram_channels"] == 1


@pytest.mark.asyncio
async def test_a_check_takes_the_cpu_from_another_ad_for_the_same_laptop(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict, notification={"minimum_score": 0.0})
    scheduler = sqlite_scheduler(cfg, db, [
        make_raw_listing("L1", "HP ProBook 4 G1i 14 B9YX6ET", 800, cpu="Intel Core Ultra 5 225U"),
        make_raw_listing("L2", "HP ProBook 4 G1i 14 B9YX6ET", 750, cpu=""),
    ])

    def stored_cpu() -> dict:
        return json.loads(db.get_listing("L2", source="olx_ba")["parsed_specs_json"])["cpu"]

    def explanation() -> str:
        scores = current_scores(db, "Best Value Laptop", limit=10)
        return next(s for s in scores if s["listing_id"] == "L2")["explanation"]

    taken = "CPU not named in the ad: Intel Core Ultra 5 225U, taken from another ad for the HP B9YX6ET."
    for check in (scheduler.run_once, scheduler.run_once, scheduler.rescore):
        result = await check()
        assert result.status == "success"
        cpu = stored_cpu()
        assert (cpu["normalized_name"], cpu["inferred_from"], cpu["inferred_exact"]) == (
            "Intel Core Ultra 5 225U", "another ad for the HP B9YX6ET", True)
        assert taken in explanation()
    # The ad that named it is left as it was.
    assert json.loads(db.get_listing("L1", source="olx_ba")["parsed_specs_json"])["cpu"]["inferred_from"] is None
    # After an update to spec reading, re-scoring reads the ads again and
    # takes the CPU again.
    db.set_meta(PARSER_VERSION_KEY, "an older reading")
    assert (await scheduler.rescore()).status == "success"
    assert stored_cpu()["inferred_from"] == "another ad for the HP B9YX6ET"
    assert taken in explanation()


@pytest.mark.asyncio
async def test_a_cpu_is_no_longer_taken_when_the_other_ads_disagree(base_config_dict, db):
    cfg = make_app_cfg(base_config_dict)
    first = [
        make_raw_listing("L1", "HP ProBook 4 G1i 14 B9YX6ET", 800, cpu="Intel Core Ultra 5 225U"),
        make_raw_listing("L2", "HP ProBook 4 G1i 14 B9YX6ET", 750, cpu=""),
    ]
    await sqlite_scheduler(cfg, db, first).run_once()
    assert json.loads(db.get_listing("L2", source="olx_ba")["parsed_specs_json"])["cpu"]["inferred_from"]
    second = first + [make_raw_listing("L3", "HP ProBook 4 G1i 14 B9YX6ET", 850, cpu="Intel Core 5 120U")]
    await sqlite_scheduler(cfg, db, second).run_once()
    cpu = json.loads(db.get_listing("L2", source="olx_ba")["parsed_specs_json"])["cpu"]
    assert (cpu["normalized_name"], cpu["inferred_from"]) == (None, None)


def test_an_assumed_cpu_still_wants_the_ad_page(base_config_dict, db):
    scheduler = sqlite_scheduler(make_app_cfg(base_config_dict), db, [])
    listing = make_listing("L1", gpu_name="Intel UHD Graphics")

    def with_cpu(**kw) -> Listing:
        cpu = CpuSpecs(normalized_name="Intel Core i5-13420H", model="13420H", **kw)
        return listing.model_copy(update={"parsed_specs": listing.parsed_specs.model_copy(update={"cpu": cpu})})

    assert scheduler._needs_ad_page(with_cpu(), {}) is False
    assert scheduler._needs_ad_page(with_cpu(inferred_from="2 of 3 other ads for the Lenovo 15IRH10"), {}) is True
    assert scheduler._needs_ad_page(
        with_cpu(inferred_from="another ad for the Lenovo 83K101N2HV", inferred_exact=True), {}) is False
