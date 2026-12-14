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
        ("DELL Pro 16 PC16255 8GB RAM", [("Dell Pro PC16255", False)]),
        ("Laptop DELL 15 DC15250 LDC15250-7292BLK", [("Dell DC15250", False)]),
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
    ],
)
def test_not_models(title):
    assert laptop_models(title) == []


def test_codes_come_from_the_description_too_but_lines_only_from_the_title():
    found = named("HP laptop 15.6\" i5", "Šifra: B9YX6ET. Nekad ProBook 450 G8.")
    assert found == [("HP B9YX6ET", True)]


def test_a_brand_must_be_named_in_the_title():
    assert laptop_models("Laptop 15.6\" i5", "HP B9YX6ET") == []
