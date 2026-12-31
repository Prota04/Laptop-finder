"""Laptop models named in ads: exact codes and model lines."""

from __future__ import annotations

import pytest

from src.services.laptop_models import laptop_models


def named(title: str, description: str = "") -> list[tuple[str, bool]]:
    return [(m.name, m.exact) for m in laptop_models(title, description)]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("HP ProBook 4 G1i 16 laptop C87N2ET 1TB", [("HP C87N2ET", True), ("HP ProBook 4 G1i", False)]),
        ("HP ProBook 4 G1iR 16 C38L2AT 16\" WUXGA", [("HP C38L2AT", True), ("HP ProBook 4 G1i", False)]),
        ("Laptop HP ProBook 460 G11 laptop C14P4ETW", [("HP C14P4ET", True), ("HP ProBook 460 G11", False)]),
        ("HP laptop 255R G10 15.6\" Ryzen 7", [("HP 255R G10", False)]),
        ("HP Victus 15-fa2082wm 15.6 i5", [("HP 15-fa2082wm", True), ("HP 15-fa2 series", False)]),
        ("LENOVO IdeaPad Slim 3 15IRH10 83K101N2HV", [
            ("Lenovo 83K101N2HV", True), ("Lenovo 83K1 series", False), ("Lenovo 15IRH10", False)]),
        ("Lenovo laptop V15 G4 AMN 15.6\"", [("Lenovo V15 G4 AMN", False)]),
        ("Lenovo ThinkPad T14 Gen 3 i5", [("Lenovo ThinkPad T14 Gen 3", False)]),
        ("ThinkPad T14s G4", [("Lenovo ThinkPad T14s Gen 4", False)]),
        ("Lenovo ThinkPad T480 i5", [("Lenovo ThinkPad T480", False)]),
        ("ThinkPad X1 Carbon Gen 9", [("Lenovo ThinkPad X1 Carbon Gen 9", False)]),
        ("ASUS laptop E1504FA-BQA2786 15.6\"", [("ASUS E1504FA-BQA2786", True), ("ASUS E1504FA", False)]),
        ("Acer Aspire Lite AL15-36P-30K6 15.6\"", [("Acer AL15-36P-30K6", True), ("Acer AL15-36P", False)]),
        ("ACER Nitro V ANV15-A31 NH.U3QEU.007 Black", [("Acer NH.U3QEU.007", True), ("Acer ANV15-A31", False)]),
        ("ACER Predator Helios Neo 16 PHN16-I31-58YV NH.U66EU.002 Black", [
            ("Acer NH.U66EU.002", True), ("Acer PHN16-I31-58YV", True), ("Acer PHN16-I31", False)]),
        ("DELL Pro 16 PC16255 8GB RAM", [("Dell Pro PC16255", False)]),
        ("Laptop DELL 15 DC15250 LDC15250-7292BLK", [("Dell DC15250-7292", True), ("Dell DC15250", False)]),
        ("Dell Pro 15 Essential PV15250_RPLU_001_P8L-56", [("Dell PV15250_RPLU_001", True), ("Dell Pro PV15250", False)]),
        ("DELL 16 DC16250_RPLU-R_012_UBU-56", [("Dell DC16250_RPLU-R_012", True), ("Dell DC16250", False)]),
        ("DELL Pro 15 PV15250 CQ39661 PV15250_RPLU_00", [("Dell Pro PV15250", False)]),  # cut short
        ("Dell Pro 16 PC16250-008 Core 5-120U", [("Dell PC16250-008", True), ("Dell Pro PC16250", False)]),
        ("Dell Pro 14 PC14250 BTO010 Core 5 120U", [("Dell PC14250 BTO010", True), ("Dell Pro PC14250", False)]),
        ("MSI Modern A15 AI F2HMG-033 9S7-15SK21-033", [
            ("MSI 9S7-15SK21-033", True), ("MSI F2HMG-033", True), ("MSI F2HMG", False)]),
        ("MSI Cyborg 15 Max C2WE-223XHU 9S7-15T111-2", [("MSI C2WE-223", True), ("MSI C2WE", False)]),
        ("GIGABYTE GAMING A16 3TH 3THK3HU894SD Black", [("Gigabyte 3THK3HU894SD", True)]),
        ("Gigabyte NB G5 MF5-H2EE354KD 15,6/FHD/144/i7-13620H", [("Gigabyte MF5-H2EE354KD", True)]),
        ("Dell Latitude 5520 i5", [("Dell Latitude 5520", False)]),
        ("APPLE MacBook Neo 13\" Liquid Retina", [("MacBook Neo", False)]),
        ("MacBook Air 13 2020", [("MacBook Air 13 2020", False)]),
    ],
)
def test_models(title, expected):
    assert named(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Lenovo ThinkPad T14 5. generacije",  # "5." could be the CPU's generation
        "MacBook Pro 16GB",                   # any year, any chip
        "ASUS RX7600S laptop",                # a GPU, not a model
        "HP 16GB2133 ram",
        "Laptop Geta S410 G3",                # no brand known here
        "MSI GF63 Thin 15.6 16GB 512GB i5",
        "Gigabyte Gaming A16 165Hz Ultra 9 185H 64GB RTX 5070 2TB",
    ],
)
def test_not_models(title):
    assert laptop_models(title) == []


def test_codes_come_from_the_description_too_but_lines_only_from_the_title():
    found = named("HP laptop 15.6\" i5", "Šifra: B9YX6ET. Nekad ProBook 450 G8.")
    assert found == [("HP B9YX6ET", True)]


def test_a_brand_must_be_named_in_the_title():
    assert laptop_models("Laptop 15.6\" i5", "HP B9YX6ET") == []
