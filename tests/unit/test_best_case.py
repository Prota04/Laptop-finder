"""Which ads are worth reading the page of: the best score an ad could get
once its page fills in what the ad leaves open. Fully offline."""

from __future__ import annotations

import copy
import math
from datetime import datetime, timedelta, timezone

import pytest

from src.config import AppConfig
from src.services import best_case as bc
from src.services.best_case import INTEGRATED_GPU_CEILING, ProfileBar, best_case, could_be_a_deal
from src.services.hardware_benchmarks import benchmark_score
from src.services.listing_parser import ListingParser
from src.services.memory_power import TWO_CHANNELS
from src.services.market_price import Defaults, MarketPrices, PriceJudgement
from src.storage.database import Storage
from tests.fakes.scheduler_fakes import make_raw_listing
from tests.unit.test_ad_pages import PageAdapter, pipeline, raw

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def config(base_config_dict, *profiles) -> AppConfig:
    """Profiles priced 1000–2000 KM, scored half on price, half on the GPU.

    The price score's budget side falls from 100 at 1000 KM to 0 at 2000 KM;
    its market side, two thirds of it, is 100 against :class:`Bargain`. So an
    ad's best case is ``(200 + budget points) / 6 + GPU ceiling / 2``; alerts
    start at 75.
    """
    data = copy.deepcopy(base_config_dict)
    base = {
        "name": "Best Value Laptop", "active": True,
        "filters": {"price_min": 1000, "price_max": 2000, "ram_min_gb": 16},
        "weights": {"price_value": 50, "gpu_score": 50},
    }
    data["profiles"] = [base] + [
        {**copy.deepcopy(base), **p, "filters": {**base["filters"], **p.get("filters", {})}} for p in profiles
    ]
    return AppConfig.model_validate(data)


def ad(cfg: AppConfig, title: str, price: float, *, integrated: bool = False, posted_hours_ago: float | None = None):
    r = make_raw_listing("A1", title, price, cpu=None, ram_gb=0, storage_gb=0)
    if posted_hours_ago is not None:
        r.fields["posted_text"] = (NOW - timedelta(hours=posted_hours_ago)).isoformat()
    listing = ListingParser(cfg).parse([r], None).listings[0]
    if integrated:
        gpu = listing.parsed_specs.gpu.model_copy(update={"is_dedicated": False, "gpu_type": "integrated"})
        listing = listing.model_copy(update={"parsed_specs": listing.parsed_specs.model_copy(update={"gpu": gpu})})
    return listing


def bars(cfg: AppConfig) -> list[ProfileBar]:
    return [
        ProfileBar(p, p.mode, p.notify_min_score if p.notify_min_score is not None else cfg.notification.minimum_score)
        for p in cfg.active_profiles
    ]


class Bargain:
    """A market where every price is far below what similar ads ask."""

    def judge(self, listing, price_eur, cpu, gpu):
        return PriceJudgement(100.0, math.inf)


def worth(cfg, listing, market=Bargain()) -> bool:
    keep = could_be_a_deal([listing], bars(cfg), cfg, market=market, now=NOW)
    return (listing.source, listing.listing_id) in keep


def ceilings(listing, partly_named=None) -> tuple[float, float]:
    """(CPU, GPU) scores of the ad's best case."""
    specs = best_case(listing, None, partly_named or {}).parsed_specs
    return (bc._Ceilings().get_cpu_score(specs.cpu.normalized_name),
            bc._Ceilings().get_gpu_score(specs.gpu.normalized_name))


# --------------------------------------------------------------------------- #
# The best case
# --------------------------------------------------------------------------- #


class TestBestCase:
    def test_fills_what_the_ad_leaves_open_at_its_best(self, base_config_dict):
        cfg = config(base_config_dict)
        listing = ad(cfg, "Lenovo IdeaPad Slim 3 83K101HVHV", 1500)
        best = best_case(listing).parsed_specs
        assert (best.ram_gb, best.ram_type, best.storage_gb, best.storage_type) == (64, "LPDDR5X", 4096, "SSD")
        assert best.gpu.is_dedicated is True
        assert best_case(listing).confidence == 1.0

    def test_keeps_what_the_ad_states(self, base_config_dict):
        cfg = config(base_config_dict)
        listing = ad(cfg, "Lenovo IdeaPad 8GB RAM 256GB HDD", 1500)
        best = best_case(listing)
        assert (best.parsed_specs.ram_gb, best.parsed_specs.storage_gb, best.parsed_specs.storage_type) == (8, 256, "HDD")
        assert (best.price, best.condition, best.title) == (listing.price, listing.condition, listing.title)

    def test_an_integrated_gpu_stays_integrated_and_capped(self, base_config_dict):
        cfg = config(base_config_dict)
        listing = ad(cfg, "Lenovo IdeaPad 16GB 512GB", 1500, integrated=True)
        assert best_case(listing).parsed_specs.gpu.is_dedicated is False
        # With two memory channels, as the best case has, it scores the ceiling.
        cpu, gpu = ceilings(listing)
        assert (cpu, gpu * TWO_CHANNELS) == (100.0, pytest.approx(INTEGRATED_GPU_CEILING, abs=0.1))

    def test_apple_gpus_are_not_capped(self, base_config_dict):
        cfg = config(base_config_dict)
        assert ceilings(ad(cfg, "Apple MacBook Air 16GB 512GB", 1500, integrated=True)) == (100.0, 100.0)

    @pytest.mark.parametrize("title, expected", [
        ("HP ProBook i5 16GB", 84.0),
        ("HP ProBook i5 11th gen 16GB", 49.0),
        ("HP ProBook i9 16GB", 100.0),  # not listed: could be anything
        ("HP ProBook 16GB", 100.0),
    ])
    def test_a_partly_named_cpu_is_at_most_the_best_of_its_name(self, base_config_dict, title, expected):
        listing = ad(config(base_config_dict), title, 1500)
        assert ceilings(listing, {"intel core i5": 84.0, "intel core i5 11th gen": 49.0})[0] == expected

    def test_hardware_the_ad_names_keeps_its_own_score(self, base_config_dict):
        listing = ad(config(base_config_dict), "Gaming laptop i5-10300H GTX 1650 16GB", 1500)
        specs = listing.parsed_specs
        assert ceilings(listing) == (
            benchmark_score("cpu", specs.cpu.normalized_name).score,
            benchmark_score("gpu", specs.gpu.normalized_name).score,
        )

    def test_a_cpu_taken_from_other_ads_may_be_wrong(self, base_config_dict):
        listing = ad(config(base_config_dict), "HP ProBook i5 16GB", 1500)
        cpu = listing.parsed_specs.cpu.model_copy(update={"inferred_from": "2 other ads for the HP ProBook"})
        specs = listing.parsed_specs.model_copy(update={"cpu": cpu})
        assert ceilings(listing.model_copy(update={"parsed_specs": specs}), {"intel core i5": 84.0})[0] == 100.0

    def test_unknown_os_counts_as_the_one_required(self, base_config_dict):
        cfg = config(base_config_dict, {"name": "Win", "filters": {"required_os": ["Windows"]}})
        listing = ad(cfg, "Lenovo IdeaPad 16GB 512GB", 1500)
        assert best_case(listing, cfg.get_profile("Win")).parsed_specs.operating_system == "Windows"


# --------------------------------------------------------------------------- #
# Could the page make it a deal?
# --------------------------------------------------------------------------- #


class TestCouldBeADeal:
    @pytest.mark.parametrize(
        ("price", "integrated", "expected"),
        [
            (1200, False, True),   # best case 97
            (2000, False, True),   # 83: the top of the budget, but the page may name hardware worth far more
            (1000, True, True),    # 75: exactly the alert score
            (1100, True, False),   # 73: the GPU can be at most an integrated one
            (1500, True, False),   # 67
        ],
    )
    def test_best_case_against_the_alert_score(self, base_config_dict, price, integrated, expected):
        cfg = config(base_config_dict)
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB 512GB", price, integrated=integrated)) is expected

    def test_a_stated_fact_that_fails_a_filter_rules_it_out(self, base_config_dict):
        cfg = config(base_config_dict)
        assert not worth(cfg, ad(cfg, "Lenovo IdeaPad 8GB RAM", 1000))

    def test_an_unknown_fact_does_not(self, base_config_dict):
        cfg = config(base_config_dict)
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad", 1000))  # the page may say 16 GB

    def test_hardware_that_cannot_reach_a_minimum_rules_it_out(self, base_config_dict):
        data = config(base_config_dict).model_dump(mode="json")
        data["profiles"][0]["filters"]["gpu_min_score"] = 60  # an integrated one is at most 50
        cfg = AppConfig.model_validate(data)
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB 512GB", 1000))  # the page may name a fast card
        assert not worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB 512GB", 1000, integrated=True))

    def test_too_old_rules_it_out(self, base_config_dict):
        data = config(base_config_dict).model_dump(mode="json")
        data["profiles"][0]["filters"]["max_listing_age_hours"] = 48
        cfg = AppConfig.model_validate(data)
        assert not worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB", 1000, posted_hours_ago=72))
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB", 1000, posted_hours_ago=24))

    def test_any_profile_is_enough(self, base_config_dict):
        cfg = config(base_config_dict, {"name": "Lenient", "notify_min_score": 55})
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB 512GB", 1500, integrated=True))  # 67: < 75, >= 55

    def test_the_price_is_judged_against_the_best_the_hardware_can_be(self, base_config_dict):
        # Ads ask 100 EUR x e^(CPU / 40): 1218 EUR for a CPU scoring 100, 340 EUR
        # for the best 11th-gen i5 (49.2). 600 EUR is cheap for one, dear for the other.
        market = MarketPrices(
            coefficients=(math.log(100), 1 / 40, *[0.0] * 25), typical_miss=0.2, ads=500,
            defaults=Defaults(gpu=20.0, ram_gb=16.0, storage_gb=512.0, newest=2026),
        )
        cfg = config(base_config_dict)
        price = 600 * 1.95583
        assert worth(cfg, ad(cfg, "HP ProBook 16GB 512GB", price), market)
        assert not worth(cfg, ad(cfg, "HP ProBook i5 11th gen 16GB 512GB", price), market)

    def test_a_profile_without_a_price_ceiling(self, base_config_dict):
        data = copy.deepcopy(base_config_dict)
        data["profiles"] = [{
            "name": "Best Value Laptop", "active": True, "filters": {"ram_min_gb": 16},
            "weights": {"price_value": 50, "gpu_score": 50},
        }]
        cfg = AppConfig.model_validate(data)
        # The dearest ad on offer may be dearer still, so any price counts as low ...
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB 512GB", 9000))
        # ... but the filters and the hardware the ad names still decide.
        assert not worth(cfg, ad(cfg, "Lenovo IdeaPad 8GB RAM", 9000))
        assert not worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB GTX 1650", 9000), market=None)


def test_the_screen_and_battery_the_ad_leaves_open_are_at_their_best(base_config_dict):
    cfg = AppConfig.model_validate(base_config_dict)
    best = best_case(ad(cfg, "Lenovo IdeaPad 15 FHD 60Hz", 900)).parsed_specs
    # What the ad says stays; the rest is the best there is.
    assert (best.screen.width_px, best.screen.refresh_hz) == (1920, 60)
    assert (best.screen.panel, best.screen.nits, best.screen.gamut_p3_pct) == ("OLED", 600, 100)
    assert best.battery_wh == 100.0


# --------------------------------------------------------------------------- #
# In the pipeline
# --------------------------------------------------------------------------- #


class TestAdPageStep:
    @pytest.mark.asyncio
    async def test_ads_that_cannot_be_deals_give_their_place_to_ones_that_can(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        base_config_dict["notification"]["minimum_score"] = 70
        # Budget 1000–2500 KM, half price, half CPU, alerts from 70 (two ads make no
        # market): the best case is 53 for a Core 7 (at most 100) at 2400 KM, and
        # 75 for a Core 5 (at most 84) at 1500 KM.
        adapter = PageAdapter(
            listings=[raw("NEW", "HP 250R Core 7", 2400, hours_old=1), raw("OLD", "Dell Core 5", 1500, hours_old=5)],
            pages={"NEW": {}, "OLD": {}},
        )
        try:
            result = await pipeline(base_config_dict, st, adapter, pages_per_run=1).run_once()
        finally:
            st.close()
        assert adapter.page_requests == ["OLD"]  # the newest ad, but it could not be a deal
        assert result.ad_pages_read == 1 and result.ad_pages_ruled_out == 1

    @pytest.mark.asyncio
    async def test_older_ads_that_cannot_be_deals_get_what_is_left(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        base_config_dict["notification"]["minimum_score"] = 70
        # Best cases as above: 53 at 2400 KM, under the alert score; 75 at 1500 KM.
        listings = [raw("DEAR", "HP 250R Core 7", 2400, hours_old=1), raw("FAIR", "Dell Core 5", 1500, hours_old=5)]
        try:
            # A check that reads no pages stores both; to the next they are older ads.
            await pipeline(base_config_dict, st, PageAdapter(listings=listings), pages_per_run=0).run_once()
            adapter = PageAdapter(listings=listings, pages={"DEAR": {}, "FAIR": {}})
            result = await pipeline(base_config_dict, st, adapter).run_once()
        finally:
            st.close()
        assert adapter.page_requests == ["FAIR", "DEAR"]  # the one that could be a deal first, though older
        assert result.ad_pages_read == 2 and result.ad_pages_ruled_out == 1

    @pytest.mark.asyncio
    async def test_a_new_ad_that_cannot_be_a_deal_waits_until_it_is_older(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        base_config_dict["notification"]["minimum_score"] = 90
        adapter = PageAdapter(listings=[raw("DEAR", "HP 250R Core 7", 2400)], pages={"DEAR": {}})
        try:
            await pipeline(base_config_dict, st, adapter).run_once()
            assert adapter.page_requests == []  # its page cannot hold up the alerts
            await pipeline(base_config_dict, st, adapter).run_once()
            assert adapter.page_requests == ["DEAR"]  # an older ad now: read with what is left
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_if_it_cannot_be_worked_out_every_page_is_read(self, base_config_dict, tmp_path, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("scoring broke")

        monkeypatch.setattr("src.services.scheduler.could_be_a_deal_steps", broken)
        st = Storage(tmp_path / "p.db")
        adapter = PageAdapter(listings=[raw("A1", "HP 250R Core 7", 2400)], pages={"A1": {}})
        try:
            result = await pipeline(base_config_dict, st, adapter).run_once()
        finally:
            st.close()
        assert adapter.page_requests == ["A1"]
        assert any("worth reading" in w for w in result.warnings)
