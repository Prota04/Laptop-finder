"""Which ads are worth reading the page of: the best score an ad could get
once its page fills in what the ad leaves open. Fully offline."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from src.config import AppConfig
from src.services import best_case as bc
from src.services.best_case import INTEGRATED_GPU_CEILING, ProfileBar, best_case, could_be_a_deal
from src.services.listing_parser import ListingParser
from src.storage.database import Storage
from tests.fakes.scheduler_fakes import make_raw_listing
from tests.unit.test_ad_pages import PageAdapter, pipeline, raw

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def config(base_config_dict, *profiles) -> AppConfig:
    """Profiles priced 1000–2000 KM, scored half on price, half on the GPU.

    The price score's budget side falls from 100 at 1000 KM to 0 at 2000 KM;
    its market side, two thirds of it, is at its best (100) until the page
    names the hardware. So an ad's best case is
    ``(200 + budget points) / 6 + GPU ceiling / 2``; alerts start at 75.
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


def worth(cfg, listing) -> bool:
    return (listing.source, listing.listing_id) in could_be_a_deal([listing], bars(cfg), cfg, now=NOW)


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
        best = best_case(ad(cfg, "Lenovo IdeaPad 16GB 512GB", 1500, integrated=True))
        assert best.parsed_specs.gpu.is_dedicated is False
        assert bc._Ceilings().get_gpu_score(best.parsed_specs.gpu.normalized_name) == INTEGRATED_GPU_CEILING

    def test_apple_gpus_are_not_capped(self, base_config_dict):
        cfg = config(base_config_dict)
        best = best_case(ad(cfg, "Apple MacBook Air 16GB 512GB", 1500, integrated=True))
        assert bc._Ceilings().get_gpu_score(best.parsed_specs.gpu.normalized_name) == 100.0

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

    def test_too_old_rules_it_out(self, base_config_dict):
        data = config(base_config_dict).model_dump(mode="json")
        data["profiles"][0]["filters"]["max_listing_age_hours"] = 48
        cfg = AppConfig.model_validate(data)
        assert not worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB", 1000, posted_hours_ago=72))
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB", 1000, posted_hours_ago=24))

    def test_any_profile_is_enough(self, base_config_dict):
        cfg = config(base_config_dict, {"name": "Lenient", "notify_min_score": 55})
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB 512GB", 1500, integrated=True))  # 67: < 75, >= 55

    def test_a_profile_without_a_price_ceiling_rules_out_by_filters_only(self, base_config_dict):
        data = copy.deepcopy(base_config_dict)
        data["profiles"] = [{
            "name": "Best Value Laptop", "active": True, "filters": {"ram_min_gb": 16},
            "weights": {"price_value": 50, "gpu_score": 50},
        }]
        cfg = AppConfig.model_validate(data)
        assert worth(cfg, ad(cfg, "Lenovo IdeaPad 16GB 512GB", 9000))
        assert not worth(cfg, ad(cfg, "Lenovo IdeaPad 8GB RAM", 9000))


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
        base_config_dict["notification"]["minimum_score"] = 90
        # Budget 1000–2500 KM, half price, half CPU, alerts from 90:
        # at 2400 KM the best case is 84, at 1500 KM it is 94.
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
        base_config_dict["notification"]["minimum_score"] = 90
        # At 2400 KM the best case is 84, under the alert score; at 1500 KM, 94.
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

        monkeypatch.setattr("src.services.scheduler.could_be_a_deal", broken)
        st = Storage(tmp_path / "p.db")
        adapter = PageAdapter(listings=[raw("A1", "HP 250R Core 7", 2400)], pages={"A1": {}})
        try:
            result = await pipeline(base_config_dict, st, adapter).run_once()
        finally:
            st.close()
        assert adapter.page_requests == ["A1"]
        assert any("worth reading" in w for w in result.warnings)
