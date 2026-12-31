"""The table of laptop CPUs and the graphics built into them."""

from __future__ import annotations

import re

import pytest

from src.services import hardware_benchmarks as hb
from src.services import integrated_graphics as ig
from src.services import spec_normalizer as sn

#: The laptop CPUs, by their names' endings, among the desktop ones of the benchmark list.
_LAPTOP_CPU_RE = re.compile(
    r"""
    Intel\ Core\ i[3579]-(?: \d{3,5}(?:U|UM|UE|M|LM|LE|QM|QE|XM|MQ|MX|HQ|EQ|H|HK|HF|HX|Y|N?G\d) | 1[2-9]\d\dP | N\d+ )
    | Intel\ Core\ m\d?-\w+
    | Intel\ Core\ Ultra\ X?[579]\ (?: [12]\d\d(?:U|H|HX|V) | [3-9]\d\d\w* )
    | Intel\ Core\ [3579]\ (?: N\d{3} | [12]\d\d(?:U|H|HX) )
    | Intel\ N\d+ | Intel\ (?:Celeron|Pentium|Pentium\ Silver)\ (?: N\d{4} | \d{4}[UY] )
    | AMD\ Ryzen\ [3579]\ (?: \d{4}(?:U|C|H|HS|HX) | \d{2,3} )
    | AMD\ Ryzen\ AI\ (?:Max|[579]|9\ HX)\ \d{3}
    | AMD\ Athlon\ (?:Silver|Gold)\ \d{4}[UCE] | AMD\ (?:A\d+|E\d)-\d{4}[MPU]
    | Qualcomm\ Snapdragon\ X.*
    """,
    re.VERBOSE,
)

#: On the benchmark list, but its graphics are not known: sample chips and
#: names never sold, and a Snapdragon whose name leaves two possibilities.
_UNKNOWN = {
    "AMD A10-4657M", "AMD Ryzen 3 3100U", "AMD Ryzen 3 3500U", "AMD Ryzen 5 215", "AMD Ryzen 5 3550U",
    "AMD Ryzen 5 7525U", "AMD Ryzen 7 255", "AMD Ryzen 7 4850U", "AMD Ryzen 9 3950H", "AMD Ryzen 9 4950U",
    "AMD Ryzen AI 7 449", "Intel Pentium 6505U",
    "Qualcomm Snapdragon X2 Elite",
}


def test_every_laptop_cpu_on_the_benchmark_list_is_in_the_table():
    """A CPU missing here is new: look up its graphics and add it to the table."""
    listed = {hb.benchmark_key("cpu", cpu) for cpu in ig.GRAPHICS_OF}
    named = {sn.normalize_cpu(name).canonical or "" for name in hb.dataset().cpus}
    laptop = {cpu for cpu in named if _LAPTOP_CPU_RE.fullmatch(cpu)}
    assert len(laptop) > 800
    assert {cpu for cpu in laptop if hb.benchmark_key("cpu", cpu) not in listed} == _UNKNOWN


def test_each_cpu_is_listed_once_as_the_spec_reader_names_it():
    listed = [start + model for cpus in ig._TABLE.values() for start, models in cpus.items() for model in models.split()]
    assert len(listed) == len(set(listed)) == len(ig._BY_KEY)
    assert [cpu for cpu in listed if sn.normalize_cpu(cpu).canonical != cpu] == []


def test_all_listed_graphics_have_a_benchmark():
    names = set(ig.GRAPHICS_OF.values()) - {ig.NO_GRAPHICS}
    assert [name for name in names if hb.benchmark_score("gpu", name) is None] == []


@pytest.mark.parametrize(
    ("cpu", "graphics"),
    [
        # The ending left out or wrong: the chip its CPU score comes from.
        ("Intel Core i5-6300", "Intel HD Graphics 520"),
        ("Intel Core 5 120", "Intel Iris Xe Graphics"),
        ("AMD Ryzen 5 5500", "AMD Radeon Vega 7 Graphics"),
        ("Intel Core i7-7700QH", "Intel HD Graphics 630"),
        ("Intel Core Ultra 7 355U", "Intel Graphics 4Xe3"),
        # The wrong tier: an i5-1335U, an i5-8265U, a Core Ultra 7 255H.
        ("Intel Core i7-1335U", "Intel Iris Xe Graphics"),
        ("Intel Core i7-8265", "Intel UHD Graphics 620"),
        ("Intel Core Ultra 5 255H", "Intel Arc 140T"),
        # A 155U or a 155H, whose graphics differ.
        ("Intel Core Ultra 7 155", None),
        # No graphics built in, though a chip of the same number has them.
        ("AMD Ryzen 5 5600X", None),
        ("Intel Core i5-9400F", None),
        ("Intel Core i7-9750HF", None),
        ("AMD Ryzen 7 7435HS", None),
        # No such chip.
        ("Intel Core i5-1031U", None),
        ("Intel Core i5", None),
        ("", None),
    ],
)
def test_names_an_ad_gets_wrong(cpu, graphics):
    assert ig.built_in_graphics(cpu) == graphics
