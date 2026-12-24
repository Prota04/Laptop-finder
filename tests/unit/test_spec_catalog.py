"""The makers' catalogs (``src/sources/spec_catalog.py``): reading their
answers, offline, from trimmed real ones and a fake transport."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from src.sources import spec_catalog
from src.sources.spec_catalog import CatalogAnswer, catalog_for, hp_cpu, look_up, parse_icecat, parse_partsurfer

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "catalog"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_reads_icecat():
    answer = parse_icecat(fixture("icecat_lenovo_21UT000QSC.json"))
    assert answer == CatalogAnswer(
        "icecat", found=True, cpu="AMD Ryzen™ 7 250", gpu=None, dedicated=False,
        ram_gb=32, ram_type="DDR5", ram_speed_mts=5600, storage_gb=512, storage_type="SSD", screen_inches=16.0,
        facts={
            "battery": "48 Wh",
            "screen": '40.6 cm (16") 1920 x 1200 pixels IPS 400 cd/m² 45% 60 Hz',
            "build": "Acrylonitrile butadiene styrene (ABS), Polycarbonate (PC)",
            "weight": "1.7 kg",
        },
    )


def test_reads_partsurfer():
    answer = parse_partsurfer(fixture("partsurfer_hp_B9YX4ET.json"))
    assert answer == CatalogAnswer(
        "partsurfer", found=True, cpu="Intel Core Ultra 5 225U", dedicated=False,
        ram_gb=8, ram_type="DDR5", ram_speed_mts=5600, ram_channels=1, storage_gb=512, storage_type="SSD",
        screen_inches=16.0, facts={"battery": "56 Wh", "screen": "RAW PANEL 16 WUXGA AG 300 W/CBL", "build": "plastic"},
    )
    assert not parse_partsurfer({"Status": {}, "Body": {"ProductBOM": []}}).found


def test_icecat_tells_the_memory_channels():
    def channels(value: str) -> int | None:
        feature = {"Feature": {"Name": {"Value": "Memory channels"}}, "PresentationValue": value}
        return parse_icecat({"data": {"FeaturesGroups": [{"Features": [feature]}]}}).ram_channels

    assert (channels("Dual-channel"), channels("Single-channel"), channels("Quad-channel")) == (2, 1, None)


def test_hps_memory_part_tells_the_sticks():
    def channels(product: str, *parts: str) -> int | None:
        return parse_partsurfer({"Body": {"ProductBOM": [
            {"ProductName": product, "EnhancedDescription": d} for d in parts]}}).ram_channels

    assert channels("HP P4G1i16 U7 255U 16 16GB/512 PC", "SKO-SODIMM 16GB DDR5 5600 1.1v NECC") == 1
    assert channels("HP P4G1i16 U7 255U 16 16GB/512 PC", "SKO-SODIMM 8GB DDR5 5600 1.1v NECC") == 2
    assert channels("HP P4G1i16 U7 255U 16 16GB/512 PC", "SPS-SODIMM 8GB DDR5", "SPS-SODIMM 16GB DDR5") is None
    assert channels("HP 15.6 inch Laptop PC 15-fd0000", "SPS-SODIMM 8GB DDR5") is None


def test_reads_the_cpu_and_a_dedicated_gpu_from_hps_system_board():
    # "Victus Gaming Laptop 15-fb3004nm" names neither; "MB DSC RTX30506GBR77445HS" both.
    answer = parse_partsurfer(fixture("partsurfer_hp_C8TA3EA.json"))
    assert (answer.cpu, answer.gpu, answer.dedicated) == ("AMD Ryzen 7 7445HS", "NVIDIA GeForce RTX 3050", True)
    assert (answer.ram_gb, answer.storage_gb, answer.screen_inches) == (None, 512, 15.6)


def test_a_part_hp_offers_a_choice_of_is_not_read():
    # A platform's parts: DDR4 and DDR5 memory, two panels of one size.
    answer = parse_partsurfer(fixture("partsurfer_hp_B4HN8UA.json"))
    assert (answer.ram_type, answer.ram_speed_mts, answer.cpu, answer.dedicated) == (None, None, None, None)
    assert answer.screen_inches == 15.6 and "screen" not in answer.facts


@pytest.mark.parametrize(
    ("name", "cpu"),
    [
        ("HP P4G1i16 U5 225U 16 8GB/512 PC", "Intel Core Ultra 5 225U"),
        ("HP EB840G11 U7-155H 14 16GB/512 PC", "Intel Core Ultra 7 155H"),
        ("HP PB4G2i16AI U5 325 16 16GB/512 PC", "Intel Core Ultra 5 325"),
        ("HP 250G10 i5-1335U 15 8GB/512 PC", "Intel Core i5-1335U"),
        ("HP 255G10 R5 PRO 7535U 15 16GB/512 PC", "AMD Ryzen 5 7535U"),
        ("HP PB4G1a14AI R5-230 14 16GB/512 PC", "AMD Ryzen 5 230"),
        ("HP EB6G1a14AI RAI7350 14 16GB/512 PC", "AMD Ryzen AI 7 350"),
        ("HP 250G10 C5 120U 15 8GB/512 PC", "Intel Core 5 120U"),
        ("HP 250RG10 5-120U 15 16GB/512 PC", "Intel Core 5 120U"),
        ("SPS-MB UMA Core5120U WIN", "Intel Core 5 120U"),
        ("SPS-MB UMA R5230 WIN", "AMD Ryzen 5 230"),
        ("HP 250G10 15 8GB/512 PC", None),
        ("HP 15.6 inch Laptop PC 15-fd0000 (B1PW0AV)", None),
    ],
)
def test_reads_hps_short_cpu_names(name, cpu):
    assert hp_cpu(name) == cpu


def test_each_brand_has_its_catalog():
    assert catalog_for("hp b9yx4et", icecat=False) == "partsurfer"
    assert catalog_for("hp 15-fd0127dx", icecat=True) is None  # PartSurfer knows no model names
    assert catalog_for("lenovo 21ut000qsc", icecat=True) == "icecat"
    assert catalog_for("lenovo 21ut000qsc", icecat=False) is None  # no Icecat account
    assert catalog_for("dell pv15250", icecat=True) is None


def _client(answers: dict[str, tuple[int, dict]], asked: list[str]) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        key = request.url.params.get("ProductCode") or request.url.params.get("input")
        asked.append(key)
        status, body = answers.get(key, (404, {"Message": "not present"}))
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.asyncio
async def test_look_up_asks_the_right_catalog(monkeypatch):
    monkeypatch.setattr(spec_catalog, "DELAY_SECONDS", 0)
    asked: list[str] = []
    answers = {
        "21UT000QSC": (200, fixture("icecat_lenovo_21UT000QSC.json")),
        "M1502YA-BQ928W": (200, fixture("icecat_lenovo_21UT000QSC.json")),
        "/Search/GenericSearch/B9YX4ET/country/US/usertype/EXT": (200, fixture("partsurfer_hp_B9YX4ET.json")),
        "82XM01AFSC": (500, {}),
    }
    async with _client(answers, asked) as client:
        lenovo = await look_up(client, "lenovo 21ut000qsc", icecat_username="me")
        hp = await look_up(client, "hp b9yx4et", icecat_username=None)
        asus = await look_up(client, "asus m1502ya-bq928", icecat_username="me")  # found with the W
        down = await look_up(client, "lenovo 82xm01afsc", icecat_username="me")
        acer = await look_up(client, "acer nx.jl5ex.005", icecat_username="me")
        unknown = await look_up(client, "lenovo 83rr00gghv", icecat_username="me")
        no_account = await look_up(client, "lenovo 21ut000qsc", icecat_username=None)
    assert lenovo.cpu == "AMD Ryzen™ 7 250" and hp.cpu == "Intel Core Ultra 5 225U" and asus.found
    assert down is None  # could not be asked: tried again later
    assert acer is None  # Icecat knows next to no Acer codes
    assert unknown == CatalogAnswer("icecat", found=False)
    assert no_account is None
    assert asked == [
        "21UT000QSC", "/Search/GenericSearch/B9YX4ET/country/US/usertype/EXT",
        "M1502YA-BQ928", "M1502YA-BQ928W", "82XM01AFSC", "83RR00GGHV",
    ]
