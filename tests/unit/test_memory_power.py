"""What an ad says of its memory sticks and power limits, and how it moves the score."""

import pytest

from src.models.domain import CpuSpecs, GpuSpecs, ParsedSpecs
from src.services.memory_power import (
    card_watts,
    graphics_factor,
    likely_factors,
    memory_channels,
    settled_memory,
    unknown_build,
)
from tests.unit.test_scoring_engine import FakeProvider, make_listing, make_profile, score, with_specs


@pytest.mark.parametrize("text, channels", [
    ("16GB DDR5 (1x16GB), 512GB", 1), ("8 GB DDR5-5200 MT/s (1 x 8 GB)", 1), ("memorije (2x8 GB) te brzim", 2),
    ("Konfiguracija memorije 1 modul Takt memorije", 1), ("Konfiguracija memorije 2 modula", 2),
    ("16GB DDR4 Dual Channel", 2), ("DDR5-5600; dva SODIMM slota, dvokanalno, proširivo", 2),
    ("Intel Ultra 5 135H/16GB(1slot free) DDR5", 1), ("16GB DDR5 5600+ 1 free slot, 512GB PCIe", 1),
    ("16 GB DDR5 RAM memorije (5600+) i jedan slobodan slot", 1), ("Memorijski slotovi: 2 (jedan slobodan)", 1),
    ("Two DDR5 SODIMM slots, dual-channel capable", None), ("Podrška za dual-channel konfiguraciju", None),
    ("16 GB DDR5, 2x SO-DIMM slotovi", None), ("1TB M.2 NVMe SSD, drugi M.2 slot slobodan", None),
    ("2x512GB SSD", None), ("RTX 3050 1x 6GB", None), ("dual band wifi", None), ("16GB 512GB", None),
])
def test_memory_channels(text, channels):
    assert memory_channels(text, "DDR5") == channels


def test_soldered_memory_fills_both_channels():
    assert memory_channels("16GB LPDDR5X", "LPDDR5X") == 2


@pytest.mark.parametrize("text, watts", [
    ("Nvidia RTX 3050 4GB (95W) RAM 16 GB", 95), ("GeForce RTX 3050 (6 GB GDDR6, TGP 65W)", 65),
    ("NVIDIA® GeForce RTX™ 5060 8GB GDDR7 (Boost 2497 MHz, TGP 115W)", 115),
    ("RTX 4060 8GB, punjač 180W", None), ("RTX 4060, Intel Core i7 45W", None), ("65W USB-C", None),
])
def test_card_watts(text, watts):
    assert card_watts(text) == watts


def specs(cpu="Intel Core i5-10210U", gpu="Intel UHD Graphics 620", dedicated=False, **more) -> ParsedSpecs:
    return ParsedSpecs(cpu=CpuSpecs(normalized_name=cpu), gpu=GpuSpecs(normalized_name=gpu, is_dedicated=dedicated), **more)


class TestGraphicsFactor:
    @pytest.mark.parametrize("gpu, one, two", [
        ("Intel UHD Graphics 620", 0.75, 1.10), ("AMD Radeon 780M", 0.75, 1.10),
        # Intel gives these names only to laptops with two channels.
        ("Intel Iris Xe Graphics", 0.66, 1.0), ("Intel Arc 140T", 0.66, 1.0),
    ])
    def test_by_the_sticks(self, gpu, one, two):
        assert graphics_factor(specs(gpu=gpu)) == 1.0
        assert graphics_factor(specs(gpu=gpu, ram_channels=1)) == one
        assert graphics_factor(specs(gpu=gpu, ram_channels=2)) == two
        assert graphics_factor(specs(gpu=gpu, ram_type="LPDDR5X")) == two  # from the maker's specs

    @pytest.mark.parametrize("cpu, settled", [
        ("Apple M4", True), ("Qualcomm Snapdragon X Elite", True), ("Intel Core Ultra 7 258V", True),
        ("AMD Ryzen 5 7520U", True), ("AMD Ryzen 5 40", True), ("Intel N100", True), ("Intel Core 3 N355", True),
        ("AMD Ryzen 5 7530U", False), ("AMD Ryzen 7 250", False), ("Intel Core Ultra 5 225U", False),
        ("Intel Core i5-1235U", False), (None, False),
    ])
    def test_chips_with_one_kind_of_memory_are_left_alone(self, cpu, settled):
        assert settled_memory(cpu) is settled
        assert (graphics_factor(specs(cpu=cpu, ram_channels=1)) == 1.0) is settled
        assert unknown_build(specs(cpu=cpu)) is not settled

    def test_a_card_by_its_power(self):
        def factor(watts, name="NVIDIA GeForce RTX 4060 Laptop"):
            return graphics_factor(specs(gpu=name, dedicated=True, card_watts=watts))

        assert factor(None) == 1.0 and factor(115) == 1.0
        assert factor(140) / factor(105) == pytest.approx(1.10, abs=0.01)  # as measured
        assert factor(40) == 0.85 and factor(200) == 1.10
        assert factor(95, "NVIDIA GeForce MX450") == 1.0


class TestRange:
    PROVIDER = FakeProvider(cpus={"intel core i5-8250u": 50.0}, gpus={"intel uhd graphics 620": 20.0})
    PROFILE = make_profile(weights={"cpu_score": 50, "gpu_score": 50})

    def deal(self, **changes):
        listing = make_listing("R", gpu_name="Intel UHD Graphics 620")
        return score([with_specs(listing, **changes)], self.PROFILE, self.PROVIDER).scored_listings[0]

    def test_unknown_memory_costs_little_and_gives_a_wider_range(self):
        unknown, one, two = self.deal(), self.deal(ram_channels=1), self.deal(ram_channels=2)
        assert (one.component_scores["gpu_score"], two.component_scores["gpu_score"]) == (15.0, 22.0)
        assert one.final_score < unknown.final_score < two.final_score
        assert one.confidence == two.confidence == pytest.approx(unknown.confidence + 0.02)
        for deal in (unknown, one, two):
            assert deal.score_low < deal.final_score < deal.score_high
        assert unknown.score_high - unknown.score_low > two.score_high - two.score_low
        # CPU 42.5 to 55, graphics 15 to 22, half the weight each.
        assert unknown.score_low == pytest.approx(35 - (3.75 ** 2 + 2.5 ** 2) ** 0.5, abs=0.06)
        assert unknown.score_high == pytest.approx(35 + (2.5 ** 2 + 1.0 ** 2) ** 0.5, abs=0.06)

    def test_the_reasons_name_the_sticks(self):
        assert any(r.startswith("One memory stick:") for r in self.deal(ram_channels=1).reasons)
        assert any(r.startswith("Two memory channels:") for r in self.deal(ram_channels=2).reasons)
        assert not any("memory stick" in r or "memory channels" in r for r in self.deal().reasons)

    def test_a_part_the_ad_leaves_out_widens_it_most(self):
        named = self.deal(ram_channels=2)
        no_cpu = self.deal(ram_channels=2, cpu=CpuSpecs())
        assert no_cpu.score_high - no_cpu.score_low > 2 * (named.score_high - named.score_low)

    def test_apple_chips_are_what_they_are(self):
        assert likely_factors(specs("Apple M4", "Apple M4 GPU")) == {"cpu": (1.0, 1.0), "gpu": (1.0, 1.0)}
