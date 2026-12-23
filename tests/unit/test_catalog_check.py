"""An ad checked against the maker's specs for its laptop (``src/services/catalog_check.py``)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.models.domain import GpuSpecs, Listing
from src.services.catalog_check import DISAGREEMENT_SHARE, UPGRADE_SHARE, check_against_maker, maker_specs
from src.services.listing_parser import parse_specs, spec_confidence
from src.sources.spec_catalog import CatalogAnswer

SOURCE = "HP's parts list for the HP B9YX4ET"
COSTS = {"cpu": 0.3, "gpu": 0.3, "ram": 0.15, "storage": 0.15}
#: B9YX4ET as HP's parts list has it.
HP = CatalogAnswer(
    "partsurfer", found=True, cpu="Intel Core Ultra 5 225U", dedicated=False, ram_gb=8, ram_type="DDR5",
    ram_speed_mts=5600, storage_gb=512, storage_type="SSD", screen_inches=16.0, facts={"battery": "56 Wh"},
)


class Scores:
    """Benchmark scores by name, as the scoring engine's provider answers them."""

    TABLE = {
        "Intel Core Ultra 5 225U": 45.0, "Intel Core Ultra 7 255U": 50.0, "Intel Core i7-1255U": 43.0,
        "NVIDIA GeForce RTX 3050 Laptop": 49.0, "Intel Graphics 4Xe": 15.0,
    }

    def get_cpu_score(self, name):
        return SimpleNamespace(score=self.TABLE[name]) if name in self.TABLE else None

    get_gpu_score = get_cpu_score


def ad(title: str, *, description: str = "", price: float = 1000.0, **kw) -> Listing:
    specs = parse_specs(title, description, {})
    return Listing(
        listing_id="x", title=title, description=description, price=price, currency="BAM",
        parsed_specs=specs, confidence=spec_confidence(specs, price), **kw,
    )


def check(listing: Listing, answer: CatalogAnswer = HP, scores=Scores()) -> Listing:
    return check_against_maker(listing, answer, SOURCE, scores=scores, missing_costs=COSTS)


def test_what_the_ad_leaves_out_is_taken_from_the_makers_specs():
    target = ad("HP ProBook 4 G1i 16 B9YX4ET")
    got = check(target)
    specs = got.parsed_specs
    assert (specs.cpu.normalized_name, specs.cpu.inferred_from, specs.cpu.inferred_exact) == (
        "Intel Core Ultra 5 225U", SOURCE, True)
    assert (specs.gpu.normalized_name, specs.gpu.from_cpu) == ("Intel Graphics 4Xe", True)
    assert (specs.ram_gb, specs.ram_type, specs.ram_speed_mts) == (8, "DDR5", 5600)
    assert (specs.storage_gb, specs.storage_type, specs.screen_size_inches) == (512, "SSD", 16.0)
    assert specs.catalog.taken == ["cpu", "ram", "storage", "screen"]
    assert specs.catalog.checked == ["cpu", "gpu", "ram", "storage", "screen"]
    assert specs.catalog.disagreed == {} and specs.catalog.facts == {"battery": "56 Wh"}
    assert got.confidence == round(target.confidence + spec_confidence(specs, 1000.0)
                                   - spec_confidence(target.parsed_specs, 1000.0), 2)
    assert got.confidence > target.confidence


def test_what_both_say_alike_stays():
    target = ad('HP ProBook 4 G1i 16" B9YX4ET Core Ultra 5 225U 8GB DDR5 5600 512GB SSD')
    got = check(target)
    assert got.parsed_specs.model_copy(update={"catalog": None, "battery_wh": None}) == target.parsed_specs
    assert got.parsed_specs.catalog.taken == [] and got.parsed_specs.catalog.disagreed == {}
    assert got.confidence == target.confidence
    # A part the ad names in part is completed: here the memory's speed.
    got = check(ad('HP ProBook 4 G1i 16" B9YX4ET Core Ultra 5 225U 8GB DDR5 512GB SSD'))
    assert got.parsed_specs.ram_speed_mts == 5600 and got.parsed_specs.catalog.taken == ["ram"]


def test_more_memory_or_storage_than_the_maker_gives_is_an_upgrade_at_a_little_confidence():
    target = ad("HP ProBook 4 G1i 16 B9YX4ET/16GB-1TB Core Ultra 5 225U 16GB DDR5 1TB SSD")
    got = check(target)
    specs = got.parsed_specs
    assert (specs.ram_gb, specs.storage_gb) == (16, 1024)
    assert specs.catalog.upgraded == {
        "ram": ("16 GB DDR5", "8 GB DDR5 5600 MT/s"), "storage": ("1 TB SSD", "512 GB SSD"),
    }
    assert specs.catalog.disagreed == {} and specs.ram_speed_mts == 5600  # still completed
    assert got.confidence == pytest.approx(target.confidence - UPGRADE_SHARE * (0.15 + 0.15), abs=0.005)
    assert UPGRADE_SHARE < DISAGREEMENT_SHARE


def test_less_is_a_disagreement_at_half_the_cost_of_a_missing_part():
    hp = CatalogAnswer("partsurfer", True, ram_gb=16, storage_gb=1024)
    target = ad("HP ProBook 4 G1i 16 B9YX4ET Core Ultra 5 225U 8GB DDR5 512GB SSD")
    got = check(target, hp)
    specs = got.parsed_specs
    assert (specs.ram_gb, specs.storage_gb) == (8, 512)  # the ad's, the worse
    assert specs.catalog.disagreed == {"ram": ("8 GB DDR5", "16 GB"), "storage": ("512 GB SSD", "1 TB")}
    assert specs.catalog.upgraded == {}
    assert got.confidence == pytest.approx(target.confidence - DISAGREEMENT_SHARE * (0.15 + 0.15), abs=0.005)


def test_two_figures_in_the_ad_are_settled_by_the_makers():
    target = ad("HP ProBook 4 G1i 16 B9YX4ET Core Ultra 5 225U 8GB 512GB", description="16GB RAM")
    assert target.parsed_specs.also_said == {"ram": "16 GB"}
    got = check(target)
    assert got.parsed_specs.also_said == {} and got.parsed_specs.ram_gb == 8
    assert got.confidence == pytest.approx(target.confidence + 0.05)
    no_memory = CatalogAnswer("icecat", found=True, screen_inches=16.0)
    assert check(target, no_memory).parsed_specs.also_said == {"ram": "16 GB"}


def test_an_hdd_is_worse_than_an_ssd():
    got = check(ad("HP ProBook 4 G1i 16 B9YX4ET 512GB SSD"), CatalogAnswer("partsurfer", True, storage_type="HDD"))
    assert got.parsed_specs.storage_type == "HDD" and "storage" in got.parsed_specs.catalog.disagreed


def test_a_memory_speed_is_only_completed():
    # Catalogs give a module's rated speed; the laptop may run it slower.
    got = check(ad('HP ProBook 4 G1i 16" B9YX4ET Core Ultra 5 225U 8GB DDR5 5200 512GB SSD'))
    assert got.parsed_specs.ram_speed_mts == 5200 and got.parsed_specs.catalog.disagreed == {}


def test_older_memory_is_worse():
    got = check(ad("HP ProBook 4 G1i 16 B9YX4ET 8GB DDR5 5600"),
                CatalogAnswer("partsurfer", True, ram_type="DDR4", ram_speed_mts=3200))
    assert (got.parsed_specs.ram_type, got.parsed_specs.ram_speed_mts) == ("DDR4", 3200)


class TestCpu:
    def test_the_slower_one_counts(self):
        got = check(ad("HP ProBook 4 G1i 16 B9YX4ET Core Ultra 7 255U"))
        cpu = got.parsed_specs.cpu
        assert (cpu.normalized_name, cpu.inferred_from) == ("Intel Core Ultra 5 225U", None)
        assert got.parsed_specs.catalog.disagreed["cpu"] == ("Intel Core Ultra 7 255U", "Intel Core Ultra 5 225U")
        # ... and the ad's when it is the slower one.
        assert check(ad("HP ProBook 4 G1i 16 B9YX4ET i7-1255U")).parsed_specs.cpu.normalized_name == (
            "Intel Core i7-1255U")

    def test_the_ads_stays_when_the_worse_cannot_be_told(self):
        target = ad("HP ProBook 4 G1i 16 B9YX4ET Ryzen 5 7530U")  # not in the scores
        got = check(target)
        assert got.parsed_specs.cpu == target.parsed_specs.cpu
        assert "cpu" in got.parsed_specs.catalog.disagreed
        assert check(target, scores=None).parsed_specs.cpu == target.parsed_specs.cpu

    def test_a_cpu_the_ad_names_in_part_is_completed(self):
        got = check(ad("HP ProBook 4 G1i 16 B9YX4ET Core Ultra 5"))
        assert got.parsed_specs.cpu.normalized_name == "Intel Core Ultra 5 225U"
        assert "cpu" in got.parsed_specs.catalog.taken

    def test_one_that_contradicts_it_is_a_disagreement(self):
        got = check(ad("HP ProBook 4 G1i 16 B9YX4ET Ryzen 7"))
        assert got.parsed_specs.catalog.disagreed["cpu"] == ("AMD Ryzen 7", "Intel Core Ultra 5 225U")


class TestGraphics:
    RTX = CatalogAnswer("partsurfer", True, cpu="Intel Core Ultra 5 225U", gpu="NVIDIA GeForce RTX 3050")

    def test_a_dedicated_gpu_the_ad_leaves_out_is_taken(self):
        gpu = check(ad("HP Victus B9YX4ET Core Ultra 5 225U"), self.RTX).parsed_specs.gpu
        assert (gpu.normalized_name, gpu.is_dedicated, gpu.inferred_from) == (
            "NVIDIA GeForce RTX 3050 Laptop", True, SOURCE)

    def test_a_dedicated_gpu_the_ad_does_not_name_is_completed(self):
        # As an ad whose characteristics say only "graphics: dedicated" reads.
        target = ad("HP Victus 15-fb3004nm, B9YX4ET#BED")
        target = target.model_copy(update={"parsed_specs": target.parsed_specs.model_copy(update={
            "gpu": GpuSpecs(gpu_type="dedicated", is_dedicated=True)})})
        got = check(target, self.RTX)
        assert got.parsed_specs.gpu.normalized_name == "NVIDIA GeForce RTX 3050 Laptop"
        assert got.parsed_specs.catalog.taken == ["cpu", "gpu"] and got.parsed_specs.catalog.disagreed == {}

    def test_a_dedicated_gpu_the_specs_do_not_have_is_a_disagreement(self):
        got = check(ad("HP ProBook 4 G1i 16 B9YX4ET Core Ultra 5 225U RTX 3050"))
        assert got.parsed_specs.catalog.disagreed["gpu"] == ("NVIDIA GeForce RTX 3050 Laptop", "Intel Graphics 4Xe")
        assert (got.parsed_specs.gpu.normalized_name, got.parsed_specs.gpu.is_dedicated) == ("Intel Graphics 4Xe", False)

    def test_built_in_graphics_named_loosely_agree_with_specs_without_a_dedicated_gpu(self):
        got = check(ad("HP ProBook 4 G1i 16 B9YX4ET Core Ultra 5 225U Intel Iris Xe"))
        assert "gpu" not in got.parsed_specs.catalog.disagreed


class TestScreen:
    def test_the_makers_size_counts_at_no_cost(self):
        target = ad("HP ProBook 4 G1i B9YX4ET 12.5\" Core Ultra 5 225U 8GB DDR5 5600 512GB SSD")
        got = check(target)
        assert got.parsed_specs.screen_size_inches == 16.0
        assert got.parsed_specs.catalog.disagreed == {"screen": ("12.5″", "16″")}
        assert got.confidence == target.confidence

    def test_a_rounded_size_is_the_same_screen(self):
        got = check(ad("HP 250 G10 B9YX4ET 15.6\""), CatalogAnswer("partsurfer", True, screen_inches=15.0))
        assert got.parsed_specs.screen_size_inches == 15.6 and got.parsed_specs.catalog.disagreed == {}


def test_maker_specs_come_from_the_code_or_the_macbook_table():
    hp = ad("HP ProBook 4 G1i 16 B9YX4ET")
    assert maker_specs(hp, {"hp b9yx4et": HP}) == (HP, SOURCE)
    assert maker_specs(hp, {"hp b9yx4et": CatalogAnswer("partsurfer", False)}) is None
    answer, source = maker_specs(ad("Apple MacBook Neo 13 8GB/256GB"), {})
    assert (answer.cpu, source) == ("Apple A18 Pro", "Apple's specs for the MacBook Neo (13-inch, A18 Pro)")


def test_a_macbook_neo_gets_its_chip_and_memory_from_apples_specs():
    target = ad("Apple MacBook Neo 13 256GB")
    got = check_against_maker(target, *maker_specs(target, {}), scores=Scores(), missing_costs=COSTS)
    specs = got.parsed_specs
    assert (specs.cpu.normalized_name, specs.cpu.inferred_exact) == ("Apple A18 Pro", True)
    assert (specs.ram_gb, specs.ram_type, specs.ram_speed_mts) == (8, "LPDDR5X", 7500)
    assert specs.catalog.facts["battery"] == "36.5 Wh"


def test_parts_and_accessories_are_left_alone():
    target = ad("HP B9YX4ET matična ploča", is_accessory_or_parts=True)
    assert check(target) is target


def test_the_makers_screen_and_battery_come_first_then_the_ads():
    from src.models.domain import ScreenSpecs

    answer = CatalogAnswer(
        "icecat", found=True, cpu="Intel Core Ultra 5 225U",
        facts={"battery": "56 Wh", "screen": '40.6 cm (16") 1920 x 1200 pixels IPS 300 cd/m² 45%'},
    )
    target = ad('HP ProBook 4 G1i 16" B9YX4ET 2.5K 120Hz 60Wh')
    assert target.parsed_specs.screen == ScreenSpecs(width_px=2560, height_px=1600, refresh_hz=120)
    specs = check(target, answer).parsed_specs
    # The maker's resolution, panel, brightness and gamut; the ad's refresh rate, which they leave out.
    assert specs.screen == ScreenSpecs(
        width_px=1920, height_px=1200, panel="IPS", refresh_hz=120, nits=300, gamut_p3_pct=45)
    assert specs.battery_wh == 56.0
