"""Reading an ad's own page for the specs its search result lacks.

The page parts: decoding the ad payload, the adapter request, storing what a
page said, merging it into a listing, and the pipeline step that decides which
pages to read. All offline: pages are built here, HTTP goes to a MockTransport.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

from src.config import AppConfig, SourceConfig
from src.models.domain import AdDetails
from src.services.listing_parser import ListingParser, ad_page_attributes, parse_specs
from src.services.run_progress import RunProgress
from src.services.scheduler import PipelineScheduler, _process_lock
from src.models.domain import AD_CREATED_KEY
from src.sources.nuxt_payload import PayloadError, extract_ad_page
from src.sources.olx_adapter import OlxAdapter
from src.storage.database import Storage
from src.utils.rate_limit import BlockedError
from tests.fakes.scheduler_fakes import FakeAdapter, RecordingNotifier, make_raw_listing

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def nuxt_table(root: Any) -> str:
    """``root`` as a ``__NUXT_DATA__`` table: every value referred to by position."""
    table: list[Any] = []

    def add(value: Any) -> int:
        index = len(table)
        table.append(None)
        if isinstance(value, dict):
            table[index] = {k: add(v) for k, v in value.items()}
        elif isinstance(value, list):
            table[index] = [add(v) for v in value]
        else:
            table[index] = value
        return index

    add(root)
    return json.dumps(table, ensure_ascii=False)


def ad_page_html(attributes: dict[str, str], description: str = "", **more: Any) -> str:
    article = {
        "id": 81634756,
        "title": "HP laptop 250R G10",
        "description": description,
        "attributes": [{"id": i, "name": k, "value": v, "type": "string"} for i, (k, v) in enumerate(attributes.items())],
        **more,
    }
    root = {"data": {"article:hp-laptop-81634756:guest": {"article": article}}, "state": {}}
    return f'<html><script type="application/json" id="__NUXT_DATA__" data-ssr="true">{nuxt_table(root)}</script></html>'


PAGE_ATTRIBUTES = {
    "Display (incha)": "15.6",
    "Procesor": "Intel",
    "RAM": "16 GB",
    "Vrsta grafičke": "Zasebna",
    "Memorija grafičke": "6 GB",
    "Proizvođač graf. kartice": "NVIDIA",
    "SSD kapacitet (GB)": "512",
    "HDD - Hard disk (GB)": "0",
    "Grafička karta (model)": "NVIDIA GeForce RTX 4050",
    "Model procesora": "Intel Core 5-210H",
    "Boja": "Siva",
    "Bluetooth": "true",
}


# --------------------------------------------------------------------------- #
# Decoding the page
# --------------------------------------------------------------------------- #


class TestExtractAdPage:
    def test_reads_characteristics_and_description(self):
        page = extract_ad_page(ad_page_html(
            PAGE_ATTRIBUTES,
            "<p><strong>ASUS TUF</strong></p><p>Procesor: Intel&nbsp;Core 5 210H<br />RTX 4050</p>",
        ))
        assert page.attributes["Model procesora"] == "Intel Core 5-210H"
        assert page.attributes["Grafička karta (model)"] == "NVIDIA GeForce RTX 4050"
        assert page.description == "ASUS TUF\nProcesor: Intel Core 5 210H\nRTX 4050"

    def test_empty_values_are_left_out(self):
        page = extract_ad_page(ad_page_html({"Procesor": "Intel", "Model procesora": ""}))
        assert page.attributes == {"Procesor": "Intel"}
        assert page.description == ""

    def test_the_day_the_ad_was_first_posted(self):
        """A renewed ad has a newer date in the search results."""
        page = extract_ad_page(ad_page_html({"Procesor": "Intel"}, createdAt=1792059337, updatedAt=1798029167))
        assert page.attributes == {"Procesor": "Intel", AD_CREATED_KEY: "2026-10-15"}

    @pytest.mark.parametrize("more, for_sale", [
        ({}, True),
        # "available" is false on many ads that are for sale.
        ({"status": "active", "visible": True, "available": False}, True),
        ({"status": "finished", "visible": True}, False),
        ({"status": "active", "visible": False}, False),
    ])
    def test_tells_whether_the_ad_is_still_up(self, more, for_sale):
        assert extract_ad_page(ad_page_html({}, **more)).for_sale is for_sale

    @pytest.mark.parametrize("more, price", [
        ({}, None),
        ({"type": "single", "pricing": {"show": True, "agreement": False, "final": 1143.35}}, 1143.35),
        ({"type": "single", "pricing": {"show": True, "agreement": True, "final": 900}}, None),
        ({"type": "single", "pricing": {"show": False, "agreement": False, "final": 900}}, None),
        ({"type": "auction", "pricing": {"show": True, "agreement": False, "final": 1}}, None),
        ({"type": "single", "pricing": {"show": True, "final": 0}}, None),
    ])
    def test_reads_the_price_asked(self, more, price):
        assert extract_ad_page(ad_page_html({}, **more)).price == price

    @pytest.mark.parametrize("html", [None, "", "<html>Just a moment...</html>"])
    def test_no_payload_is_none(self, html):
        assert extract_ad_page(html) is None

    @pytest.mark.parametrize("table", ['[{"data":1},{}]', "{broken", '[{"data":9}]'])
    def test_payload_without_an_ad_is_an_error(self, table):
        with pytest.raises(PayloadError):
            extract_ad_page(f'<script id="__NUXT_DATA__">{table}</script>')


# --------------------------------------------------------------------------- #
# The adapter request
# --------------------------------------------------------------------------- #


def adapter_answering(handler) -> OlxAdapter:
    config = SourceConfig(name="olx_ba", delay_between_requests_seconds=0.0)
    adapter = OlxAdapter(config, sleeper=lambda s: None, backoff_delays=(0.0,))
    adapter.requests = []

    def answer(request: httpx.Request) -> httpx.Response:
        adapter.requests.append(str(request.url))
        return handler(request)

    adapter.async_client._transport = httpx.MockTransport(answer)
    adapter.async_client._mounts = {}
    return adapter


URL = "https://www.olx.ba/artikal/hp-laptop-81634756"


class TestFetchAdDetails:
    @pytest.mark.asyncio
    async def test_one_request_per_ad(self):
        adapter = adapter_answering(lambda r: httpx.Response(200, text=ad_page_html(PAGE_ATTRIBUTES, "<p>Hi</p>")))
        details = await adapter.fetch_ad_details("81634756", URL)
        assert adapter.requests == [URL]
        assert details.found and details.source == "olx_ba" and details.listing_id == "81634756"
        assert details.attributes["Model procesora"] == "Intel Core 5-210H"
        assert details.description == "Hi"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 410])
    async def test_removed_ad_is_not_found(self, status):
        adapter = adapter_answering(lambda r: httpx.Response(status, text="gone"))
        details = await adapter.fetch_ad_details("81634756", URL)
        assert details.found is False and details.attributes == {}

    @pytest.mark.asyncio
    async def test_price_and_an_ended_ad(self):
        pricing = {"show": True, "agreement": False, "final": 1200}
        adapter = adapter_answering(lambda r: httpx.Response(
            200, text=ad_page_html(PAGE_ATTRIBUTES, type="single", status="active", pricing=pricing)))
        details = await adapter.fetch_ad_details("81634756", URL)
        assert details.found and details.price == 1200
        adapter = adapter_answering(lambda r: httpx.Response(200, text=ad_page_html({}, status="sold")))
        assert not (await adapter.fetch_ad_details("81634756", URL)).found

    @pytest.mark.asyncio
    async def test_bot_check_page_blocks(self):
        adapter = adapter_answering(lambda r: httpx.Response(200, text="<title>Just a moment...</title>"))
        with pytest.raises(BlockedError):
            await adapter.fetch_ad_details("81634756", URL)
        assert adapter.block_detector.blocked

    @pytest.mark.asyncio
    async def test_page_without_data_is_an_error_not_a_removed_ad(self):
        adapter = adapter_answering(lambda r: httpx.Response(200, text="<html>new layout</html>"))
        with pytest.raises(PayloadError):
            await adapter.fetch_ad_details("81634756", URL)

    @pytest.mark.asyncio
    async def test_ad_pages_keep_their_own_delay(self):
        waits: list[float] = []

        async def sleeper(seconds: float) -> None:
            waits.append(seconds)

        config = SourceConfig(name="olx_ba", delay_between_requests_seconds=5.0, ad_page_delay_seconds=2.0)
        adapter = OlxAdapter(config, sleeper=sleeper, clock=lambda: 100.0, backoff_delays=(0.0,))
        adapter.async_client._transport = httpx.MockTransport(
            lambda r: httpx.Response(200, text=ad_page_html(PAGE_ATTRIBUTES))
        )
        adapter.async_client._mounts = {}
        await adapter.fetch_ad_details("81634756", URL)
        await adapter.fetch_ad_details("81634756", URL)
        await adapter.retry_get(URL)  # a search page
        assert waits == [2.0, 5.0]

    def test_ad_pages_are_3_seconds_apart_unless_told_otherwise(self):
        assert OlxAdapter(SourceConfig(name="olx_ba")).ad_page_interval == 3.0
        follow = SourceConfig(name="olx_ba", delay_between_requests_seconds=4.0, ad_page_delay_seconds=None)
        assert (OlxAdapter(follow).ad_page_interval, follow.ad_page_delay) == (None, 4.0)
        slow = SourceConfig(name="olx_ba", ad_page_delay_seconds=2.0, respect_rate_limits=False)
        assert OlxAdapter(slow).ad_page_interval is None

    def test_only_adapters_that_can_say_so_read_pages(self):
        assert OlxAdapter.reads_ad_pages is True
        assert FakeAdapter.reads_ad_pages is False


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


def details(listing_id: str = "A1", **kw) -> AdDetails:
    kw.setdefault("attributes", {"Model procesora": "Intel Core 5-210H"})
    kw.setdefault("description", "Opis")
    return AdDetails(source="olx_ba", listing_id=listing_id, fetched_at=NOW, **kw)


class TestStorage:
    def test_round_trip_and_replace(self, tmp_path):
        st = Storage(tmp_path / "t.db")
        try:
            st.save_ad_details(details())
            st.save_ad_details(details("A2", found=False, attributes={}, description=None))
            st.save_ad_details(details(description="Novi opis"))
            read = st.ad_details("olx_ba")
            assert set(read) == {"A1", "A2"}
            assert read["A1"].description == "Novi opis"
            assert read["A1"].attributes == {"Model procesora": "Intel Core 5-210H"}
            assert read["A1"].fetched_at == NOW
            assert read["A2"].found is False
            assert st.ad_details("other") == {}
        finally:
            st.close()

    def test_the_page_of_an_ad_that_ended_keeps_what_it_said(self, tmp_path):
        with Storage(tmp_path / "p.db") as st:
            st.save_ad_details(details(attributes={"RAM": "16 GB"}, description="Opis"))
            st.save_ad_details(details(found=False, attributes={}, description=None))
            kept = st.ad_details("olx_ba")["A1"]
        assert not kept.found and kept.attributes == {"RAM": "16 GB"} and kept.description == "Opis"

    def test_older_database_gets_the_table_without_a_new_version(self, tmp_path):
        import sqlite3

        from src.storage.database import SCHEMA_VERSION

        path = tmp_path / "old.db"
        Storage(path).close()
        with sqlite3.connect(path) as conn:
            conn.execute("DROP TABLE ad_details")
        st = Storage(path)
        try:
            st.save_ad_details(details())
            assert "A1" in st.ad_details("olx_ba")
            assert st._require_conn().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        finally:
            st.close()


# --------------------------------------------------------------------------- #
# Reading the specs
# --------------------------------------------------------------------------- #


class TestAdPageAttributes:
    def test_keeps_hardware_under_the_names_the_parser_reads(self):
        assert ad_page_attributes(PAGE_ATTRIBUTES) == {
            "Display": '15.6"',
            "Procesor": "Intel",
            "RAM": "16 GB",
            "Vrsta grafičke": "Zasebna",
            "Memorija grafičke": "6 GB",
            "Proizvođač grafičke": "NVIDIA",
            "SSD kapacitet": "512 gb",
            "Grafička karta": "NVIDIA GeForce RTX 4050",
            "Model procesora": "Intel Core 5-210H",
        }  # no colour, no ports, no "0 GB" hard disk

    def test_other_and_odd_values_say_nothing(self):
        assert ad_page_attributes(
            {"Proizvođač graf. kartice": "Ostalo", "SSD kapacitet (GB)": "puno", "Display (incha)": "više od 19"}
        ) == {}


class TestFacts:
    """Characteristics that stand on their own, not read as part of the text."""

    PAGE = {"Rezolucija": "1920 x 1080", "Godina proizvodnje": "2023", "Baterija (trajanje)": "do 2h 30min",
            "Garancija (mjeseci)": "24", "Masa (kg)": "1.59", "Brzina procesora (GHz)": "2.6"}

    def specs(self, page, title="Lenovo ThinkPad T14 i5-1235U 16GB 512GB", description=None):
        return parse_specs(title, description, ad_page_attributes(page))

    def test_are_kept_and_change_nothing_else(self):
        specs = self.specs(self.PAGE)
        assert (specs.year, specs.battery_hours, specs.warranty_months, specs.weight_kg) == (2023, 2.5, 24, 1.59)
        assert (specs.screen.width_px, specs.screen.height_px) == (1920, 1080)
        plain = self.specs({})
        assert (specs.cpu, specs.gpu, specs.ram_gb, specs.storage_gb) == (
            plain.cpu, plain.gpu, plain.ram_gb, plain.storage_gb)

    def test_the_text_counts_above_the_resolution_ticked(self):
        specs = self.specs(self.PAGE, description="Ekran 16\" 2560x1600 IPS")
        assert (specs.screen.width_px, specs.screen.panel) == (2560, "IPS")

    @pytest.mark.parametrize("page", [
        {"Rezolucija": "1024 x 768"}, {"Rezolucija": "2560 x 1440"},  # ticked whatever the screen
        {"Baterija (trajanje)": "0"}, {"Garancija (mjeseci)": "Nema"}, {"Masa (kg)": "0"},
        {"Godina proizvodnje": "2008", "Masa (kg)": "100", "Garancija (mjeseci)": "24"},  # one shop's template
    ])
    def test_placeholders_say_nothing(self, page):
        assert self.specs(page) == self.specs({})


class TestSpecPriority:
    def test_page_names_the_cpu_and_gpu_the_title_does_not(self):
        specs = parse_specs("ASUS TUF Gaming F16 FX607VU 16GB 512GB", None, ad_page_attributes(PAGE_ATTRIBUTES))
        assert specs.cpu.normalized_name == "Intel Core 5 210H"
        assert specs.gpu.normalized_name == "NVIDIA GeForce RTX 4050 Laptop"
        assert specs.gpu.is_dedicated is True and specs.gpu.vram_gb == 6
        assert specs.ram_gb == 16 and specs.storage_gb == 512 and specs.screen_size_inches == 15.6

    def test_a_model_number_in_the_title_beats_the_characteristic(self):
        specs = parse_specs("Dell Latitude i5-8350U 16GB", None, {"Model procesora": "Intel Core i7-1165G7"})
        assert specs.cpu.normalized_name == "Intel Core i5-8350U"

    def test_the_number_may_stand_apart_from_the_family(self):
        specs = parse_specs("Laptop ASUS TUF Ryzen 9 RTX 5060", "Procesor dodatno: 8940HX (do 5,3 GHz)", {})
        assert (specs.cpu.normalized_name, specs.cpu.model) == ("AMD Ryzen 9 8940HX", "8940HX")

    def test_the_generation_may_stand_only_in_the_description(self):
        specs = parse_specs("HP Victus 16 RTX 4050, 16GB, i5 KAO NOV", "HP Victus 16 i5 14th, RTX 4050, 16GB RAM", {})
        assert specs.cpu.normalized_name == "Intel Core i5 14th Gen"

    @pytest.mark.parametrize(
        ("title", "graphics", "dedicated"),
        [
            ("HP EliteBook 845 G8 Ryzen 7 Pro 5850U", "AMD Radeon Vega 8 Graphics", False),
            ("ASUS Vivobook Pro 14 Ryzen 5 5600H", None, True),  # sold with and without a card
            ("Lenovo LOQ 15ARP10E Ryzen 5 150", None, True),
            ("Lenovo Ryzen 5 5500U NVIDIA 2GB", None, True),
            ("Dell Latitude i5-8350U", None, True),
        ],
    )
    def test_a_card_only_ticked_beside_a_low_power_ryzen_is_its_own_radeon(self, title, graphics, dedicated):
        specs = parse_specs(title, None, {"Vrsta grafičke": "Integrisana + Zasebna"})
        assert (specs.gpu.normalized_name, specs.gpu.is_dedicated) == (graphics, dedicated)

    def test_the_characteristic_beats_a_family_in_the_title(self):
        specs = parse_specs("HP 250R G10 Core 7 16GB", None, {"Model procesora": "Core 7 150U", "Procesor": "Intel"})
        assert specs.cpu.normalized_name == "Intel Core 7 150U"

    def test_brand_is_added_to_a_bare_model(self):
        specs = parse_specs("HP 250R G10 16GB", None, {"Model procesora": "Core 7", "Procesor": "Intel"})
        assert specs.cpu.normalized_name == "Intel Core 7"

    def test_characteristic_beats_the_description(self):
        specs = parse_specs(
            "Lenovo Yoga 7 16GB", "Also sold with Intel Core Ultra 7 258V.",
            {"Model procesora": "Intel Core Ultra 5 226V"},
        )
        assert specs.cpu.normalized_name == "Intel Core Ultra 5 226V"

    def test_description_names_the_cpu_when_nothing_else_does(self):
        specs = parse_specs("Lenovo IdeaPad Slim 3 15ARP10 16GB", "Lenovo IdeaPad AMD Ryzen 7 7735HS/16GB/1TB", {})
        assert specs.cpu.normalized_name == "AMD Ryzen 7 7735HS"

    def test_a_dedicated_gpu_in_the_description_beats_an_integrated_characteristic(self):
        # HP Victus 15-fb2063dx, olx.ba ad 80608085: only "Integrisana" ticked.
        specs = parse_specs(
            "HP VICTUS 15FB2063DX 9Z7L4UA 512GB",
            "PROCESOR: AMD Ryzen 5 7535 HS RAM: 16GB DDR5 GRAFICKA KARTICA: AMD Radeon RX 6550M 4GB",
            {"Vrsta grafičke": "Integrisana"},
        )
        assert (specs.gpu.normalized_name, specs.gpu.gpu_type, specs.gpu.vram_gb) == (
            "AMD Radeon RX 6550M", "dedicated", 4,
        )


class TestPlaceholders:
    """Characteristics many shop ads carry whatever the laptop has."""

    def test_a_100_gb_ssd_says_nothing(self):
        specs = parse_specs(
            "HP Pavilion Gaming laptop i5 10300 GeForce GTX 1650ti", None, {"SSD kapacitet": "100 gb"}
        )
        assert specs.storage_gb is None
        assert specs.storage_type is None  # not "SSD": the placeholder claimed that too

    def test_the_title_gives_the_drive_instead(self):
        specs = parse_specs("Laptop HP 15 16GB 512GB SSD", None, {"SSD kapacitet": "100 gb"})
        assert (specs.storage_gb, specs.storage_type) == (512, "SSD")

    @pytest.mark.parametrize("hdd", ["100 gb", "8 gb", "16 gb", "512 gb", "477 gb"])
    def test_an_hdd_that_is_a_placeholder_or_the_ssd_again_is_no_second_drive(self, hdd):
        specs = parse_specs("ASUS E1504FA-BQ4442 15", None, {"SSD kapacitet": "512 gb", "HDD kapacitet": hdd})
        assert (specs.storage_gb, specs.storage_type) == (512, "SSD")

    def test_a_real_second_drive_stays(self):
        specs = parse_specs(
            "HP Omen 15 RTX 2060", None, {"SSD kapacitet": "256 gb", "HDD kapacitet": "1000 gb"}
        )
        assert specs.storage_type == "hybrid"

    def test_ram_typed_as_a_drive_says_nothing(self):
        specs = parse_specs("ASUS VivoBook 15 X1504MA 256GB", None, {"SSD kapacitet": "8 gb"})
        assert specs.storage_gb == 256

    @pytest.mark.parametrize("display", ["manje od 10.1", "više od 19", "Vise od 19"])
    def test_a_screen_size_range_says_nothing(self, display):
        assert parse_specs("Laptop HP 16GB", None, {"Display": display}).screen_size_inches is None
        specs = parse_specs("LENOVO ThinkPad E14 Gen 7 14 FHD IPS 16GB", None, {"Display": display})
        assert specs.screen_size_inches == 14.0

    def test_a_real_screen_size_stays(self):
        assert parse_specs("Laptop HP 16GB", None, {"Display": '15.6"'}).screen_size_inches == 15.6

    def test_an_ad_page_placeholder_says_nothing_either(self):
        attributes = ad_page_attributes({"SSD kapacitet (GB)": "100", "HDD - Hard disk (GB)": "16"})
        specs = parse_specs("Laptop HP ProBook 4 G1i 16GB", None, attributes)
        assert specs.storage_gb is None and specs.storage_type is None


class TestWithDetails:
    @pytest.fixture()
    def parser(self, base_config_dict):
        return ListingParser(AppConfig.model_validate(base_config_dict))

    def _listing(self, parser, title="HP laptop 250R G10 15.6 Core 7 16GB 512GB"):
        raw = make_raw_listing("A1", title, 1500, cpu=None, ram_gb=0, storage_gb=0)
        return parser.parse([raw], None).listings[0]

    def test_merges_the_page_and_reads_the_specs_again(self, parser):
        listing = self._listing(parser)
        assert listing.parsed_specs.cpu.model is None
        fresh = parser.with_details(listing, details(
            attributes={"Model procesora": "Intel Core 7 150U", "Boja": "Siva"}, description="NOVO, neotpakovano."
        ))
        assert fresh.parsed_specs.cpu.normalized_name == "Intel Core 7 150U"
        assert fresh.description == "NOVO, neotpakovano."
        assert fresh.raw_attributes["Model procesora"] == "Intel Core 7 150U"
        assert "Boja" not in fresh.raw_attributes
        assert parser.refresh_specs(fresh) is fresh  # a later re-read keeps it

    def test_a_stored_listing_loses_its_placeholders_when_read_again(self, parser):
        listing = self._listing(parser, title="Laptop HP OmniBook 3 16 512GB SSD 16GB")
        # As an earlier version of the parser saved it: the placeholder HDD
        # made it a two-drive laptop.
        stored = listing.model_copy(update={
            "raw_attributes": {"SSD kapacitet": "100 gb", "HDD kapacitet": "100 gb"},
            "parsed_specs": listing.parsed_specs.model_copy(update={"storage_type": "hybrid"}),
        })
        fresh = parser.refresh_specs(stored)
        assert (fresh.parsed_specs.storage_gb, fresh.parsed_specs.storage_type) == (512, "SSD")
        assert fresh.raw_attributes == stored.raw_attributes  # what the ad says is kept

    @pytest.mark.parametrize("d", [None, "removed"])
    def test_nothing_to_add(self, parser, d):
        listing = self._listing(parser)
        if d == "removed":
            d = details(found=False, attributes={}, description=None)
        assert parser.with_details(listing, d) is listing


# --------------------------------------------------------------------------- #
# The pipeline step
# --------------------------------------------------------------------------- #


class PageAdapter(FakeAdapter):
    """A fake source whose ad pages name the CPU."""

    reads_ad_pages = True

    def __init__(self, *args, pages: dict[str, dict[str, str]] | None = None, block_after: int | None = None, **kw):
        super().__init__(*args, **kw)
        self.pages = pages or {}
        self.block_after = block_after
        self.page_requests: list[str] = []

    async def fetch_ad_details(self, listing_id: str, url: str) -> AdDetails:
        if self.block_after is not None and len(self.page_requests) >= self.block_after:
            raise BlockedError("HTTP 403")
        self.page_requests.append(listing_id)
        if listing_id not in self.pages:
            raise httpx.ConnectError("boom")
        return AdDetails(source="olx_ba", listing_id=listing_id, attributes=self.pages[listing_id],
                         description="Opis oglasa.", fetched_at=NOW)


def pipeline(
    base_config_dict, storage, adapter, *, pages_per_run=30, price_max=2500, seconds_per_run=None,
    new_seconds_per_run=None, notifier=None,
):
    data = copy.deepcopy(base_config_dict)
    data["sources"][0]["ad_pages_per_run"] = pages_per_run
    if seconds_per_run is not None:
        data["sources"][0]["ad_page_seconds_per_run"] = seconds_per_run
    if new_seconds_per_run is not None:
        data["sources"][0]["new_ad_page_seconds_per_run"] = new_seconds_per_run
    data["profiles"] = [{
        "name": "Best Value Laptop", "active": True,
        "filters": {"price_min": 1000, "price_max": price_max},
        "weights": {"price_value": 50, "cpu_score": 50},
    }]
    cfg = AppConfig.model_validate(data)
    return PipelineScheduler(
        cfg, storage, adapter_factory=lambda sc: adapter, notifier=notifier, now_fn=lambda: NOW
    )


def raw(listing_id: str, title: str, price: float, hours_old: float = 1.0):
    r = make_raw_listing(listing_id, title, price, cpu=None)
    r.fields["posted_text"] = (NOW - timedelta(hours=hours_old)).isoformat()
    return r


class TestAdPagePhase:
    @pytest.mark.asyncio
    async def test_in_budget_ad_with_a_vague_cpu_gets_its_page_read_once(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        adapter = PageAdapter(
            listings=[raw("A1", "HP 250R G10 Core 7", 1500), raw("A2", "Dell i5-1235U", 1500),
                      raw("A3", "HP 250R G10 Core 7 jeftino", 600)],
            pages={"A1": {"Model procesora": "Intel Core 7 150U"}},
        )
        sched = pipeline(base_config_dict, st, adapter)
        try:
            first = await sched.run_once()
            assert adapter.page_requests == ["A1"]  # A2 is known, A3 is out of budget
            assert first.ad_pages_read == 1
            stored = st.get_listing("A1", source="olx_ba")
            assert json.loads(stored["parsed_specs_json"])["cpu"]["normalized_name"] == "Intel Core 7 150U"
            assert stored["description"] == "Opis oglasa."

            second = await sched.run_once()  # the ad comes back in the search results
            assert adapter.page_requests == ["A1"] and second.ad_pages_read == 0
            stored = st.get_listing("A1", source="olx_ba")
            assert json.loads(stored["parsed_specs_json"])["cpu"]["normalized_name"] == "Intel Core 7 150U"
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_newest_first_and_capped(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        listings = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in range(1, 6)]
        adapter = PageAdapter(listings=listings, pages={f"A{i}": {} for i in range(1, 6)})
        try:
            await pipeline(base_config_dict, st, adapter, pages_per_run=2).run_once()
            assert adapter.page_requests == ["A1", "A2"]
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_failures_are_retried_next_run_and_three_in_a_row_stop(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        listings = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in range(1, 6)]
        adapter = PageAdapter(listings=listings, pages={})
        try:
            result = await pipeline(base_config_dict, st, adapter).run_once()
            assert adapter.page_requests == ["A1", "A2", "A3"]
            assert any("3 ad page(s) could not be read" in w for w in result.warnings)
            assert st.ad_details("olx_ba") == {}
            # A failed page is asked again among older ads'; one never asked stays new.
            assert st.unalerted_listings() == {("olx_ba", "A4"), ("olx_ba", "A5")}
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_a_block_stops_reading_and_pauses_the_source(self, base_config_dict, tmp_path):
        base_config_dict["sources"][0]["ad_page_delay_seconds"] = None  # as far apart as search pages
        st = Storage(tmp_path / "p.db")
        listings = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in range(1, 4)]
        adapter = PageAdapter(listings=listings, pages={f"A{i}": {} for i in range(1, 4)}, block_after=1)
        sched = pipeline(base_config_dict, st, adapter)
        try:
            result = await sched.run_once()
            assert adapter.page_requests == ["A1"]
            assert any("blocked while reading ad pages" in w for w in result.warnings)
            assert not any("until the app restarts" in w for w in result.warnings)
            assert sched._paused_until["olx_ba"] > NOW
            assert st.unalerted_listings() == {("olx_ba", "A2"), ("olx_ba", "A3")}

            # While the source is paused, its new ads keep waiting for their pages.
            await sched.run_once()
            assert adapter.page_requests == ["A1"]
            assert st.unalerted_listings() == {("olx_ba", "A2"), ("olx_ba", "A3")}
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_a_block_at_a_shorter_delay_brings_back_the_search_delay(self, base_config_dict, tmp_path):
        base_config_dict["sources"][0]["ad_page_delay_seconds"] = 2.0
        st = Storage(tmp_path / "p.db")
        listings = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in range(1, 4)]
        adapter = PageAdapter(listings=listings, pages={f"A{i}": {} for i in range(1, 4)}, block_after=1)
        made: list[SourceConfig] = []
        sched = pipeline(base_config_dict, st, adapter)
        sched.adapter_factory = lambda sc: made.append(sc) or adapter
        try:
            result = await sched.run_once()
            assert made[0].ad_page_delay == 2.0
            assert any(
                "blocked with ad pages 2 s apart; they are 5 s apart, as search pages are, "
                "until the app restarts" in w for w in result.warnings
            )
            sched._paused_until.clear()  # the pause is over
            adapter.block_after = None
            await sched.run_once()
            assert made[-1].ad_page_delay == 5.0
            assert adapter.page_requests == ["A1", "A2", "A3"]
        finally:
            st.close()

    def test_the_budget_counts_ad_pages_at_their_own_delay(self):
        from src.services.scheduler import _PageBudget

        sc = SourceConfig(name="olx_ba", delay_between_requests_seconds=5.0, ad_page_delay_seconds=3.0)
        assert _PageBudget().pages_left(sc, new_ads=False) == 20  # 60 s, 3 s apart
        assert _PageBudget().pages_left(sc, new_ads=True) == 30  # ad_pages_per_run

    @pytest.mark.asyncio
    async def test_search_and_ad_pages_share_one_adapter(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        made, closed = [], []

        class Closing(PageAdapter):
            async def aclose(self):
                closed.append(True)

        adapter = Closing(listings=[raw("A1", "HP 250R G10 Core 7", 1500)], pages={"A1": {}})
        sched = pipeline(base_config_dict, st, adapter)
        sched.adapter_factory = lambda sc: made.append(sc.name) or adapter
        try:
            await sched.run_once()
        finally:
            st.close()
        assert adapter.page_requests == ["A1"]
        assert made == ["olx_ba"] and closed == [True]  # one connection, closed after the check

    @staticmethod
    async def _store_old_ad(base_config_dict, st):
        """An ad stored by an earlier check that read no ad pages."""
        await pipeline(
            base_config_dict, st, PageAdapter(listings=[raw("OLD", "HP 250R G10 Core 7", 1500, hours_old=5)]),
            pages_per_run=0,
        ).run_once()

    @pytest.mark.asyncio
    async def test_new_ads_pages_come_before_alerts_and_older_ones_after(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        await self._store_old_ad(base_config_dict, st)
        seen: list[tuple[str, str]] = []

        class Recording(PageAdapter):
            async def fetch_ad_details(self, listing_id, url):
                seen.append((listing_id, sched.progress_snapshot()["step"]))
                return await super().fetch_ad_details(listing_id, url)

        adapter = Recording(
            listings=[raw("OLD", "HP 250R G10 Core 7", 1500, hours_old=5), raw("NEW", "Dell Core 5", 1500)],
            pages={"OLD": {"Model procesora": "Intel Core 7 150U"}, "NEW": {"Model procesora": "Intel Core 5 120U"}},
        )
        sched = pipeline(base_config_dict, st, adapter)
        try:
            result = await sched.run_once()
            # The old ad's page is read after the alerts: this check scored it
            # as it was; its specs are saved for the next one.
            scored = {sl.listing.listing_id: sl.listing for sl in result.profile_results[0].scored}
            stored = json.loads(st.get_listing("OLD", source="olx_ba")["parsed_specs_json"])
        finally:
            st.close()
        assert seen == [("NEW", "ad_pages"), ("OLD", "older_ad_pages")]
        assert scored["NEW"].parsed_specs.cpu.normalized_name == "Intel Core 5 120U"
        assert scored["OLD"].parsed_specs.cpu.normalized_name == "Intel Core 7"
        assert stored["cpu"]["normalized_name"] == "Intel Core 7 150U"

    @pytest.mark.asyncio
    async def test_older_ads_get_what_new_ones_leave_of_the_budget(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        await self._store_old_ad(base_config_dict, st)
        adapter = PageAdapter(
            listings=[raw("OLD", "HP 250R G10 Core 7", 1500, hours_old=5), raw("NEW", "Dell Core 5", 1500)],
            pages={"OLD": {}, "NEW": {}},
        )
        try:
            await pipeline(base_config_dict, st, adapter, pages_per_run=1).run_once()
        finally:
            st.close()
        assert adapter.page_requests == ["NEW"]

    @staticmethod
    def _slow(clock: list[datetime]) -> type[PageAdapter]:
        class Slow(PageAdapter):
            async def fetch_ad_details(self, listing_id, url):
                clock[0] += timedelta(seconds=20)  # retries and backoff can make a page slow
                return await super().fetch_ad_details(listing_id, url)

        return Slow

    @pytest.mark.asyncio
    async def test_new_ads_pages_stop_when_their_time_is_up(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        clock = [NOW]
        listings = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in range(1, 6)]
        adapter = self._slow(clock)(listings=listings, pages={f"A{i}": {} for i in range(1, 6)})
        sched = pipeline(base_config_dict, st, adapter, seconds_per_run=30, new_seconds_per_run=50)
        sched._now_fn = lambda: clock[0]
        try:
            result = await sched.run_once()
            assert adapter.page_requests == ["A1", "A2", "A3"]  # 60 s spent by then
            assert result.ad_pages_read == 3
            assert st.unalerted_listings() == {("olx_ba", "A4"), ("olx_ba", "A5")}
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_new_ads_pages_may_take_longer_than_older_ones(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        await self._store_old_ad(base_config_dict, st)
        clock = [NOW]
        listings = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in range(1, 6)]
        old = raw("OLD", "HP 250R G10 Core 7", 1500, hours_old=9)
        adapter = self._slow(clock)(listings=[*listings, old], pages={l.listing_id: {} for l in [*listings, old]})
        sched = pipeline(base_config_dict, st, adapter, seconds_per_run=50, new_seconds_per_run=100)
        sched._now_fn = lambda: clock[0]
        try:
            await sched.run_once()
        finally:
            st.close()
        # 100 s: past the 50 s older ads' pages get, within what new ads' may take.
        assert adapter.page_requests == ["A1", "A2", "A3", "A4", "A5"]

    @pytest.mark.asyncio
    async def test_a_new_ad_left_without_its_page_is_alerted_once_it_is_read(self, base_config_dict, tmp_path):
        # Without its page such an ad scores about 66, under the alert score of
        # 80; the page's CPU takes it to about 92.
        base_config_dict["notification"]["minimum_score"] = 80
        fast = {"Model procesora": "Intel Core Ultra 9 285H"}
        st = Storage(tmp_path / "p.db")
        notifier = RecordingNotifier()
        a1 = raw("A1", "Laptop Core 5 model 1", 1200, hours_old=1)
        a2 = raw("A2", "Laptop Core 5 model 2", 1200, hours_old=2)
        first = PageAdapter(listings=[a1, a2], pages={"A1": fast, "A2": fast})
        try:
            await pipeline(base_config_dict, st, first, pages_per_run=1, notifier=notifier).run_once()
            assert first.page_requests == ["A1"]
            assert [c.listing.listing_id for c in notifier.sent] == ["A1"]
            assert st.unalerted_listings() == {("olx_ba", "A2")}

            # A newer ad's page comes before that of A2, which stays new meanwhile.
            a3 = raw("A3", "Laptop Core 5 model 3", 1200, hours_old=0.5)
            later = PageAdapter(listings=[a3, a1, a2], pages={"A2": fast, "A3": fast})
            for turn in ("A3", "A2"):
                await pipeline(base_config_dict, st, later, pages_per_run=1, notifier=notifier).run_once()
                assert later.page_requests[-1] == turn
                alert = notifier.sent[-1]
                assert alert.listing.listing_id == turn and alert.event_type == "new_deal"
                assert "new listing above score threshold" in alert.reason_summary
            assert st.unalerted_listings() == set()
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_zero_turns_it_off(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        adapter = PageAdapter(listings=[raw("A1", "HP 250R G10 Core 7", 1500)], pages={"A1": {}})
        try:
            await pipeline(base_config_dict, st, adapter, pages_per_run=0).run_once()
            assert adapter.page_requests == []
            assert st.unalerted_listings() == set()  # no page to wait for
        finally:
            st.close()


class SomePages(PageAdapter):
    """Sees only the ads in ``listings`` in the search; ``states`` says what
    other ads' own pages answer: a price, or None for one no longer there."""

    def __init__(self, *args, states: dict[str, float | None], **kw):
        super().__init__(*args, **kw)
        self.states = states

    async def fetch_raw_listings(self, **kw):
        fetched = await super().fetch_raw_listings(**kw)
        fetched.exhausted = False
        return fetched

    async def fetch_ad_details(self, listing_id: str, url: str) -> AdDetails:
        self.page_requests.append(listing_id)
        price = self.states[listing_id]
        return AdDetails(source="olx_ba", listing_id=listing_id, fetched_at=self.now,
                         found=price is not None, price=price)


class TestStillForSale:
    """Ads the search no longer shows: their own page says whether they are gone."""

    @pytest_asyncio.fixture()
    async def checks(self, base_config_dict, tmp_path):
        """(check, storage): three ads are stored, then ``check(days, …)`` runs one
        that many days later, whose search shows only an unrelated ad."""
        base_config_dict["notification"]["minimum_score"] = 60
        st = Storage(tmp_path / "p.db")
        ads = [raw(f"A{i}", f"HP ZBook G10 i7-13700H 32GB 1TB SSD {i}", 1500, hours_old=i) for i in (1, 2, 3)]
        seen = raw("S", "Dell Latitude 5440 i5-1345U 16GB 512GB SSD", 1600)
        notifier = RecordingNotifier()

        async def check(days, states, *, listings=(seen,), **kw):
            now = NOW + timedelta(days=days)
            listings = [dataclasses.replace(l, fetched_at=now) for l in listings]
            adapter = SomePages(listings=listings, states=states)
            adapter.now = now
            sched = pipeline(base_config_dict, st, adapter, notifier=notifier, **kw)
            sched._now_fn = lambda: now
            sched.adapter, sched.notifier_calls = adapter, notifier.sent
            return sched, await sched.run_once()

        await check(0, {}, listings=[*ads, seen], pages_per_run=0)
        yield check, st
        st.close()

    @staticmethod
    def active(st) -> set[str]:
        return {l.listing_id for l in st.active_listings()}

    @pytest.mark.asyncio
    async def test_only_its_page_marks_an_unseen_ad_gone(self, checks):
        check, st = checks
        sched, _ = await check(2, {})
        assert not {"A1", "A2", "A3"} & set(sched.adapter.page_requests)  # seen lately enough

        # A month later, as after a long time off: none is given up unasked.
        sched, result = await check(30, {"A1": 1500, "A2": None, "A3": 1500, "S": 1600})
        assert set(sched.adapter.page_requests) == {"A1", "A2", "A3"}
        assert self.active(st) == {"A1", "A3", "S"}
        assert result.inactive_marked == 1 and result.gone == {("olx_ba", "A2")}

        sched, _ = await check(31, {})  # A1 and A3 were seen a day ago
        assert sched.adapter.page_requests == []

    @pytest.mark.asyncio
    async def test_a_new_price_on_the_page_counts_and_is_alerted(self, checks):
        check, st = checks
        await check(5, {"A1": 1100, "A2": 1500, "A3": 1650})
        assert st.get_listing("A1", source="olx_ba")["price_bam"] == 1100
        assert {p.price_bam for p in st.get_price_history("A1", source="olx_ba")} == {1500, 1100}
        assert st.get_listing("A3", source="olx_ba")["price_bam"] == 1650
        listing = next(l for l in st.active_listings() if l.listing_id == "A1")
        assert listing.price == 1100
        assert listing.effective_price_eur == pytest.approx(1100 * 0.51129, abs=0.01)

        sched, result = await check(5.1, {})
        assert result.price_drops == 1
        drops = [c for c in sched.notifier_calls if c.event_type == "price_drop"]
        assert [c.listing.listing_id for c in drops] == ["A1"]
        assert drops[0].previous_price_eur == pytest.approx(1500 * 0.51129, abs=0.01)
        _, result = await check(5.2, {})  # announced once
        assert result.price_drops == 0

    @pytest.mark.asyncio
    async def test_unreadable_pages_do_not_hold_up_the_others(self, checks):
        check, st = checks
        sched, _ = await check(5, {"A2": 1500})  # A1 and A3 cannot be read
        assert self.active(st) == {"A1", "A2", "A3", "S"}
        sched.adapter.page_requests.clear()
        sched.adapter.states = {"A1": 1500, "A3": 1500, "S": 1600}
        sched._now_fn = lambda: NOW + timedelta(days=9)
        await sched.run_once()
        assert [i for i in sched.adapter.page_requests if i != "S"][0] == "A2"

    @pytest.mark.asyncio
    async def test_ads_given_up_by_earlier_versions_come_back_once(self, checks):
        check, st = checks
        st._conn.execute("DELETE FROM meta WHERE key LIKE 'gone_ads_restored%'")
        st.mark_gone("olx_ba", "A1")
        st.mark_gone("olx_ba", "A2")
        st.save_ad_details(details("A2", found=False))  # its own page said so
        await check(1, {})
        assert self.active(st) == {"A1", "A3", "S"}
        st.mark_gone("olx_ba", "A1")
        await check(1.1, {})
        assert self.active(st) == {"A3", "S"}


class Loop:
    """Stands in for the APScheduler: the next check is due in ``minutes``."""

    def __init__(self, minutes: float):
        self.minutes = minutes

    def get_job(self, job_id):
        return SimpleNamespace(next_run_time=NOW + timedelta(minutes=self.minutes))


class TestPagesBetweenChecks:
    """While checks run on their own, older ads' pages are read between them."""

    @pytest_asyncio.fixture()
    async def waiting(self, base_config_dict, tmp_path):
        """(scheduler, adapter, storage) after a check that left six older ads' pages."""
        st = Storage(tmp_path / "p.db")
        listings = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in range(1, 7)]
        await pipeline(base_config_dict, st, PageAdapter(listings=listings), pages_per_run=0).run_once()
        adapter = PageAdapter(
            listings=listings, pages={f"A{i}": {"Model procesora": "Intel Core 5 120U"} for i in range(1, 7)}
        )
        sched = pipeline(base_config_dict, st, adapter)
        sched.loop = Loop(minutes=3.5)
        await sched.run_once()
        yield sched, adapter, st
        st.close()

    @pytest.mark.asyncio
    async def test_a_few_at_a_time_until_the_next_check(self, waiting):
        sched, adapter, st = waiting
        assert adapter.page_requests == []  # the check itself read none
        assert await sched.read_waiting_pages() == 2  # six in three whole minutes
        assert adapter.page_requests == ["A1", "A2"]
        cpu = json.loads(st.get_listing("A1", source="olx_ba")["parsed_specs_json"])["cpu"]
        assert cpu["normalized_name"] == "Intel Core 5 120U"

        sched.loop.minutes = 1.2
        assert await sched.read_waiting_pages() == 4
        assert await sched.read_waiting_pages() == 0
        assert adapter.page_requests == [f"A{i}" for i in range(1, 7)]

        result = await sched.run_once()  # which scores what the pages said
        assert {
            sl.listing.parsed_specs.cpu.normalized_name for sl in result.profile_results[0].scored
        } == {"Intel Core 5 120U"}
        assert await sched.read_waiting_pages() == 0

    @pytest.mark.asyncio
    async def test_a_check_waits_for_the_page_being_read_only(self, waiting):
        sched, adapter, _ = waiting
        order = []
        fetch_page, search = adapter.fetch_ad_details, adapter.fetch_raw_listings

        async def slow_page(listing_id, url):
            order.append("page")
            await asyncio.sleep(0.01)
            order.append("page read")
            return await fetch_page(listing_id, url)

        async def noted_search(**kwargs):
            order.append("search")
            return await search(**kwargs)

        adapter.fetch_ad_details, adapter.fetch_raw_listings = slow_page, noted_search
        sched.loop.minutes = 1
        reading = asyncio.create_task(sched.read_waiting_pages())
        await asyncio.sleep(0)
        assert not sched.is_running  # reading a page is no check: "Run Check" stays usable
        result = await sched.run_once()
        assert await reading == 1
        assert result.status == "success"
        assert order == ["page", "page read", "search"]

    @pytest.mark.asyncio
    async def test_scoring_again_waits_for_the_page_being_read(self, waiting):
        """Else it could save the ad's older specs over what the page says."""
        sched, adapter, _ = waiting
        order = []
        fetch_page, stored = adapter.fetch_ad_details, sched._stored_listings

        async def slow_page(listing_id, url):
            order.append("page")
            await asyncio.sleep(0.01)
            order.append("page read")
            return await fetch_page(listing_id, url)

        def noted(*args, **kwargs):
            order.append("scoring")
            return stored(*args, **kwargs)

        adapter.fetch_ad_details, sched._stored_listings = slow_page, noted
        sched.loop.minutes = 1  # all six pages at once, but for the scoring that waits
        reading = asyncio.create_task(sched.read_waiting_pages())
        await asyncio.sleep(0)
        assert (await sched.rescore()).status == "success"
        assert await reading == 1
        assert order == ["page", "page read", "scoring"]

    @pytest.mark.asyncio
    async def test_not_while_a_check_runs_here_or_in_another_process(self, waiting, tmp_path):
        sched, adapter, _ = waiting
        async with sched._run_lock:
            assert await sched.read_waiting_pages() == 0
        sched._lock_path = tmp_path / "check.lock"
        with _process_lock(sched._lock_path):
            assert await sched.read_waiting_pages() == 0
        assert adapter.page_requests == []
        assert await sched.read_waiting_pages() == 2  # they still wait

    @pytest.mark.asyncio
    async def test_a_block_ends_the_reading_and_is_in_the_next_checks_log(self, waiting):
        sched, adapter, _ = waiting
        adapter.block_after = 1
        assert await sched.read_waiting_pages() == 1
        assert await sched.read_waiting_pages() == 0
        assert adapter.page_requests == ["A1"]
        result = await sched.run_once()
        assert any("between checks: olx_ba: blocked while reading ad pages" in w for w in result.warnings)

    @pytest.mark.asyncio
    async def test_unreadable_pages_are_not_asked_for_one_after_another(self, waiting):
        sched, adapter, _ = waiting
        adapter.pages = {}
        assert await sched.read_waiting_pages() == 2
        assert await sched.read_waiting_pages() == 0
        result = await sched.run_once()
        assert any("2 ad page(s) could not be read" in w for w in result.warnings)

    @pytest.mark.asyncio
    async def test_within_the_checks_page_budget(self, waiting):
        sched, adapter, _ = waiting
        budget = sched._page_budget(sched.config.sources[0], new_ads=False)
        budget.pages = sched.config.sources[0].ad_pages_per_run - 1
        sched.loop.minutes = 1
        assert await sched.read_waiting_pages() == 1

    @pytest.mark.asyncio
    async def test_new_ads_do_not_use_up_the_budget_between_checks(self, base_config_dict, tmp_path):
        st = Storage(tmp_path / "p.db")
        old = [raw(f"A{i}", f"Laptop Core 5 model {i}", 1500, hours_old=i) for i in (1, 2, 3)]
        await pipeline(base_config_dict, st, PageAdapter(listings=old), pages_per_run=0).run_once()
        new = [raw(f"N{i}", f"HP laptop Core 7 nr {i}", 1500, hours_old=0.1 * i) for i in (1, 2, 3)]
        adapter = PageAdapter(listings=new + old, pages={l.listing_id: {} for l in new + old})
        sched = pipeline(base_config_dict, st, adapter, pages_per_run=2)
        sched.loop = Loop(minutes=1)
        try:
            await sched.run_once()
            assert adapter.page_requests == ["N1", "N2"]
            assert await sched.read_waiting_pages() == 2
            # The new ad left without its page comes before the older ones.
            assert adapter.page_requests[2:] == ["N3", "A1"]
            assert await sched.read_waiting_pages() == 0  # as many again, no more
            assert st.unalerted_listings() == {("olx_ba", "N3")}
            await sched.run_once()  # it goes through this check's alerts as new
            assert st.unalerted_listings() == set()
        finally:
            st.close()

    @pytest.mark.asyncio
    async def test_stop_ends_the_reading(self, waiting):
        sched, adapter, _ = waiting
        started = asyncio.Event()

        async def hanging(listing_id, url):
            started.set()
            await asyncio.Event().wait()

        adapter.fetch_ad_details = hanging
        reading = asyncio.create_task(sched.read_waiting_pages())
        await started.wait()
        await sched.stop()
        assert reading.cancelled()

    @pytest.mark.asyncio
    async def test_the_progress_bar_leaves_the_step_out(self, waiting):
        sched, _, _ = waiting
        assert RunProgress("r", NOW, sched._progress_plan()).snapshot(NOW)["steps"] == 5
        sched.loop = None
        assert RunProgress("r", NOW, sched._progress_plan()).snapshot(NOW)["steps"] == 6


@pytest.mark.asyncio
async def test_the_next_adapter_keeps_the_pace_of_the_last(base_config_dict, tmp_path):
    slept: list[float] = []
    time = SimpleNamespace(now=100.0)

    def factory(sc):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text=ad_page_html({"RAM": "8"})))
        return OlxAdapter(sc, async_client=httpx.AsyncClient(transport=transport), clock=lambda: time.now,
                          sleeper=lambda seconds: slept.append(seconds))

    st = Storage(tmp_path / "p.db")
    sched = pipeline(base_config_dict, st, None)
    sched.adapter_factory = factory
    source = sched.config.sources[0]
    try:
        await sched._adapter(source).fetch_ad_details("1", "https://olx.test/1")
        await sched._close_adapters()
        time.now += 2
        await sched._adapter(source).fetch_ad_details("2", "https://olx.test/2")
    finally:
        st.close()
    assert slept == [source.ad_page_delay - 2]
