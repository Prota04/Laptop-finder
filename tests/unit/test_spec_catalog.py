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
        "icecat", found=True, cpu="AMD Ryzen™ 7 250", gpu=None,
        facts={"battery": "48 Wh", "screen": '40.6 cm (16") 1920 x 1200 pixels IPS 400 cd/m² 45%'},
    )


def test_reads_partsurfer():
    answer = parse_partsurfer(fixture("partsurfer_hp_B9YX4ET.json"))
    assert answer == CatalogAnswer(
        "partsurfer", found=True, cpu="Intel Core Ultra 5 225U",
        facts={"battery": "BATT 3C56Wh 4.84Ah RX03056XL-PL", "screen": "RAW PANEL 16 WUXGA AG 300 W/CBL"},
    )
    assert not parse_partsurfer({"Status": {}, "Body": {"ProductBOM": []}}).found


@pytest.mark.parametrize(
    ("name", "cpu"),
    [
        ("HP P4G1i16 U5 225U 16 8GB/512 PC", "Intel Core Ultra 5 225U"),
        ("HP EB840G11 U7-155H 14 16GB/512 PC", "Intel Core Ultra 7 155H"),
        ("HP 250G10 i5-1335U 15 8GB/512 PC", "Intel Core i5-1335U"),
        ("HP 255G10 R5 PRO 7535U 15 16GB/512 PC", "AMD Ryzen 5 7535U"),
        ("HP 250G10 C5 120U 15 8GB/512 PC", "Intel Core 5 120U"),
        ("HP 250G10 15 8GB/512 PC", None),
    ],
)
def test_reads_hps_short_cpu_names(name, cpu):
    assert hp_cpu(name) == cpu


def test_each_brand_has_its_catalog():
    assert catalog_for("hp b9yx4et", icecat=False) == "partsurfer"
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
        "NX.JL5EX.005": (500, {}),
    }
    async with _client(answers, asked) as client:
        lenovo = await look_up(client, "lenovo 21ut000qsc", icecat_username="me")
        hp = await look_up(client, "hp b9yx4et", icecat_username=None)
        asus = await look_up(client, "asus m1502ya-bq928", icecat_username="me")  # found with the W
        acer_down = await look_up(client, "acer nx.jl5ex.005", icecat_username="me")
        unknown = await look_up(client, "lenovo 83rr00gghv", icecat_username="me")
        no_account = await look_up(client, "lenovo 21ut000qsc", icecat_username=None)
    assert lenovo.cpu == "AMD Ryzen™ 7 250" and hp.cpu == "Intel Core Ultra 5 225U" and asus.found
    assert acer_down is None  # could not be asked: tried again later
    assert unknown == CatalogAnswer("icecat", found=False)
    assert no_account is None
    assert asked == [
        "21UT000QSC", "/Search/GenericSearch/B9YX4ET/country/US/usertype/EXT",
        "M1502YA-BQ928", "M1502YA-BQ928W", "NX.JL5EX.005", "83RR00GGHV",
    ]
