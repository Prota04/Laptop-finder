"""The built-in benchmark table: every CPU and GPU score comes from it."""

from __future__ import annotations

import pytest

from src.services.hardware_benchmarks import benchmark_score


class TestLookups:
    def test_a_listed_model(self):
        match = benchmark_score("cpu", "Intel Core i5-8250U")
        assert (match.score, match.matched_key, match.tier) == (34.0, "i5-8250u", "exact")

    def test_an_estimate_from_the_family(self):
        match = benchmark_score("cpu", "Intel Core i5-1334U")
        assert match.tier == "family" and 0 < match.score <= 100

    def test_a_listed_gpu(self):
        match = benchmark_score("gpu", "Intel Iris Xe Graphics")
        assert (match.score, match.tier) == (14.0, "exact")

    @pytest.mark.parametrize(("kind", "name"), [("cpu", ""), ("cpu", None), ("cpu", "   "),
                                                ("cpu", "Mystery Chip 9000"), ("gpu", "Some Graphics")])
    def test_unknown_names(self, kind, name):
        assert benchmark_score(kind, name) is None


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
            ("NVIDIA GeForce RTX 3050 Ti Laptop", "NVIDIA GeForce RTX 3050 Laptop"),
            ("NVIDIA GeForce GTX 1650 Laptop", "Intel Iris Xe Graphics"),
            ("NVIDIA GeForce RTX 5060 Laptop", "NVIDIA GeForce RTX 4050 Laptop"),
            ("Intel Iris Xe Graphics", "Intel HD Graphics 520"),
            ("NVIDIA RTX A3000", "Intel UHD Graphics 605"),
        ],
    )
    def test_gpu_order(self, better, worse):
        assert benchmark_score("gpu", better).score > benchmark_score("gpu", worse).score

    @pytest.mark.parametrize("name", ["Intel UHD Graphics 620", "Intel HD Graphics 520"])
    def test_basic_integrated_graphics_stay_low(self, name):
        assert benchmark_score("gpu", name).score < 10
