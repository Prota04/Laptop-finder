"""Unit tests for the Scoring Engine (PRD §11) — Module 7.

Pure/offline: fake Listing objects, a fake cache-only NanoReview provider, and
in-test-built profiles/configs only. No network, no database, no scheduler.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.config import ExchangeRatesConfig, ProfileFilters, SearchProfile
from src.models.domain import CpuSpecs, GpuSpecs, Listing, ParsedSpecs
from src.services.scoring_engine import (
    DEFAULT_WEIGHTS,
    ExcludedListing,
    ScoredListing,
    ScoringEngine,
    ScoringResult,
    _extract_score,
    _ram_score,
    score_listings,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
FX = ExchangeRatesConfig()  # EUR base; BAM rate ~0.51129 from defaults


def bam_to_eur(amount: float) -> float:
    return FX.to_eur(amount, "BAM")


class FakeProvider:
    """Cache-only style provider returning raw NanoReview 0–10 ratings."""

    def __init__(self, cpus: dict[str, float | None] | None = None,
                 gpus: dict[str, float | None] | None = None) -> None:
        self.cpus = cpus or {}
        self.gpus = gpus or {}

    def get_cpu_score(self, name: str) -> float | None:
        return self.cpus.get(name.lower())

    def get_gpu_score(self, name: str) -> float | None:
        return self.gpus.get(name.lower())


def make_listing(
    listing_id: str = "L1",
    title: str = "Dell Latitude 7490 i5-8250U 16GB 512GB SSD",
    *,
    price_bam: float | None = 700.0,
    currency: str = "BAM",
    cpu_name: str | None = "Intel Core i5-8250U",
    gpu_name: str | None = None,
    ram_gb: int | None = 16,
    storage_gb: int | None = 512,
    storage_type: str | None = "SSD",
    condition: str = "used",
    posted_at: datetime | None = NOW - timedelta(hours=2),
    is_sponsored: bool = False,
    confidence: float = 1.0,
    status: str = "active",
) -> Listing:
    price_norm = round(bam_to_eur(price_bam), 2) if price_bam is not None else None
    specs = ParsedSpecs(
        cpu=CpuSpecs(normalized_name=cpu_name),
        gpu=GpuSpecs(normalized_name=gpu_name),
        ram_gb=ram_gb,
        storage_gb=storage_gb,
        storage_type=storage_type,
    )
    return Listing(
        listing_id=listing_id,
        source="olx_ba",
        title=title,
        url=f"https://www.olx.ba/detail/{listing_id}",
        price=price_bam,
        currency=currency,
        price_normalized=price_norm,
        total_price_normalized=price_norm,
        condition=condition,
        parsed_specs=specs,
        posted_at=posted_at,
        is_sponsored=is_sponsored,
        confidence=confidence,
        status=status,
    )


def make_profile(
    name: str = "Test Profile",
    filters: ProfileFilters | None = None,
    weights: dict[str, float] | None = None,
    description: str | None = None,
) -> SearchProfile:
    return SearchProfile(
        name=name,
        filters=filters if filters is not None else ProfileFilters(),
        weights=weights if weights is not None else dict(DEFAULT_WEIGHTS),
        description=description,
    )


def score(listings, profile=None, provider=None, **kw):
    kw.setdefault("now", NOW)
    return score_listings(
        listings,
        profile if profile is not None else make_profile(),
        nanoreview_provider=provider,
        app_config=None,
        **kw,
    )


# --------------------------------------------------------------------------- #
# a) Mandatory price filter
# --------------------------------------------------------------------------- #


class TestMandatoryFilters:
    def test_price_above_max_excluded(self) -> None:
        profile = make_profile(filters=ProfileFilters(price_min=300, price_max=900))
        expensive = make_listing("BIG", price_bam=1500)
        res = score([expensive], profile)
        assert res.scored_count == 0 and res.excluded_count == 1
        assert any("above maximum budget" in r for r in res.excluded_listings[0].reasons)

    def test_price_below_min_excluded(self) -> None:
        profile = make_profile(filters=ProfileFilters(price_min=300, price_max=900))
        cheap = make_listing("TIN", price_bam=100)
        res = score([cheap], profile)
        assert res.excluded_count == 1
        assert any("below minimum budget" in r for r in res.excluded_listings[0].reasons)

    def test_limits_converted_bam_to_eur(self) -> None:
        """A 900 BAM max means ~460 EUR effective — a 460 EUR listing passes,
        a 500 EUR one fails. Confirms limits are FX-converted, not compared raw."""
        profile = make_profile(filters=ProfileFilters(price_max=900))
        ok = make_listing("OK", price_bam=850)      # ~434 EUR < 460 EUR limit
        bad = make_listing("BAD", price_bam=1000)   # ~511 EUR > 460 EUR limit
        res = score([ok, bad], profile)
        assert [s.listing.listing_id for s in res.scored_listings] == ["OK"]
        assert res.excluded_listings[0].listing.listing_id == "BAD"

    # b) RAM --------------------------------------------------------------- #

    def test_ram_below_minimum_excluded(self) -> None:
        profile = make_profile(filters=ProfileFilters(ram_min_gb=16))
        res = score([make_listing("R8", ram_gb=8)], profile)
        assert res.excluded_count == 1
        assert any("RAM below minimum requirement" in r for r in res.excluded_listings[0].reasons)

    def test_unknown_ram_fails_when_min_required(self) -> None:
        profile = make_profile(filters=ProfileFilters(ram_min_gb=8))
        res = score([make_listing("RU", ram_gb=None)], profile)
        assert res.excluded_count == 1
        assert any("RAM unknown" in r for r in res.excluded_listings[0].reasons)

    # c) Storage type -------------------------------------------------------- #

    def test_hdd_excluded_when_ssd_required(self) -> None:
        profile = make_profile(filters=ProfileFilters(storage_type_required="SSD"))
        hdd = make_listing("HD", storage_type="HDD")
        ssd = make_listing("SD", storage_type="SSD")
        res = score([hdd, ssd], profile)
        assert [s.listing.listing_id for s in res.scored_listings] == ["SD"]
        assert any("does not match required SSD" in r for r in res.excluded_listings[0].reasons)

    # d) Sponsored ------------------------------------------------------------ #

    def test_sponsored_excluded_by_default(self) -> None:
        res = score([make_listing("SP", is_sponsored=True)])
        assert res.excluded_count == 1
        assert any("Sponsored listing excluded" in r for r in res.excluded_listings[0].reasons)

    def test_sponsored_allowed_via_flag(self) -> None:
        """Profiles have no sponsored field (frozen config model); opt-in is the
        engine parameter documented in the module docstring."""
        res = score([make_listing("SP", is_sponsored=True)], allow_sponsored=True)
        assert res.scored_count == 1

    # e) Missing price --------------------------------------------------------- #

    def test_missing_price_excluded_by_default(self) -> None:
        res = score([make_listing("NP", price_bam=None)])
        assert res.excluded_count == 1
        assert any("Missing price" in r for r in res.excluded_listings[0].reasons)

    def test_missing_price_kept_with_price_score_zero(self) -> None:
        res = score([make_listing("NP", price_bam=None)], allow_missing_price=True)
        assert res.scored_count == 1
        scored = res.scored_listings[0]
        assert scored.component_scores["price_value"] is None  # missing → redistributed
        assert scored.effective_price_eur is None

    # extra mandatory coverage -------------------------------------------------- #

    def test_condition_and_age_and_damaged(self) -> None:
        profile = make_profile(
            filters=ProfileFilters(condition_allowed=["used"], exclude_damaged=True,
                                    max_listing_age_hours=48)
        )
        new = make_listing("NEW", condition="new")
        dmg = make_listing("DMG", condition="damaged")
        old = make_listing("OLD", posted_at=NOW - timedelta(hours=100))
        nopost = make_listing("NOP", posted_at=None)
        good = make_listing("GOOD", condition="used")
        res = score([new, dmg, old, nopost, good], profile)
        assert [s.listing.listing_id for s in res.scored_listings] == ["GOOD"]
        ex_ids = {e.listing.listing_id for e in res.excluded_listings}
        assert ex_ids == {"NEW", "DMG", "OLD", "NOP"}

    def test_inactive_status_excluded(self) -> None:
        res = score([make_listing("X", status="sold")])
        assert res.excluded_count == 1

    def test_non_local_currency_excluded_as_unpriceable(self) -> None:
        l = make_listing("USD", price_bam=None)
        l = l.model_copy(update={"currency": "USD", "price": 500.0,
                                 "price_normalized": 460.0, "total_price_normalized": 460.0})
        res = score([l])
        assert res.excluded_count == 1
        assert any("Cannot normalize price to EUR" in r for r in res.excluded_listings[0].reasons)


# --------------------------------------------------------------------------- #
# f) Weight normalization
# --------------------------------------------------------------------------- #


class TestWeights:
    def test_weights_not_summing_100_are_normalized(self) -> None:
        # Directly built profile bypasses the loader validator on purpose.
        profile = SearchProfile.model_construct(
            name="W", active=False, description=None,
            filters=ProfileFilters(), weights={"price_value": 50, "ram": 50},
        )
        eng = ScoringEngine(profile)
        merged = eng.weights
        assert abs(sum(merged.values()) - 100.0) < 1e-9
        # Merge semantics: declared components REPLACE their defaults (price_value
        # 50 replaces 35, ram 50 replaces 10); untouched defaults stay (20+15+10+
        # 5+5). Raw total = 50+50+20+15+10+5+5 = 155 → each scaled to sum exactly
        # 100 while every key remains present.
        assert merged["price_value"] == pytest.approx(50.0 / 155.0 * 100.0)
        assert merged["ram"] == pytest.approx(50.0 / 155.0 * 100.0)
        assert merged["nanoreview_cpu_score"] == pytest.approx(20.0 / 155.0 * 100.0)

    def test_loader_normalizes_before_engine(self) -> None:
        profile = make_profile(weights={"price_value": 20, "ram": 20})
        assert abs(sum(profile.weights.values()) - 100.0) < 1e-6

    def test_final_score_within_0_100(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 5.0},
                               gpus={"nvidia geforce rtx 3060 laptop": 7.0})
        l = make_listing("G1", gpu_name="NVIDIA GeForce RTX 3060 Laptop")
        res = score([l], provider=provider)
        assert 0.0 <= res.scored_listings[0].final_score <= 100.0


# --------------------------------------------------------------------------- #
# g) Price scoring
# --------------------------------------------------------------------------- #


class TestPriceScoring:
    def test_cheaper_gets_higher_price_score(self) -> None:
        profile = make_profile(filters=ProfileFilters(price_min=300, price_max=900))
        cheap = make_listing("C", price_bam=400)
        pricey = make_listing("P", price_bam=800)
        res = score([pricey, cheap], profile)
        by_id = {s.listing.listing_id: s for s in res.scored_listings}
        assert by_id["C"].component_scores["price_value"] > \
               by_id["P"].component_scores["price_value"]
        # best_value sorting puts the cheaper one first when all else equal
        assert res.scored_listings[0].listing.listing_id == "C"

    def test_price_score_endpoints(self) -> None:
        profile = make_profile(filters=ProfileFilters(price_min=300, price_max=900))
        lo = make_listing("LO", price_bam=300)
        hi = make_listing("HI", price_bam=900)
        res = score([lo, hi], profile)
        by_id = {s.listing.listing_id: s for s in res.scored_listings}
        assert by_id["LO"].component_scores["price_value"] == 100.0
        assert by_id["HI"].component_scores["price_value"] == 0.0


# --------------------------------------------------------------------------- #
# h) NanoReview scoring
# --------------------------------------------------------------------------- #


class TestNanoReview:
    def test_higher_hw_scores_rank_higher_all_else_equal(self) -> None:
        provider = FakeProvider(
            cpus={"slow cpu": 3.0, "fast cpu": 8.0},
            gpus={"weak gpu": 2.0, "strong gpu": 9.0},
        )
        slow = make_listing("SLOW", cpu_name="Slow CPU", gpu_name="Weak GPU")
        fast = make_listing("FAST", cpu_name="Fast CPU", gpu_name="Strong GPU")
        res = score([slow, fast], provider=provider)
        assert res.scored_listings[0].listing.listing_id == "FAST"
        assert res.scored_listings[0].final_score > res.scored_listings[1].final_score

    def test_provider_scale_normalization(self) -> None:
        assert _extract_score(7.5)[0] == 75.0          # 0–10 rating → internal
        assert _extract_score(None)[0] is None
        assert _extract_score(float("nan"))[0] is None

    def test_hardware_score_object_shape_supported(self) -> None:
        from src.services.nanoreview_service import HardwareScore

        class ObjProvider:
            def get_cpu_score(self, name):
                return HardwareScore(kind="cpu", query_name=name, score=88.0,
                                     source_url="https://nanoreview.net/en/cpu/x")
            def get_gpu_score(self, name):
                return None

        res = score([make_listing("OH")], provider=ObjProvider())
        comps = res.scored_listings[0].component_scores
        # Internal-scaled 88 stays plausible after clamping path (>80 accepted)
        assert comps["nanoreview_cpu_score"] is not None
        assert comps["nanoreview_gpu_score"] is None

    def test_no_provider_means_missing_hw_components(self) -> None:
        res = score([make_listing("NP")], provider=None)
        comps = res.scored_listings[0].component_scores
        assert comps["nanoreview_cpu_score"] is None
        assert comps["nanoreview_gpu_score"] is None


# --------------------------------------------------------------------------- #
# i) Missing NanoReview score → redistribution + confidence drop
# --------------------------------------------------------------------------- #


class TestMissingComponentRedistribution:
    def test_gpu_missing_redistributes_and_lowers_confidence(self) -> None:
        full_provider = FakeProvider(cpus={"intel core i5-8250u": 5.0},
                                     gpus={"nvidia mx250": 3.0})
        cpu_only = FakeProvider(cpus={"intel core i5-8250u": 5.0})
        l = make_listing("RD", gpu_name="NVIDIA MX250")
        with_both = score([l], provider=full_provider).scored_listings[0]
        without_gpu = score([l], provider=cpu_only).scored_listings[0]

        assert with_both.component_scores["nanoreview_gpu_score"] is not None
        assert without_gpu.component_scores["nanoreview_gpu_score"] is None
        # Confidence reduced by exactly the unknown-hw penalty (default 0.30)
        assert without_gpu.confidence == pytest.approx(with_both.confidence - 0.30, abs=1e-6)
        # Final score is still computed over known weights only (no zero-fill):
        # it must not collapse toward 0 just because GPU is unknown.
        assert without_gpu.final_score >= min(with_both.final_score, 100.0) - 0.1 * 0  # sanity
        assert 0.0 <= without_gpu.final_score <= 100.0

    def test_single_known_component_used_for_performance(self) -> None:
        cpu_only = FakeProvider(cpus={"intel core i5-8250u": 5.0})
        res = score([make_listing("SK")], provider=cpu_only)
        s = res.scored_listings[0]
        assert s.performance_score == 50.0  # falls back to the known CPU score


# --------------------------------------------------------------------------- #
# j) performance_per_price mode
# --------------------------------------------------------------------------- #


class TestPerformancePerPriceMode:
    def test_cheaper_weaker_beats_expensive_stronger(self) -> None:
        provider = FakeProvider(
            cpus={"budget cpu": 5.0, "beast cpu": 9.0},
            gpus={"basic gpu": 2.0, "top gpu": 9.0},
        )
        profile = make_profile(description="general use")
        beast = make_listing("BEAST", price_bam=1800, cpu_name="Beast CPU", gpu_name="Top GPU")
        value = make_listing("VALUE", price_bam=600, cpu_name="Budget CPU", gpu_name="Basic GPU")
        res = score([beast, value], profile, provider, mode="performance_per_price")
        assert res.scored_listings[0].listing.listing_id == "VALUE"
        assert res.scored_listings[0].performance_per_price > \
               res.scored_listings[1].performance_per_price

    def test_no_division_by_zero(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 5.0})
        freeish = make_listing("Z", price_bam=0.01)
        res = score([freeish], None, provider, mode="performance_per_price")
        assert res.scored_count == 1  # tiny positive price handled
        assert res.scored_listings[0].performance_per_price is not None

    def test_excludes_unscorable(self) -> None:
        res = score([make_listing("NH", cpu_name=None, gpu_name=None)],
                    mode="performance_per_price")
        assert res.excluded_count == 1
        assert any("performance per price" in r for r in res.excluded_listings[0].reasons)


# --------------------------------------------------------------------------- #
# k) cheapest_acceptable mode
# --------------------------------------------------------------------------- #


class TestCheapestAcceptableMode:
    def test_lowest_valid_price_sorts_first(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 5.0, "intel core i7-8650u": 7.0})
        profile = make_profile(filters=ProfileFilters(price_min=300, price_max=900))
        mid = make_listing("MID", price_bam=600, cpu_name="Intel Core i5-8250U")
        dear = make_listing("DEAR", price_bam=880, cpu_name="Intel Core i7-8650U")
        cheap = make_listing("CHEAP", price_bam=310, cpu_name="Intel Core i5-8250U")
        res = score([dear, mid, cheap], profile, provider, mode="cheapest_acceptable")
        ids = [s.listing.listing_id for s in res.scored_listings]
        assert ids == ["CHEAP", "MID", "DEAR"]
        # final_score is still computed (not stripped)
        assert all(s.final_score > 0 for s in res.scored_listings)


# --------------------------------------------------------------------------- #
# l) Explanations + component ladders + result shape
# --------------------------------------------------------------------------- #


class TestExplanationsAndShape:
    def test_scored_has_nonempty_reasons(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 5.0})
        res = score([make_listing("E1")], provider=provider)
        reasons = res.scored_listings[0].reasons
        assert reasons and all(isinstance(r, str) and r for r in reasons)

    def test_excluded_has_clear_reason(self) -> None:
        profile = make_profile(filters=ProfileFilters(price_max=300))
        res = score([make_listing("E2", price_bam=800)], profile)
        assert res.excluded_listings[0].reasons

    def test_result_metadata(self) -> None:
        res = score([make_listing("M")])
        assert isinstance(res, ScoringResult)
        assert res.profile_name == "Test Profile"
        assert res.mode == "best_value"
        s = res.scored_listings[0]
        assert isinstance(s, ScoredListing)
        assert s.matched_profile is True
        assert set(s.component_scores) == set(DEFAULT_WEIGHTS)

    def test_best_value_sort_tiebreaks(self) -> None:
        a = make_listing("A", price_bam=500)
        b = make_listing("B", price_bam=700)
        res = score([b, a])
        assert [s.listing.listing_id for s in res.scored_listings] == ["A", "B"]

    def test_unknown_mode_rejected(self) -> None:
        with pytest.raises(ValueError):
            score([make_listing("U")], mode="yolo")

    def test_ram_ladder_ordering(self) -> None:
        scores = [_ram_score(x) for x in (4, 8, 16, 32, 64)]
        assert scores == sorted(scores) and scores[0] < scores[-1]
        assert _ram_score(None) is None

    def test_freshness_unknown_neutral_with_penalty(self) -> None:
        with_date = score([make_listing("F1", posted_at=NOW - timedelta(minutes=30))])
        without = score([make_listing("F2", posted_at=None)])
        assert with_date.scored_listings[0].confidence > without.scored_listings[0].confidence
        assert without.scored_listings[0].component_scores["freshness"] == 50.0

    def test_deterministic_repeat(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 5.0})
        r1 = score([make_listing("D1"), make_listing("D2", price_bam=500)], provider=provider)
        r2 = score([make_listing("D1"), make_listing("D2", price_bam=500)], provider=provider)
        assert [s.final_score for s in r1.scored_listings] == \
               [s.final_score for s in r2.scored_listings]
