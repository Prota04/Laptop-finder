"""Unit tests for the Scoring Engine (PRD §11) — Module 7.

Pure/offline: fake Listing objects, a fake hardware score provider, and
in-test-built profiles/configs only. No network, no database, no scheduler.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.config import ExchangeRatesConfig, ProfileFilters, SearchProfile
from src.models.domain import CpuSpecs, GpuSpecs, Listing, ParsedSpecs, ScreenSpecs
from src.services.scoring_engine import (
    DEFAULT_WEIGHTS,
    ExcludedListing,
    ScoredListing,
    ScoringEngine,
    ScoringResult,
    _extract_score,
    _ram_score,
    _storage_score,
    score_listings,
)

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
FX = ExchangeRatesConfig()  # EUR base; BAM rate ~0.51129 from defaults


def bam_to_eur(amount: float) -> float:
    return FX.to_eur(amount, "BAM")


class FakeProvider:
    """Cache-only style provider answering on the internal 0–100 scale."""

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
        cpu=CpuSpecs(normalized_name=cpu_name, model=cpu_name and cpu_name.split()[-1]),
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
        hardware_provider=provider,
        app_config=None,
        **kw,
    )


# --------------------------------------------------------------------------- #
# a) Mandatory price filter
# --------------------------------------------------------------------------- #


def sized_ads() -> list[Listing]:
    out = []
    for name, title, inches in (
        ("small", "HP EliteBook 840", 14.0), ("medium", "Dell Latitude 5520", 15.6),
        ("large", "Fujitsu Lifebook", 17.3), ("unsaid", "Laptop na prodaju", None),
    ):
        ad = make_listing(name, title)
        specs = ad.parsed_specs.model_copy(update={"screen_size_inches": inches})
        out.append(ad.model_copy(update={"parsed_specs": specs}))
    return out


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

    # c) Storage ------------------------------------------------------------- #

    @pytest.mark.parametrize(
        ("minimum", "passes", "fails"),
        [
            (512, (447, 465, 477, 480, 500, 512, 1000), (320, 256)),
            (500, (465, 480, 512), (320, 256)),
            (1024, (931, 954, 960, 1000), (750, 512)),
            (256, (223, 238, 240, 250), (180, 128)),
            (128, (119, 120), (100, 64)),
        ],
    )
    def test_a_drive_of_the_same_class_meets_the_minimum(self, minimum, passes, fails) -> None:
        profile = make_profile(filters=ProfileFilters(storage_min_gb=minimum))
        res = score([make_listing(str(gb), storage_gb=gb) for gb in passes + fails], profile)
        assert {int(s.listing.listing_id) for s in res.scored_listings} == set(passes)
        assert all("Storage below minimum" in e.reasons[0] for e in res.excluded_listings)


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

    def test_accessory_excluded(self) -> None:
        listing = make_listing("ACC").model_copy(update={"is_accessory_or_parts": True})
        res = score([listing])
        assert res.excluded_count == 1
        assert any("Accessory" in r for r in res.excluded_listings[0].reasons)

    @pytest.mark.parametrize(
        ("least", "kept"),
        [
            ({"cpu_min_score": 40}, {"both", "cpu"}),  # exactly 40 is enough
            ({"cpu_min_score": 40.5}, set()),
            ({"gpu_min_score": 20}, {"both"}),
            ({"cpu_min_score": 10, "gpu_min_score": 20}, {"both"}),
        ],
    )
    def test_lowest_hardware_scores(self, least, kept) -> None:
        """An ad that names no graphics, or none we know, doesn't meet a minimum for them."""
        provider = FakeProvider({"intel core i5-8250u": 40.0}, {"nvidia geforce gtx 1650": 31.6, "weak": 6.0})
        ads = [
            make_listing("both", gpu_name="NVIDIA GeForce GTX 1650"),
            make_listing("cpu", gpu_name="Weak"),
            make_listing("neither", cpu_name="Never Heard Of", gpu_name=None),
        ]
        res = score(ads, make_profile(filters=ProfileFilters(**least)), provider)
        assert {s.listing.listing_id for s in res.scored_listings} == kept
        assert all(x.reasons for x in res.excluded_listings) and res.excluded_count == 3 - len(kept)

    def test_why_hardware_is_too_slow(self) -> None:
        provider = FakeProvider({"intel core i5-8250u": 21.7})
        filters = ProfileFilters(cpu_min_score=32, gpu_min_score=20)
        res = score([make_listing()], make_profile(filters=filters), provider)
        assert res.excluded_listings[0].reasons == [
            "CPU score below minimum requirement (21.7 < 32).",
            "Graphics unknown; profile requires a score of at least 20.",
        ]

    def test_each_reason_names_its_limit(self) -> None:
        provider = FakeProvider({"intel core i5-8250u": 21.7})
        filters = ProfileFilters(price_max=600, ram_min_gb=32, storage_min_gb=256, storage_type_required="SSD")
        ad = make_listing(price_bam=700, storage_gb=None, storage_type=None)
        (excluded,) = score([ad], make_profile(filters=filters), provider).excluded_listings
        assert [(u.limit, u.unsaid) for u in excluded.unmet] == [
            ("price_max", False), ("ram_min_gb", False), ("storage_min_gb", True), ("storage_type_required", True),
        ]
        assert [u.reason for u in excluded.unmet] == excluded.reasons
        slow = score([make_listing()], make_profile(filters=ProfileFilters(gpu_min_score=20)), provider)
        assert [(u.limit, u.unsaid) for u in slow.excluded_listings[0].unmet] == [("gpu_min_score", True)]

    @pytest.mark.parametrize(
        ("cpu", "drive", "least", "kept"),
        [
            ("Intel Core i5-1135G7", (None, None), 256, True),
            ("Intel Core i5-1135G7", (None, "unknown"), 256, True),
            ("Intel Core i5-1135G7", (None, None), 512, False),  # a fifth have less
            ("Intel Core i5-1135G7", (128, "SSD"), 256, False),
            ("Intel Core i5-1135G7", (512, "HDD"), 256, False),
            ("Intel Core i5-5300U", (None, None), 256, False),  # may well have a hard disk
            (None, (None, None), 256, False),
        ],
    )
    def test_a_newer_laptop_has_an_ssd_unless_its_ad_says_otherwise(self, cpu, drive, least, kept) -> None:
        filters = ProfileFilters(storage_min_gb=least, storage_type_required="SSD")
        ad = make_listing(cpu_name=cpu, storage_gb=drive[0], storage_type=drive[1])
        res = score([ad], make_profile(filters=filters))
        assert res.scored_count == int(kept)
        if kept:
            assert "The ad doesn't say it has an SSD, as nearly all laptops its age do." in res.scored_listings[0].reasons

    @pytest.mark.parametrize(
        ("filters", "kept"),
        [
            ({"sizes": ["small"]}, {"small", "unsaid"}),
            ({"sizes": ["small", "medium"]}, {"small", "medium", "unsaid"}),
            ({"makes": ["hp"]}, {"small", "unsaid"}),
            ({"makes": ["fujitsu"]}, {"large", "unsaid"}),
            ({"excluded_makes": ["hp"]}, {"medium", "large", "unsaid"}),
        ],
    )
    def test_size_and_make(self, filters, kept) -> None:
        """An ad that doesn't say stays in."""
        res = score(sized_ads(), make_profile(filters=ProfileFilters(**filters)))
        assert {s.listing.listing_id for s in res.scored_listings} == kept
        assert all(len(x.reasons) == 1 for x in res.excluded_listings)
        unsaid = next(s for s in res.scored_listings if s.listing.listing_id == "unsaid")
        noted = any("which the profile limits" in reason for reason in unsaid.reasons)
        assert noted == ("excluded_makes" not in filters)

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
        # Components the profile leaves out must not count at all.
        assert merged == {"price_value": pytest.approx(50.0), "ram": pytest.approx(50.0)}

    def test_omitted_component_does_not_affect_score(self) -> None:
        """A student profile without a GPU weight must not be judged on the GPU."""
        profile = make_profile(weights={"ram": 50, "condition": 50})
        weak = FakeProvider(gpus={"nvidia mx250": 1.0})
        strong = FakeProvider(gpus={"nvidia mx250": 99.0})
        listing = make_listing("G", gpu_name="NVIDIA MX250")
        a = score([listing], profile, weak).scored_listings[0]
        b = score([listing], profile, strong).scored_listings[0]
        assert a.final_score == b.final_score

    def test_defaults_apply_when_profile_has_no_weights(self) -> None:
        profile = SearchProfile.model_construct(
            name="W", active=False, description=None, filters=ProfileFilters(), weights={},
        )
        assert ScoringEngine(profile).weights == pytest.approx(DEFAULT_WEIGHTS)

    def test_loader_normalizes_before_engine(self) -> None:
        profile = make_profile(weights={"price_value": 20, "ram": 20})
        assert abs(sum(profile.weights.values()) - 100.0) < 1e-6

    def test_final_score_within_0_100(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 50.0},
                               gpus={"nvidia geforce rtx 3060 laptop": 70.0})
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

    def test_no_minimum_price_counts_from_zero(self) -> None:
        profile = make_profile(filters=ProfileFilters(price_max=1000))
        res = score([make_listing("A", price_bam=250)], profile)
        assert res.scored_listings[0].component_scores["price_value"] == pytest.approx(75.0, abs=0.2)

    def test_no_maximum_price_compares_within_the_batch(self) -> None:
        res = score([make_listing("A", price_bam=500), make_listing("B", price_bam=1000)])
        by_id = {s.listing.listing_id: s for s in res.scored_listings}
        assert by_id["A"].component_scores["price_value"] == pytest.approx(50.0, abs=0.2)
        assert by_id["B"].component_scores["price_value"] == 0.0

    def test_single_listing_without_budget_is_neutral(self) -> None:
        res = score([make_listing("A", price_bam=500)])
        assert res.scored_listings[0].component_scores["price_value"] == 50.0


# --------------------------------------------------------------------------- #
# h) Hardware scores
# --------------------------------------------------------------------------- #


class TestHardwareScores:
    def test_higher_hw_scores_rank_higher_all_else_equal(self) -> None:
        provider = FakeProvider(
            cpus={"slow cpu": 30.0, "fast cpu": 80.0},
            gpus={"weak gpu": 20.0, "strong gpu": 90.0},
        )
        slow = make_listing("SLOW", cpu_name="Slow CPU", gpu_name="Weak GPU")
        fast = make_listing("FAST", cpu_name="Fast CPU", gpu_name="Strong GPU")
        res = score([slow, fast], provider=provider)
        assert res.scored_listings[0].listing.listing_id == "FAST"
        assert res.scored_listings[0].final_score > res.scored_listings[1].final_score

    def test_provider_scores_are_kept_on_the_0_100_scale(self) -> None:
        assert _extract_score(7.5)[0] == 7.5
        assert _extract_score(45.0)[0] == 45.0  # used to be squashed to 100
        assert _extract_score(130)[0] == 100.0
        assert _extract_score(None)[0] is None
        assert _extract_score(float("nan"))[0] is None

    def test_benchmark_match_shape_supported(self) -> None:
        from src.services.hardware_benchmarks import BenchmarkMatch

        class ObjProvider:
            def get_cpu_score(self, name):
                return BenchmarkMatch(score=88.0, matched_key="x", tier="exact")
            def get_gpu_score(self, name):
                return None

        res = score([make_listing("OH")], provider=ObjProvider())
        comps = res.scored_listings[0].component_scores
        assert comps["cpu_score"] == 88.0
        assert comps["gpu_score"] is None

    def test_approximate_hardware_scores_lower_confidence_and_are_named(self) -> None:
        from src.services.hardware_benchmarks import BenchmarkMatch

        def provider(tier):
            class P:
                def get_cpu_score(self, name):
                    if tier is None:
                        return 80.0  # a plain number counts as exact data
                    return BenchmarkMatch(score=80.0, matched_key="x", tier=tier)
                def get_gpu_score(self, name):
                    return None
            return P()

        listing = with_specs(make_listing("E"), ram_channels=2)
        plain, listed, guess = (score([listing], provider=provider(t)).scored_listings[0]
                                for t in (None, "exact", "family"))
        assert plain.final_score == listed.final_score == guess.final_score
        assert plain.confidence - listed.confidence == pytest.approx(0.05)
        assert plain.confidence - guess.confidence == pytest.approx(0.10)
        assert any("according to the benchmark table" in r for r in listed.reasons)
        assert any("according to an estimate from similar models" in r for r in guess.reasons)

    def test_an_unknown_cpu_says_why(self) -> None:
        unlisted = score([make_listing("U", cpu_name="Mystery Chip")], provider=FakeProvider()).scored_listings[0]
        assert "CPU benchmark unknown: Mystery Chip is not in the benchmark table." in unlisted.reasons
        unnamed = score([make_listing("N", cpu_name=None)], provider=FakeProvider()).scored_listings[0]
        assert "CPU benchmark unknown: the ad does not name the CPU." in unnamed.reasons

    def test_no_provider_means_missing_hw_components(self) -> None:
        res = score([make_listing("NP")], provider=None)
        comps = res.scored_listings[0].component_scores
        assert comps["cpu_score"] is None
        assert comps["gpu_score"] is None


# --------------------------------------------------------------------------- #
# i) Missing hardware score → redistribution + confidence drop
# --------------------------------------------------------------------------- #


class TestMissingComponentRedistribution:
    def test_gpu_missing_redistributes_and_lowers_confidence(self) -> None:
        full_provider = FakeProvider(cpus={"intel core i5-8250u": 50.0},
                                     gpus={"nvidia mx250": 30.0})
        cpu_only = FakeProvider(cpus={"intel core i5-8250u": 50.0})
        l = make_listing("RD", gpu_name="NVIDIA MX250")
        with_both = score([l], provider=full_provider).scored_listings[0]
        without_gpu = score([l], provider=cpu_only).scored_listings[0]

        assert with_both.component_scores["gpu_score"] is not None
        assert without_gpu.component_scores["gpu_score"] is None
        # Confidence reduced by exactly the unknown-hw penalty (default 0.30)
        assert without_gpu.confidence == pytest.approx(with_both.confidence - 0.30, abs=1e-6)
        # Final score is still computed over known weights only (no zero-fill):
        # it must not collapse toward 0 just because GPU is unknown.
        assert without_gpu.final_score >= min(with_both.final_score, 100.0) - 0.1 * 0  # sanity
        assert 0.0 <= without_gpu.final_score <= 100.0

    def test_single_known_component_used_for_performance(self) -> None:
        cpu_only = FakeProvider(cpus={"intel core i5-8250u": 50.0})
        res = score([make_listing("SK")], provider=cpu_only)
        s = res.scored_listings[0]
        assert s.performance_score == 50.0  # falls back to the known CPU score


# --------------------------------------------------------------------------- #
# j) performance_per_price mode
# --------------------------------------------------------------------------- #


class TestPerformancePerPriceMode:
    def test_cheaper_weaker_beats_expensive_stronger(self) -> None:
        provider = FakeProvider(
            cpus={"budget cpu": 50.0, "beast cpu": 90.0},
            gpus={"basic gpu": 20.0, "top gpu": 90.0},
        )
        profile = make_profile(description="general use")
        beast = make_listing("BEAST", price_bam=1800, cpu_name="Beast CPU", gpu_name="Top GPU")
        value = make_listing("VALUE", price_bam=600, cpu_name="Budget CPU", gpu_name="Basic GPU")
        res = score([beast, value], profile, provider, mode="performance_per_price")
        assert res.scored_listings[0].listing.listing_id == "VALUE"
        assert res.scored_listings[0].performance_per_price > \
               res.scored_listings[1].performance_per_price

    def test_no_division_by_zero(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 50.0})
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
        provider = FakeProvider(cpus={"intel core i5-8250u": 50.0, "intel core i7-8650u": 70.0})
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
        provider = FakeProvider(cpus={"intel core i5-8250u": 50.0})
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
        # Screen and battery are worked out for every ad, weighed or not.
        assert set(s.component_scores) == set(DEFAULT_WEIGHTS) | {"screen", "battery"}

    def test_best_value_sort_tiebreaks(self) -> None:
        a = make_listing("A", price_bam=500)
        b = make_listing("B", price_bam=700)
        res = score([b, a])
        assert [s.listing.listing_id for s in res.scored_listings] == ["A", "B"]

    def test_mode_defaults_to_the_profile(self) -> None:
        profile = make_profile().model_copy(update={"mode": "cheapest_acceptable"})
        assert score([make_listing("M")], profile).mode == "cheapest_acceptable"
        assert score([make_listing("M")], profile, mode="best_value").mode == "best_value"

    def test_hdd_is_not_praised_as_ssd(self) -> None:
        res = score([make_listing("H", storage_type="HDD", storage_gb=2000)])
        assert not any("SSD" in r for r in res.scored_listings[0].reasons)

    def test_one_terabyte_drive_gets_the_terabyte_score(self) -> None:
        assert _storage_score(1000, "SSD") == _storage_score(1024, "SSD")
        assert _storage_score(1000, "SSD") > _storage_score(512, "SSD")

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
        provider = FakeProvider(cpus={"intel core i5-8250u": 50.0})
        r1 = score([make_listing("D1"), make_listing("D2", price_bam=500)], provider=provider)
        r2 = score([make_listing("D1"), make_listing("D2", price_bam=500)], provider=provider)
        assert [s.final_score for s in r1.scored_listings] == \
               [s.final_score for s in r2.scored_listings]


# --------------------------------------------------------------------------- #
# m) Low confidence shrinks the score
# --------------------------------------------------------------------------- #


def with_specs(listing: Listing, **changes) -> Listing:
    return listing.model_copy(
        update={"parsed_specs": listing.parsed_specs.model_copy(update=changes)}
    )


class TestConfidenceScaledScore:
    def test_a_zero_confidence_listing_keeps_half_its_score(self) -> None:
        unknown = make_listing("UNK", cpu_name=None, confidence=0.6)
        s = score([unknown]).scored_listings[0]
        assert s.confidence == 0.0
        assert s.final_score == pytest.approx(s.weighted_score * 0.5, abs=0.1)
        assert any("Score lowered from" in r and "0%" in r for r in s.reasons)

    def test_a_confident_listing_keeps_its_whole_score(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 50.0},
                                gpus={"intel uhd graphics 620": 5.0})
        listing = make_listing("OK", gpu_name="Intel UHD Graphics 620")
        listing = with_specs(listing, ram_channels=2)
        s = score([listing], provider=provider).scored_listings[0]
        assert s.confidence == 1.0
        assert s.final_score == s.weighted_score
        assert not any("Score lowered" in r for r in s.reasons)

    def test_unknown_hardware_no_longer_tops_checked_hardware(self) -> None:
        """The old failure: an ad with unknown CPU and GPU ranked first because
        its missing weight went to its good price."""
        provider = FakeProvider(cpus={"intel core i5-1235u": 52.0},
                                gpus={"intel iris xe graphics": 14.0})
        profile = make_profile(filters=ProfileFilters(price_min=300, price_max=1500))
        unknown = make_listing("UNK", price_bam=600, cpu_name=None, confidence=0.6)
        known = make_listing("KNOWN", price_bam=800, cpu_name="Intel Core i5-1235U",
                             gpu_name="Intel Iris Xe Graphics", confidence=0.9)
        res = score([unknown, known], profile, provider)
        by_id = {s.listing.listing_id: s for s in res.scored_listings}
        assert by_id["UNK"].weighted_score > by_id["KNOWN"].weighted_score
        assert [s.listing.listing_id for s in res.scored_listings] == ["KNOWN", "UNK"]

    @pytest.mark.parametrize(("conf", "factor"), [(1.0, 1.0), (0.6, 1.0), (0.3, 0.75), (0.0, 0.5)])
    def test_trust_factor(self, conf, factor) -> None:
        assert ScoringEngine(make_profile()).trust_factor(conf) == pytest.approx(factor)

    def test_the_factor_is_configurable(self) -> None:
        from types import SimpleNamespace

        from src.config import ScoringConfig

        cfg = SimpleNamespace(scoring=ScoringConfig(
            default_profile="Test Profile", full_trust_confidence=0.8,
            zero_confidence_score_factor=0.2,
        ))
        engine = ScoringEngine(make_profile(), app_config=cfg)
        assert engine.trust_factor(0.0) == pytest.approx(0.2)
        assert engine.trust_factor(0.4) == pytest.approx(0.6)
        assert engine.trust_factor(0.8) == 1.0

    def test_cheapest_acceptable_puts_unsure_listings_last(self) -> None:
        provider = FakeProvider(cpus={"intel core i5-8250u": 50.0})
        cheap_unknown = make_listing("UNK", price_bam=300, cpu_name=None, confidence=0.6)
        dearer_known = make_listing("KNOWN", price_bam=600)
        res = score([cheap_unknown, dearer_known], provider=provider, mode="cheapest_acceptable")
        assert [s.listing.listing_id for s in res.scored_listings] == ["KNOWN", "UNK"]


# --------------------------------------------------------------------------- #
# n) RAM type and speed; graphics built into the CPU
# --------------------------------------------------------------------------- #


class TestRamTypeAndSpeed:
    def test_type_moves_the_score(self) -> None:
        assert _ram_score(16, "DDR5") > _ram_score(16, "DDR4") == _ram_score(16) > _ram_score(16, "DDR3")
        assert _ram_score(16, "LPDDR5X") == _ram_score(16, "DDR5")

    def test_speed_moves_it_less(self) -> None:
        assert _ram_score(16, "DDR4", 2400) < _ram_score(16, "DDR4") < _ram_score(16, "DDR4", 3600)
        # The fastest DDR4 does not catch up with ordinary DDR5.
        assert _ram_score(16, "DDR4", 4800) < _ram_score(16, "DDR5", 4800)

    def test_size_still_comes_first(self) -> None:
        assert _ram_score(8, "DDR5", 6400) < _ram_score(16, "DDR3", 1600)

    def test_reasons_name_the_memory(self) -> None:
        fast = with_specs(make_listing("D5"), ram_type="DDR5", ram_speed_mts=5600)
        old = with_specs(make_listing("D3", ram_gb=8), ram_type="DDR3")
        res = score([fast, old])
        reasons = {s.listing.listing_id: s.reasons for s in res.scored_listings}
        assert "16 GB DDR5 RAM meets the requirement comfortably." in reasons["D5"]
        assert any("Old DDR3 memory" in r for r in reasons["D3"])
        by_id = {s.listing.listing_id: s for s in res.scored_listings}
        assert by_id["D5"].component_scores["ram"] > _ram_score(16)


def test_graphics_built_into_the_cpu_are_scored_and_named() -> None:
    listing = make_listing("IG", cpu_name="AMD Ryzen 7 8845HS")
    listing = with_specs(listing, gpu=GpuSpecs(
        normalized_name="AMD Radeon 780M", gpu_type="integrated", is_dedicated=False, from_cpu=True,
    ))
    provider = FakeProvider(cpus={"amd ryzen 7 8845hs": 85.0}, gpus={"amd radeon 780m": 32.0})
    s = score([listing], provider=provider).scored_listings[0]
    assert s.component_scores["gpu_score"] == 32.0
    assert "Graphics: AMD Radeon 780M, built into the CPU." in s.reasons


# --------------------------------------------------------------------------- #
# Screen and battery
# --------------------------------------------------------------------------- #


def with_extras(listing: Listing, screen: ScreenSpecs | None = None, battery_wh: float | None = None,
                **specs) -> Listing:
    return listing.model_copy(update={"parsed_specs": listing.parsed_specs.model_copy(
        update={"screen": screen, "battery_wh": battery_wh, **specs})})


class TestPreferredSizeAndMake:
    WEIGHTS = {"ram": 50, "size": 25, "make": 25}

    def scored(self, **preferred):
        profile = make_profile(weights=self.WEIGHTS).model_copy(update=preferred)
        return {s.listing.listing_id: s for s in score(sized_ads(), profile).scored_listings}

    def test_what_is_liked_better_scores_higher(self) -> None:
        ads = self.scored(preferred_sizes=["small", "medium"], preferred_makes=["dell"])
        assert ads["medium"].final_score > ads["small"].final_score > ads["large"].final_score
        assert ads["medium"].component_scores["size"] == 100 and ads["large"].component_scores["size"] == 0
        assert "Its screen's size, 15.6″, is one the profile prefers." in ads["medium"].reasons
        assert "Its make, Dell, is one the profile prefers." in ads["medium"].reasons
        assert not any("prefers" in reason for reason in ads["large"].reasons)

    def test_an_ad_that_does_not_say_loses_neither_points_nor_confidence(self) -> None:
        ad = self.scored(preferred_sizes=["small"], preferred_makes=["dell"])["unsaid"]
        assert ad.component_scores["size"] is None and ad.component_scores["make"] is None
        plain = self.scored()["unsaid"]
        assert (ad.final_score, ad.confidence) == (plain.final_score, plain.confidence)


class TestScreenAndBattery:
    def test_screen_score(self) -> None:
        from src.services.scoring_engine import screen_score

        budget = ScreenSpecs(width_px=1920, height_px=1080, panel="IPS", refresh_hz=60, nits=250, gamut_p3_pct=45)
        oled = ScreenSpecs(width_px=2880, height_px=1800, panel="OLED", refresh_hz=120, nits=400, gamut_p3_pct=100)
        # A typical screen scores 50, so saying "FHD" costs an ad nothing against saying nothing.
        assert screen_score(ScreenSpecs(width_px=1920, height_px=1080)) == 50.0
        assert screen_score(budget) == pytest.approx(48.3, abs=0.1)  # a little dim
        assert screen_score(ScreenSpecs(width_px=1366, height_px=768, panel="TN")) == pytest.approx(5.0, abs=0.1)
        assert screen_score(oled) == 100.0
        assert screen_score(ScreenSpecs(nits=400)) is None and screen_score(None) is None

    @pytest.mark.parametrize(
        ("cpu", "model", "dedicated", "health", "hours"),
        [
            ("Apple M2", "M2", None, None, 15.3),          # 52.6 Wh MacBook Air
            ("Intel Core i5-1235U", "1235U", None, None, 7.9),
            ("Intel Core i7-12700H", "12700H", None, None, 5.8),
            ("Intel Core i7-12700H", "12700H", True, None, 3.7),
            ("Intel Core i5-1235U", "1235U", None, "50%", 3.9),
        ],
    )
    def test_battery_hours(self, cpu, model, dedicated, health, hours) -> None:
        from src.services.scoring_engine import battery_hours

        specs = ParsedSpecs(cpu=CpuSpecs(normalized_name=cpu, model=model), gpu=GpuSpecs(is_dedicated=dedicated),
                            battery_wh=52.6, battery_health=health)
        assert battery_hours(specs) == pytest.approx(hours, abs=0.1)

    def test_the_hours_the_seller_gives_count_without_a_capacity(self) -> None:
        said = with_extras(make_listing("S"), battery_hours=3.0)
        profile = make_profile(weights={"battery": 50, "ram": 50})
        deal = score([said], profile).scored_listings[0]
        assert deal.component_scores["battery"] == 20.0
        assert "Battery: up to 3 hours, the seller says (20/100)." in deal.reasons

    def test_unknown_screen_or_battery_costs_no_confidence(self) -> None:
        profile = make_profile(weights={**DEFAULT_WEIGHTS, "screen": 10, "battery": 10})
        plain = score([make_listing("A")], profile).scored_listings[0]
        assert plain.component_scores["screen"] is None and plain.component_scores["battery"] is None
        assert plain.confidence == score([make_listing("A")]).scored_listings[0].confidence

    def test_a_better_screen_ranks_higher_when_the_profile_weighs_it(self) -> None:
        profile = make_profile(weights={**DEFAULT_WEIGHTS, "screen": 20})
        dim = with_extras(make_listing("DIM"), ScreenSpecs(width_px=1366, height_px=768, panel="TN"))
        oled = with_extras(make_listing("OLED"), ScreenSpecs(width_px=2880, height_px=1800, panel="OLED"))
        res = score([dim, oled], profile)
        assert [s.listing.listing_id for s in res.scored_listings] == ["OLED", "DIM"]
        reasons = res.scored_listings[0].reasons
        assert any(r.startswith("Screen: 2880 × 1800 OLED") for r in reasons)
        # Without the weight, the screen changes nothing.
        flat = score([dim, oled])
        assert flat.scored_listings[0].final_score == flat.scored_listings[1].final_score

    def test_battery_reason(self) -> None:
        profile = make_profile(weights={**DEFAULT_WEIGHTS, "battery": 10})
        listing = with_extras(make_listing("B"), battery_wh=56.0)
        reasons = score([listing], profile).scored_listings[0].reasons
        assert "Battery: 56 Wh, about 8 hours of light use (56/100)." in reasons
