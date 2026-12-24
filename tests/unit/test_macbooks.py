"""The MacBook specs kept locally (``src/services/macbooks.py``)."""

from __future__ import annotations

import pytest

from src.services.listing_parser import parse_specs
from src.services.hardware_benchmarks import benchmark_score
from src.services.macbooks import INTEL_CARDS, INTEL_CPUS, MACBOOKS, intel_macbook, macbook_specs
from src.services import spec_normalizer as sn


def specs_for(title: str):
    parsed = parse_specs(title, "", {})
    return macbook_specs(title, parsed.cpu, parsed.screen_size_inches)


def test_the_year_names_the_chip_when_one_model_is_left():
    answer, name = specs_for("Apple MacBook Air 13 2022 16GB 512GB")
    assert name == "MacBook Air (13-inch, M2, 2022)"
    assert (answer.cpu, answer.ram_type, answer.ram_speed_mts, answer.screen_inches) == (
        "Apple M2", "LPDDR5", 6400, 13.6)
    assert answer.facts == {
        "battery": "52.6 Wh", "screen": "13.6-inch Liquid Retina, 2560 × 1664, 500 nits, 60 Hz",
        "build": "aluminium", "weight": "1.24 kg",
    }
    assert answer.ram_gb is None and answer.storage_gb is None and answer.dedicated is False


def test_only_what_all_the_models_left_share_is_given():
    answer, name = specs_for("Apple MacBook Air M2 8GB/256GB")
    assert name == "MacBook Air (13-inch, M2, 2022) or MacBook Air (15-inch, M2, 2023)"
    assert (answer.cpu, answer.ram_type, answer.screen_inches) == ("Apple M2", "LPDDR5", None)
    assert "battery" not in answer.facts and answer.facts["build"] == "aluminium"


def test_the_size_narrows_it_down():
    answer, name = specs_for('Apple MacBook Air 15" M2 8GB/256GB')
    assert name == "MacBook Air (15-inch, M2, 2023)" and answer.facts["battery"] == "66.5 Wh"


def test_a_year_no_model_has_is_left_out():
    _, name = specs_for("Apple MacBook Air M1 13 2022 8 GB RAM")  # the M1 Air is from 2020
    assert name == "MacBook Air (13-inch, M1, 2020)"


def test_the_neo_comes_with_8_gb():
    answer, name = specs_for("APPLE MacBook Neo 13\" Liquid Retina mhfa4mg/a")
    assert name == "MacBook Neo (13-inch, A18 Pro)"
    assert (answer.cpu, answer.ram_gb, answer.ram_type, answer.screen_inches) == ("Apple A18 Pro", 8, "LPDDR5X", 13.0)


def test_two_displays_of_one_size_leave_the_display_out():
    answer, _ = specs_for("Apple MacBook Pro 14 M5 Pro 24GB 1TB")
    assert answer.screen_inches == 14.2 and answer.ram_type == "LPDDR5X"
    assert "screen" not in answer.facts and "battery" not in answer.facts


@pytest.mark.parametrize("title", [
    "MacBook Pro 15\" 2016 i7 16GB RAM 256GB SSD Retina Touch",  # Intel
    "Macbook air 13.3\" 13\" 2019 Top stanje",  # Intel era, no chip
    "MacBook Air 13 2020 8GB",  # 2020: Intel or M1
    "Apple MacBook Air 8GB",  # no chip, no year
    "Lenovo ThinkPad T14 Gen 3",
])
def test_no_answer_when_the_ad_may_be_for_an_intel_macbook_or_none(title):
    assert specs_for(title) is None


class TestIntelMacBooks:
    """The CPU by size, year and tier, and by its clock when the ad gives it."""

    def named(self, title, text="", year=None):
        parsed = parse_specs(title, text, {})
        found = intel_macbook(title, parsed.cpu, parsed.screen_size_inches, text, year)
        return found and (found[0].cpu, found[1])

    @pytest.mark.parametrize(("title", "cpu", "name"), [
        ("MacBook Pro 15\" 2016 i7 16GB RAM 256GB", "Intel Core i7-6700HQ", "MacBook Pro (15-inch, 2016)"),
        ("Macbook Pro 2019, i7, 16\", 16/1tb", "Intel Core i7-9750H", "MacBook Pro (16-inch, 2019)"),
        ("Macbook air 13.3\" 13\" 2019 Top stanje", "Intel Core i5-8210Y", "MacBook Air (13-inch, 2019)"),
        ("MacBook Pro 13 2017 i5 8GB", "Intel Core i5-7360U", "MacBook Pro (13-inch, 2017)"),
        ("Apple MacBook Pro 13 2015 / i5 2,9 GHz", "Intel Core i5-5287U", "MacBook Pro (13-inch, 2015)"),
        ("Macbook Air i5 2016", "Intel Core i5-5250U", "MacBook Air (13-inch, 2015)"),  # no new Air in 2016
        ("MacBook Pro 13 2020 - i5 8GB", "Intel Core i5-8257U", "MacBook Pro (13-inch, 2020)"),
        ("Macbook pro i9 2018", "Intel Core i9-8950HK", "MacBook Pro (15-inch, 2018)"),
        ("Macbook pro 15\" i7 2017god.", "Intel Core i7-7700HQ", "MacBook Pro (15-inch, 2017)"),
    ])
    def test_from_the_title(self, title, cpu, name):
        assert self.named(title) == (cpu, name)

    def test_the_rest_of_the_ad_helps(self):
        assert self.named("Macbook Pro i7 15\"", "Mid 2015, 2,5 GHz") == (
            "Intel Core i7-4870HQ", "MacBook Pro (15-inch, 2015)")
        assert self.named("MacBook Pro 15 i7", year=2017)[0] == "Intel Core i7-7700HQ"

    @pytest.mark.parametrize("title", [
        "MacBook Air 13 2020 8GB",             # Intel or M1
        "Macbook pro i7 2019 god.",            # 13, 15 or 16 inches
        "MacBook Pro 15 i7 16GB",              # no year
        "MacBook Air M1 2020", "MacBook Pro 13 Core2Duo 2010", "Lenovo ThinkPad T14 i5 2020",
        "MacBook PRO Retina 2015 i5-5257U",    # named already
    ])
    def test_no_guess_when_the_ad_leaves_it_open(self, title):
        assert self.named(title) is None

    @pytest.mark.parametrize(("title", "card"), [
        ("MacBook Pro 15 2017 i7", "AMD Radeon Pro 555"), ("Macbook pro 16 2019 i9", "AMD Radeon Pro 5300M"),
        ("MacBook Pro 15 2015 i7", None),  # sold with and without one
        ("MacBook Pro 13 2017 i5", None), ("MacBook Air 2017 i5", None),
    ])
    def test_the_graphics_card_every_one_of_a_model_has(self, title, card):
        parsed = parse_specs(title, None, {"Vrsta grafičke": "Integrisana"})
        assert intel_macbook(title, parsed.cpu, parsed.screen_size_inches)[0].gpu == card

    def test_every_card_is_listed_and_its_model_too(self):
        for (inches, year), card in INTEL_CARDS.items():
            assert ("pro", inches, year, "i7") in INTEL_CPUS and benchmark_score("gpu", card) is not None

    def test_every_cpu_is_listed(self):
        for options in INTEL_CPUS.values():
            for _, chip in options:
                match = benchmark_score("cpu", f"Intel Core {chip}")
                assert match is not None and match.tier == "exact", chip


def test_every_chip_is_one_the_app_knows():
    unknown = {chip for m in MACBOOKS for chip in m.chips if not sn.normalize_cpu(f"Apple {chip}").model}
    assert unknown == set()


def test_the_m6_names_its_macbook_pro():
    answer, name = specs_for("Apple MacBook Pro 14 M6 12C-CPU 12C-GPU 16GB 1TB 96W,us")
    assert name == "MacBook Pro (14-inch, M6)"
    assert (answer.cpu, answer.screen_inches, answer.facts["weight"]) == ("Apple M6", 14.2, "1.55 kg")
