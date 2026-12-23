"""CPU and GPU scores: hand-set figures, then data/benchmarks.json, then estimates."""

from __future__ import annotations

import json
import logging

import pytest

from src.services import hardware_benchmarks as hb
from src.services.hardware_benchmarks import (
    BenchmarkDataset,
    benchmark_key,
    benchmark_score,
    dataset,
    laptop_cpu_ceilings,
    load_dataset,
    lookup_keys,
    use_dataset,
)
from src.services.scoring_engine import _estimate_penalty
from src.services.spec_normalizer import normalize_cpu


@pytest.fixture(autouse=True)
def default_dataset():
    yield
    use_dataset(None)  # back to data/benchmarks.json


def with_data(cpus=None, gpus=None) -> None:
    use_dataset(BenchmarkDataset(cpus or {}, gpus or {}))


class TestKeys:
    """PassMark's names and the app's own reduce to the same key."""

    @pytest.mark.parametrize(
        ("passmark", "app", "key"),
        [
            ("Intel Core i5-1235U @ 1.30GHz", "Intel Core i5-1235U", "intel core i5-1235u"),
            ("Intel(R) Core(TM) i7-8550U CPU @ 1.80GHz", "Intel Core i7-8550U", "intel core i7-8550u"),
            ("AMD Ryzen 5 PRO 5650U", "AMD Ryzen 5 5650U", "amd ryzen 5 5650u"),
            ("AMD Ryzen 7 8845HS w/ Radeon 780M Graphics", "AMD Ryzen 7 8845HS", "amd ryzen 7 8845hs"),
            ("AMD Ryzen AI Max+ 395", "AMD Ryzen AI Max 395", "amd ryzen ai max 395"),
            ("Apple M1 Pro 10 Core 3200 MHz", "Apple M1 Pro", "apple m1 pro"),
            ("Intel Pentium Silver N5030 @ 1.10GHz", "Intel Pentium N5030", "intel n5030"),
            ("Intel Celeron N4500 @ 1.10GHz", "Intel N4500", "intel n4500"),
            ("Intel Core i3-N305", "Intel N305", "intel n305"),
            ("Intel Xeon E3-1505M v5 @ 2.80GHz", "Intel Xeon E3-1505MV5", "intel xeon e3-1505mv5"),
            ("Qualcomm Snapdragon X Elite - X1E-78-100", "Qualcomm Snapdragon X Elite X1E-78-100",
             "qualcomm snapdragon x elite x1e78100"),
        ],
    )
    def test_cpu(self, passmark, app, key):
        assert benchmark_key("cpu", passmark) == benchmark_key("cpu", app) == key

    @pytest.mark.parametrize(
        ("passmark", "app", "key"),
        [
            ("GeForce RTX 4060 Laptop GPU", "NVIDIA GeForce RTX 4060 Laptop", "nvidia geforce rtx 4060 laptop gpu"),
            ("GeForce GTX 1650 (Mobile)", "NVIDIA GeForce GTX 1650 Laptop", "nvidia geforce gtx 1650 laptop gpu"),
            ("Intel Iris Xe", "Intel Iris Xe Graphics", "intel iris xe"),
            ("Intel HD 520", "Intel HD Graphics 520", "intel hd 520"),
            ("Intel UHD Graphics 620", "Intel UHD Graphics 620", "intel uhd 620"),
            ("Radeon 780M", "AMD Radeon 780M", "amd radeon 780m"),
            ("Radeon Vega 8", "AMD Radeon Vega 8 Graphics", "amd radeon vega 8"),
            ("Intel Arc 140V GPU", "Intel Arc 140V", "intel arc 140v"),
            ("Intel Graphics", "Intel Graphics", "intel graphics"),
        ],
    )
    def test_gpu(self, passmark, app, key):
        assert benchmark_key("gpu", passmark) == benchmark_key("gpu", app) == key

    @pytest.mark.parametrize(
        ("name", "key"),
        [
            ("GeForce RTX 4060", "nvidia geforce rtx 4060"),                    # the desktop card
            ("GeForce GTX 1650 with Max-Q Design", "nvidia geforce gtx 1650 max-q"),
            ("RTX 2000 Ada Generation Laptop GPU", "nvidia rtx 2000 ada laptop gpu"),
            ("GeForce RTX 3050 6GB Laptop GPU", "nvidia geforce rtx 3050 laptop gpu"),
        ],
    )
    def test_gpu_builds(self, name, key):
        assert benchmark_key("gpu", name) == key

    @pytest.mark.parametrize("name", ["", "   ", None])
    def test_empty(self, name):
        assert benchmark_key("cpu", name) is None


class TestCpusNamedWithoutTheirEnding:
    """ "Core 5 120" in a laptop ad is the 120U, not the desktop Core 5 120."""

    @pytest.mark.parametrize(
        ("name", "laptop_chip"),
        [
            ("Intel Core 5 120", "intel core 5 120u"),
            ("AMD Ryzen 5 5500", "amd ryzen 5 5500u"),
            ("Intel Core i5-1135", "intel core i5-1135g7"),
            ("Intel Core i7-12800", "intel core i7-12800h"),
            ("Intel Core i5-3320", "intel core i5-3320m"),
        ],
    )
    def test_is_the_laptop_chip(self, name, laptop_chip):
        match = benchmark_score("cpu", name)
        assert (match.matched_key, match.tier) == (laptop_chip, "exact")

    def test_the_desktop_chip_when_no_laptop_has_the_number(self):
        with_data(cpus={"intel core i5-7500": 22.5})
        assert benchmark_score("cpu", "Intel Core i5-7500").matched_key == "intel core i5-7500"

    def test_a_model_sold_without_an_ending_keeps_its_own_figure(self):
        with_data(cpus={"amd ryzen 7 250": 75.0, "intel core 5 320": 50.0})
        assert benchmark_score("cpu", "AMD Ryzen 7 250").score == 75.0
        assert benchmark_score("cpu", "Intel Core 5 320").score == 50.0

    def test_the_desktop_celeron_is_not_meant(self):
        with_data(cpus={"intel celeron 5205u": 6.6})
        assert benchmark_score("cpu", "Intel Celeron 5205").matched_key == "intel celeron 5205u"

    def test_a_snapdragon_code_with_another_last_digit(self):
        with_data(cpus={"qualcomm snapdragon x x126100": 52.0})
        assert benchmark_score("cpu", "Qualcomm Snapdragon X X1-26-101").score == 52.0

    def test_a_snapdragon_x_is_slower_than_a_plus(self):
        x, plus, elite = (benchmark_score("cpu", f"Qualcomm Snapdragon X{t}").score for t in ("", " Plus", " Elite"))
        assert x < plus < elite


class TestLaptopGpus:
    """A GPU in a laptop ad is the laptop part."""

    def test_order(self):
        assert lookup_keys("gpu", "nvidia geforce rtx 4060 laptop gpu") == (
            "nvidia geforce rtx 4060 laptop gpu", "nvidia geforce rtx 4060", "nvidia geforce rtx 4060 max-q")

    def test_the_laptop_entry_before_the_desktop_card(self):
        with_data(gpus={"nvidia geforce rtx 4060 laptop gpu": 68.5, "nvidia geforce rtx 4060": 75.0})
        match = benchmark_score("gpu", "NVIDIA GeForce RTX 4060 Laptop")
        assert (match.score, match.matched_key) == (68.5, "nvidia geforce rtx 4060 laptop gpu")

    def test_a_name_without_laptop_still_finds_the_laptop_entry(self):
        with_data(gpus={"nvidia rtx a2000 laptop gpu": 40.7, "nvidia rtx a2000": 51.0})
        assert benchmark_score("gpu", "NVIDIA RTX A2000").score == 40.7

    def test_the_plain_entry_before_max_q(self):
        with_data(gpus={"nvidia geforce gtx 1650 ti": 33.8, "nvidia geforce gtx 1650 ti max-q": 30.2})
        assert benchmark_score("gpu", "NVIDIA GeForce GTX 1650 Ti Laptop").score == 33.8

    def test_max_q_last(self):
        with_data(gpus={"nvidia geforce gtx 1080 max-q": 49.7})
        assert benchmark_score("gpu", "NVIDIA GeForce GTX 1080 Laptop").score == 49.7

    def test_quadro_t_is_the_nvidia_t(self):
        with_data(gpus={"nvidia t1200 laptop gpu": 34.9})
        assert benchmark_score("gpu", "NVIDIA Quadro T1200").score == 34.9

    def test_rx_540x_is_the_rx_540(self):
        with_data(gpus={"amd radeon rx 540": 11.6, "amd radeon 540x": 9.3})
        match = benchmark_score("gpu", "AMD Radeon RX 540X")
        assert (match.score, match.tier) == (11.6, "exact")

    def test_an_x_model_listed_on_its_own_keeps_its_figure(self):
        with_data(gpus={"amd radeon rx 560x": 18.2, "amd radeon rx 560": 18.4})
        assert benchmark_score("gpu", "AMD Radeon RX 560X").score == 18.2


class TestPrecedence:
    """Hand-set figure > data/benchmarks.json > estimate > unknown."""

    def test_a_hand_set_figure_wins(self, monkeypatch):
        monkeypatch.setitem(hb.CPU_EXACT_SCORES, "intel core i5-8250u", 99.0)
        with_data(cpus={"intel core i5-8250u": 21.7})
        match = benchmark_score("cpu", "Intel Core i5-8250U")
        assert (match.score, match.tier) == (99.0, "exact")

    def test_then_the_dataset(self):
        with_data(cpus={"intel core i5-1334u": 40.0})
        match = benchmark_score("cpu", "Intel Core i5-1334U")
        assert (match.score, match.matched_key, match.tier) == (40.0, "intel core i5-1334u", "exact")

    def test_then_an_estimate(self):
        with_data()
        match = benchmark_score("cpu", "Intel Core i5-1334U")
        assert match.tier == "family" and 0 < match.score <= 100

    @pytest.mark.parametrize(("kind", "name"), [("cpu", ""), ("cpu", None), ("cpu", "   "),
                                                ("cpu", "Mystery Chip 9000"), ("gpu", "Some Graphics")])
    def test_then_unknown(self, kind, name):
        assert benchmark_score(kind, name) is None

    def test_a_listed_model_costs_less_confidence_than_an_estimate(self):
        with_data(cpus={"intel core i5-8250u": 21.7})
        listed = benchmark_score("cpu", "Intel Core i5-8250U")
        estimated = benchmark_score("cpu", "Intel Core i5 8th Gen")
        assert (_estimate_penalty(listed), _estimate_penalty(estimated)) == (0.05, 0.10)

    def test_hand_set_gpus_fill_what_passmark_lacks(self):
        with_data()
        match = benchmark_score("gpu", "Apple M1 GPU")
        assert (match.matched_key, match.tier) == ("apple m1", "exact")


class TestGraphicsOrder:
    """Parts of one design score by their size, whatever PassMark's few results say."""

    @pytest.mark.parametrize(
        "names",
        [
            ("Intel UHD Graphics N-series", "Intel UHD Graphics 16EU", "Intel UHD Graphics 32EU",
             "Intel UHD Graphics 48EU", "Intel UHD Graphics 64EU", "Intel Iris Xe Graphics"),
            ("Intel Graphics 3Xe", "Intel Graphics 4Xe", "Intel Arc Graphics", "Intel Arc 130T", "Intel Arc 140T"),
            ("Intel Graphics 1Xe3", "Intel Graphics 2Xe3", "Intel Graphics 4Xe3", "Intel Arc B370", "Intel Arc B390"),
            ("AMD Radeon 610M", "AMD Radeon 660M", "AMD Radeon 680M", "AMD Radeon 780M", "AMD Radeon 890M"),
            ("NVIDIA GeForce GTX 1650 Laptop", "NVIDIA GeForce RTX 2050 Laptop", "NVIDIA GeForce RTX 3050 Laptop",
             "NVIDIA GeForce RTX 3050 Ti Laptop", "NVIDIA GeForce RTX 3060 Laptop"),
            ("Intel Iris Xe Graphics", "Apple A18 Pro GPU", "Apple M1 GPU", "Apple M2 GPU"),
        ],
    )
    def test_the_larger_part_scores_more(self, names):
        scores = [benchmark_score("gpu", name).score for name in names]
        assert scores == sorted(scores) and len(set(scores)) == len(scores), scores

    def test_a_workstation_card_named_without_ada(self):
        assert benchmark_score("gpu", "NVIDIA Quadro RTX 2000").matched_key == "nvidia rtx 2000 ada laptop gpu"


class TestNamesInNoList:
    """The figure of the closest listed laptop chip, as an estimate."""

    @pytest.mark.parametrize(
        ("name", "closest"),
        [
            ("Intel Core i7-7700QH", "intel core i7-7700hq"),    # the ending is wrong
            ("Intel Core Ultra 7 355U", "intel core ultra 7 355"),
            ("Intel Core i5-1235AU", "intel core i5-1235u"),
            ("Intel Core i7-7200U", "intel core i5-7200u"),      # the tier is wrong
            ("Intel Core i7-1335U", "intel core i5-1335u"),
            ("Intel Core i7-8265", "intel core i5-8265u"),
            ("Intel Core i5-8520U", "intel core i5-8365u"),      # the number is wrong
            ("Intel Core i7-8566", "intel core i7-8565u"),
            ("AMD Ryzen 3 7020U", "amd ryzen 3 7320u"),
        ],
    )
    def test_the_closest_one(self, name, closest):
        match = benchmark_score("cpu", name)
        assert (match.matched_key, match.tier) == (closest, "family")

    def test_a_power_class_is_kept(self):
        """A "250H" missing from the lists is not a slow 250U, and a missing
        5700U not the desktop 5700."""
        with_data(cpus={"intel core 7 250u": 47.0, "intel core 7 240h": 71.0})
        assert benchmark_score("cpu", "Intel Core 7 250H").matched_key == "intel core 7 240h"
        with_data(cpus={"amd ryzen 7 5700": 68.0, "amd ryzen 7 5825u": 51.0})
        assert benchmark_score("cpu", "AMD Ryzen 7 5700U").matched_key == "amd ryzen 7 5825u"

    def test_another_generation_is_not_close(self):
        with_data(cpus={"intel core i5-8250u": 21.7})
        assert benchmark_score("cpu", "Intel Core i5-1235U").matched_key == "core i5 gen 12"

    def test_the_formulas_stay_near_the_listed_chips(self):
        """Without any list, the figure from family, generation and power class."""
        listed = dataset().cpus
        with_data()
        for name in ("Intel Core Ultra 5 325", "Intel Core Ultra 7 355", "Intel Core Ultra 7 165U",
                     "AMD Ryzen 9 5900HX", "AMD Ryzen AI 9 HX 370", "AMD Ryzen AI Max 390"):
            assert benchmark_score("cpu", name).score == pytest.approx(listed[benchmark_key("cpu", name)], abs=8), name


class TestLoading:
    def test_read_once(self, tmp_path):
        path = tmp_path / "benchmarks.json"
        path.write_text(json.dumps({"meta": {}, "cpus": {"intel core i5-8250u": 21.7}, "gpus": {}}))
        use_dataset(path)
        first = dataset()
        path.write_text(json.dumps({"meta": {}, "cpus": {"intel core i5-8250u": 50.0}, "gpus": {}}))
        assert dataset() is first
        assert benchmark_score("cpu", "Intel Core i5-8250U").score == 21.7

    def test_a_missing_file(self, tmp_path, caplog):
        use_dataset(tmp_path / "nowhere.json")
        with caplog.at_level(logging.WARNING):
            match = benchmark_score("cpu", "Intel Core i5-8250U")
        assert match.tier == "family"                     # estimated instead
        assert benchmark_score("gpu", "Apple M1 GPU").tier == "exact"
        assert "not found" in caplog.text

    @pytest.mark.parametrize("content", ["{not json", "[]", '{"cpus": [], "gpus": {}}'])
    def test_a_malformed_file(self, tmp_path, caplog, content):
        path = tmp_path / "benchmarks.json"
        path.write_text(content)
        with caplog.at_level(logging.WARNING):
            data = load_dataset(path)
        assert (dict(data.cpus), dict(data.gpus)) == ({}, {})
        assert caplog.records

    def test_bad_entries_are_skipped(self, tmp_path, caplog):
        path = tmp_path / "benchmarks.json"
        path.write_text(json.dumps({"cpus": {"a": 21.7, "b": 150, "c": "fast", "d": True}, "gpus": {"e": 0}}))
        with caplog.at_level(logging.WARNING):
            data = load_dataset(path)
        assert (dict(data.cpus), dict(data.gpus)) == ({"a": 21.7}, {"e": 0.0})
        assert "skipped 3" in caplog.text


class TestCommittedDataset:
    """data/benchmarks.json as committed."""

    def test_size_and_range(self):
        data = load_dataset()
        assert len(data.cpus) > 1000 and len(data.gpus) > 500
        assert all(0.0 <= v <= 100.0 for table in (data.cpus, data.gpus) for v in table.values())

    @pytest.mark.parametrize("cpu", ["Intel Core i5-8350U", "Intel Core i5-1135G7", "Intel Core i5-1235U",
                                     "AMD Ryzen 5 5600H", "Apple M1"])
    def test_common_cpus_sit_mid_scale(self, cpu):
        match = benchmark_score("cpu", cpu)
        assert match.tier == "exact" and 20.0 <= match.score <= 65.0

    def test_common_cpus_are_spread_out(self):
        scores = [benchmark_score("cpu", c).score for c in
                  ("Intel Core i5-8350U", "Intel Core i5-1135G7", "Intel Core i5-1235U", "AMD Ryzen 5 5600H")]
        assert scores == sorted(scores) and scores[-1] - scores[0] > 20


class TestOrder:
    """PRD §3.2/§10: "i7" is not automatically better than "i5"."""

    @pytest.mark.parametrize(
        ("better", "worse"),
        [
            ("Intel Core i5-8250U", "Intel Core i7-4600U"),
            ("Intel Core i5-1240P", "Intel Core i7-1165G7"),
            ("Intel Core i5-10310U", "Intel Core i5-7200U"),
            ("Intel Core i7-12800H", "Intel Core i5-1145G7"),
            ("Intel Core i5 11th Gen", "Intel Core i5 8th Gen"),
            ("Apple M3", "Apple M1"),
            ("Apple M6", "Apple M5"),
            ("Intel Core i3-10110U", "Intel Celeron N4020"),
            ("Intel Core 7", "Intel Core 5"),  # no model number: estimated as the U part
            ("Intel Core 7 240H", "Intel Core 7"),
            ("Qualcomm Snapdragon X", "Qualcomm Snapdragon"),
        ],
    )
    def test_cpu_order(self, better, worse):
        assert benchmark_score("cpu", better).score > benchmark_score("cpu", worse).score

    @pytest.mark.parametrize(
        ("better", "worse"),
        [
            ("NVIDIA GeForce RTX 3060 Laptop", "NVIDIA GeForce RTX 3050 Ti Laptop"),
            ("NVIDIA GeForce GTX 1650 Laptop", "Intel Iris Xe Graphics"),
            ("NVIDIA GeForce RTX 5060 Laptop", "NVIDIA GeForce RTX 4050 Laptop"),
            ("Intel Iris Xe Graphics", "Intel HD Graphics 520"),
            ("NVIDIA RTX A3000", "Intel UHD Graphics 605"),
            ("Apple M6 GPU", "Apple M5 GPU"),
            ("Apple M4 Pro GPU", "Apple M6 GPU"),
        ],
    )
    def test_gpu_order(self, better, worse):
        assert benchmark_score("gpu", better).score > benchmark_score("gpu", worse).score

    @pytest.mark.parametrize("name", ["Intel UHD Graphics 620", "Intel HD Graphics 520"])
    def test_basic_integrated_graphics_stay_low(self, name):
        assert benchmark_score("gpu", name).score < 10


class TestLaptopCpuCeilings:
    def test_best_laptop_cpu_of_each_name(self):
        with_data(cpus={
            "intel core i5-1135g7": 32.0, "intel core i5-11400h": 49.0,
            "intel core i5-11600k": 61.0,  # a desktop part
            "intel core i5-560m": 8.0, "intel core i5-14500hx": 84.0,
            "intel core 5 210h": 57.0, "intel core 5 221e": 91.0,  # an embedded one
            "intel core 3 100u": 41.0, "intel core i3-1315u": 37.0,
            "intel core ultra 5 225h": 82.0, "intel core ultra 7 355": 63.0,
            "amd ryzen 5 7535hs": 56.0, "amd ryzen 5 9600": 86.0,  # a desktop part
            "amd ryzen 5 230": 64.0, "amd ryzen ai 5 340": 61.0, "amd ryzen ai 9 hx 370": 100.0,
        })
        assert laptop_cpu_ceilings() == {
            "intel core i5 11th gen": 49.0, "intel core i5 1st gen": 8.0, "intel core i5 14th gen": 84.0,
            "intel core i3 13th gen": 37.0,
            "intel core i5": 84.0, "intel core 5": 84.0,  # ads mix the two names up
            "intel core i3": 41.0, "intel core 3": 41.0,
            "intel core ultra 5": 82.0, "intel core ultra 7": 63.0,
            "amd ryzen 5": 64.0, "amd ryzen 9": 100.0,
            "amd ryzen ai 5": 61.0, "amd ryzen ai 9": 100.0,
        }

    @pytest.mark.parametrize("name", [
        "Intel Core i5", "Intel Core i7 11th Gen", "Intel Core i5 3rd Gen", "Intel Core i3 2nd Gen",
        "Intel Core i5 1st Gen", "Intel Core 7", "Intel Core Ultra 5", "AMD Ryzen 7",
    ])
    def test_names_as_the_spec_reader_writes_them(self, name):
        assert normalize_cpu(name).canonical == name
        assert laptop_cpu_ceilings()[name.lower()] >= benchmark_score("cpu", name).score
