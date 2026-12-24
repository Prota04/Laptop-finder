"""Unit tests for Module 6: Listing Parser (src/services/listing_parser.py).

No network I/O — inputs are pre-built RawListing records (adapter shape and
plain dicts) parsed against the repo config.json (BAM rate ≈ 0.51129).
"""

from __future__ import annotations

import pytest

from src.config import AppConfig, SourceConfig, load_config
from src.services.listing_parser import (
    ListingParser,
    ParseResult,
    parse_raw_listings,
    parse_specs,
    spec_confidence,
)
from src.sources.base import RawListing


@pytest.fixture(scope="module")
def app(repo_config_path) -> AppConfig:
    return load_config(repo_config_path)


@pytest.fixture(scope="module")
def olx_source(app: AppConfig) -> SourceConfig:
    return app.get_source("olx_ba")


@pytest.fixture()
def parser(app: AppConfig) -> ListingParser:
    return ListingParser(app)


def raw(**kw) -> RawListing:
    """Adapter-shape RawListing with OLX-style fields dict."""
    fields = kw.pop("fields", {})
    defaults = {
        "price_text": "1.250 KM",
        "location": "Sarajevo",
        "description": None,
        "raw_attributes": {},
        "is_sponsored": False,
        "images_count": 5,
        "posted_text": "Danas u 14:32",
    }
    merged = {**defaults, **fields}
    base = {
        "listing_id": "123456",
        "source": "olx_ba",
        "url": "https://www.olx.ba/produkt/laptop/123456",
        "title": "Dell Latitude 7490 i5 8250U 8GB 256 SSD",
        "currency_hint": "BAM",
    }
    base.update(kw)
    return RawListing(fields=merged, **base)


# --------------------------------------------------------------------------- #
# a) Valid OLX raw listing
# --------------------------------------------------------------------------- #
class TestValidOlxListing:
    def test_full_parse(self, parser: ListingParser, olx_source: SourceConfig):
        result = parser.parse([raw()], olx_source)
        assert result.parsed_count == 1
        assert result.skipped_count == 0
        assert len(result.errors) == 0

        l = result.listings[0]
        assert l.source == "olx_ba"
        assert l.listing_id == "123456"
        assert l.title == "Dell Latitude 7490 i5 8250U 8GB 256 SSD"
        assert l.category == "laptops"
        assert l.status == "active"
        assert l.location == "Sarajevo"
        assert l.images_count == 5
        assert l.currency == "BAM"
        assert l.price == 1250.0
        # 1250 BAM × configured 0.51129 ≈ 639.11 EUR
        assert l.price_normalized == pytest.approx(639.11, abs=0.05)
        assert l.parsed_specs.ram_gb == 8
        assert l.parsed_specs.storage_gb == 256
        assert l.parsed_specs.storage_type == "SSD"
        assert l.parsed_specs.cpu.normalized_name is not None
        # local BA source: zero shipping/customs, total == normalized price
        assert l.shipping_cost_normalized == 0.0
        assert l.estimated_customs_tax == 0.0
        assert l.ships_to_target_country is True
        assert l.total_price_normalized == pytest.approx(l.price_normalized, abs=0.01)
        assert l.effective_price_eur == l.total_price_normalized
        assert l.raw_payload  # preserved raw fields
        assert l.confidence > 0.7  # CPU + RAM + storage + price → high-ish

    def test_dict_shape_input(self, parser: ListingParser, olx_source: SourceConfig):
        d = {
            "listing_id": "777",
            "source": "olx_ba",
            "url": "https://www.olx.ba/produkt/777",
            "title": "HP ProBook i3 8GB 256 SSD",
            "price_text": "850 BAM",
            "currency": "BAM",
        }
        result = parser.parse([d], olx_source)
        assert result.parsed_count == 1
        assert result.listings[0].price == 850.0


# --------------------------------------------------------------------------- #
# b) "Po dogovoru" / negotiable prices
# --------------------------------------------------------------------------- #
class TestNegotiablePrice:
    @pytest.mark.parametrize("text", ["Po dogovoru", "Cijena na upit", None])
    def test_no_numeric_price_but_still_parses(
        self, parser: ListingParser, olx_source: SourceConfig, text
    ):
        result = parser.parse([raw(fields={"price_text": text})], olx_source)
        assert result.parsed_count == 1, result.errors
        l = result.listings[0]
        assert l.price is None
        assert l.price_normalized is None
        assert l.total_price_normalized is None
        assert l.listing_id == "123456"  # listing still valid
        assert l.parsed_specs.ram_gb == 8

    def test_po_dogovoru_marks_negotiable(self, parser, olx_source):
        result = parser.parse([raw(fields={"price_text": "Cijena po dogovoru"})], olx_source)
        assert result.listings[0].negotiable is True


# --------------------------------------------------------------------------- #
# c) Sponsored listing
# --------------------------------------------------------------------------- #
class TestSponsored:
    def test_flag_propagates(self, parser: ListingParser, olx_source: SourceConfig):
        result = parser.parse(
            [raw(fields={"is_sponsored": True}), raw(listing_id="123457")],
            olx_source,
        )
        assert result.parsed_count == 2
        assert result.listings[0].is_sponsored is True
        assert result.listings[1].is_sponsored is False


# --------------------------------------------------------------------------- #
# d) Duplicate batch on composite (source, listing_id)
# --------------------------------------------------------------------------- #
class TestDuplicates:
    def test_keeps_first_and_counts_duplicate(
        self, parser: ListingParser, olx_source: SourceConfig
    ):
        dup_a = raw(fields={"price_text": "1.250 KM"})
        dup_b = raw(fields={"price_text": "9.999 KM"})  # same id/source
        result = parser.parse([dup_a, dup_b], olx_source)
        assert len(result.listings) == 1
        assert result.parsed_count == 1
        assert result.skipped_count == 1
        assert result.duplicate_count == 1
        assert any(e.reason == "duplicate" for e in result.errors)
        assert result.listings[0].price == 1250.0  # first occurrence wins

    def test_same_id_different_source_not_duplicate(
        self, parser: ListingParser, olx_source: SourceConfig
    ):
        a = raw(listing_id="123456", source="olx_ba")
        b = raw(listing_id="123456", source="ekupi_ba")
        # No explicit SourceConfig pin → per-record "source" drives resolution,
        # so the composite (source, listing_id) keys differ and both survive.
        result = parser.parse([a, b])
        assert result.parsed_count == 2
        assert result.duplicate_count == 0
        assert {l.source for l in result.listings} == {"olx_ba", "ekupi_ba"}


# --------------------------------------------------------------------------- #
# e) Missing required identity fields
# --------------------------------------------------------------------------- #
class TestSkips:
    def test_missing_listing_id(self, parser: ListingParser, olx_source: SourceConfig):
        result = parser.parse([raw(listing_id="")], olx_source)
        assert result.parsed_count == 0
        assert result.skipped_count == 1
        assert result.errors[0].reason == "missing_listing_id"

    def test_missing_title(self, parser: ListingParser, olx_source: SourceConfig):
        result = parser.parse([raw(title="   ")], olx_source)
        assert result.errors[0].reason == "missing_title"

    def test_missing_url(self, parser: ListingParser, olx_source: SourceConfig):
        result = parser.parse([raw(url=None)], olx_source)
        assert result.errors[0].reason == "missing_url"

    def test_standalone_component_skipped(self, parser, olx_source):
        result = parser.parse(
            [raw(title="SSD 512GB polovan", fields={"description": None})], olx_source
        )
        assert result.parsed_count == 0
        assert result.errors[0].reason == "not_a_laptop"

    def test_unsupported_type_recorded(self, parser: ListingParser, olx_source):
        result = parser.parse(["not a listing at all"], olx_source)
        assert result.skipped_count == 1
        assert result.errors[0].reason == "unsupported_type"


# --------------------------------------------------------------------------- #
# f) Suspicious prices: Gratis / 0
# --------------------------------------------------------------------------- #
class TestSuspiciousPrices:
    @pytest.mark.parametrize("text", ["Gratis", "0"])
    def test_zero_free_never_valid_deal_price(
        self, parser: ListingParser, olx_source: SourceConfig, text
    ):
        result = parser.parse([raw(fields={"price_text": text})], olx_source)
        assert result.parsed_count == 1  # kept, but flagged
        l = result.listings[0]
        assert l.price is None
        assert l.price_normalized is None
        assert l.total_price_normalized is None
        assert any("suspicious" in w for w in l.parse_warnings)

    def test_implausible_high_price_flagged(self, parser, olx_source):
        result = parser.parse([raw(fields={"price_text": "99.000 KM"})], olx_source)
        l = result.listings[0]
        assert l.price is None
        assert any("suspicious" in w for w in l.parse_warnings)


# --------------------------------------------------------------------------- #
# g) Normalizer integration (single source of truth)
# --------------------------------------------------------------------------- #
class TestNormalizerIntegration:
    def test_rtx_3060_title(self, parser: ListingParser, olx_source: SourceConfig):
        result = parser.parse(
            [raw(title="Gaming laptop RTX 3060 16GB 512GB", listing_id="555")],
            olx_source,
        )
        l = result.listings[0]
        assert l.parsed_specs.ram_gb == 16
        assert l.parsed_specs.storage_gb == 512
        gpu = l.parsed_specs.gpu.normalized_name or ""
        assert "RTX 3060" in gpu
        assert l.parsed_specs.gpu.is_dedicated is True

    def test_structured_params_feed_normalizer(
        self, parser: ListingParser, olx_source: SourceConfig
    ):
        result = parser.parse(
            [
                raw(
                    title="Notebook nepoznat",
                    fields={
                        "raw_attributes": {"Procesor": "Ryzen 5 5500U", "RAM": "16/512"}
                    },
                )
            ],
            olx_source,
        )
        l = result.listings[0]
        assert l.parsed_specs.ram_gb == 16
        assert l.parsed_specs.storage_gb == 512
        assert l.parsed_specs.cpu.family is not None and "Ryzen" in l.parsed_specs.cpu.family

    def test_no_specs_gives_low_confidence(self, parser, olx_source):
        result = parser.parse(
            [raw(title="Laptop za prodaju", fields={"description": None})], olx_source
        )
        l = result.listings[0]
        assert l.confidence <= 0.6
        assert l.parsed_specs.ram_gb is None


# --------------------------------------------------------------------------- #
# Price format handling & module-level API
# --------------------------------------------------------------------------- #
class TestPriceFormats:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [("1.250 KM", 1250.0), ("850 BAM", 850.0), ("850", 850.0), ("1 250 KM", 1250.0)],
    )
    def test_formats(self, parser, olx_source, text, expected):
        result = parser.parse([raw(fields={"price_text": text})], olx_source)
        assert result.listings[0].price == expected

    def test_module_function_with_repo_config(self):
        result = parse_raw_listings([raw()])
        assert isinstance(result, ParseResult)
        assert result.parsed_count == 1
        assert result.listings[0].source == "olx_ba"

    def test_ships_to_target_and_total_for_local(self):
        result = parse_raw_listings([raw()])
        l = result.listings[0]
        assert l.ships_to_target_country is True
        assert l.total_price_normalized == pytest.approx(l.price_normalized, abs=0.01)


# --------------------------------------------------------------------------- #
# Structured values supplied by the adapter
# --------------------------------------------------------------------------- #
class TestStructuredFields:
    def _one(self, parser, olx_source, **kw):
        return parser.parse([raw(**kw)], olx_source).listings[0]

    def test_numeric_price_beats_display_text(self, parser, olx_source):
        listing = self._one(parser, olx_source, fields={"price_text": None, "price_value": 849.0})
        assert listing.price == 849.0

    def test_implausible_numeric_price_is_rejected(self, parser, olx_source):
        listing = self._one(parser, olx_source, fields={"price_text": None, "price_value": 5.0})
        assert listing.price is None
        assert any("suspicious" in w for w in listing.parse_warnings)

    def test_price_on_request_is_negotiable_not_suspicious(self, parser, olx_source):
        listing = self._one(parser, olx_source, fields={"price_text": "Na upit", "price_value": None})
        assert listing.price is None
        assert listing.negotiable is True
        assert not any("suspicious" in w for w in listing.parse_warnings)

    def test_stated_condition_is_used(self, parser, olx_source):
        assert self._one(parser, olx_source, fields={"condition": "used"}).condition == "used"

    def test_admitted_damage_beats_stated_condition(self, parser, olx_source):
        listing = self._one(
            parser, olx_source, title="Dell i5 8GB oštećen ekran", fields={"condition": "new"}
        )
        assert listing.condition == "damaged"

    def test_seller_type_and_extra_attributes(self, parser, olx_source):
        listing = self._one(
            parser, olx_source,
            fields={"seller_type": "business", "source_attributes": {"city_id": 37}},
        )
        assert listing.seller_type == "business"
        assert listing.raw_attributes["city_id"] == "37"

    def test_coordinates_never_become_a_location(self, parser, olx_source):
        listing = self._one(parser, olx_source, fields={"location": {"lat": 1.0, "lon": 2.0}})
        assert listing.location is None

    def test_hardware_details_reach_the_model(self, parser, olx_source):
        specs = self._one(
            parser, olx_source, title="Lenovo i5-8250U RTX 3050 8GB RAM 256GB SSD"
        ).parsed_specs
        assert specs.cpu.model == "8250U"
        assert specs.gpu.brand == "NVIDIA"
        assert specs.gpu.gpu_type == "dedicated"


class TestAccessories:
    @pytest.mark.parametrize(
        "title",
        ["Tastatura za Lenovo T480", "Punjač Dell 65W", "Laptop baterija nova", "Torba za laptop",
         "Rezervni dijelovi HP"],
    )
    def test_parts_are_flagged(self, parser, olx_source, title):
        assert parser.parse([raw(title=title)], olx_source).listings[0].is_accessory_or_parts

    @pytest.mark.parametrize(
        "title", ["Dell Latitude 7490 nova baterija", "HP 840 ekran 15.6 touch"]
    )
    def test_laptops_mentioning_a_part_are_not(self, parser, olx_source, title):
        assert not parser.parse([raw(title=title)], olx_source).listings[0].is_accessory_or_parts


# --------------------------------------------------------------------------- #
# Integrated graphics and memory type
# --------------------------------------------------------------------------- #
class TestGraphicsAndMemory:
    def test_unnamed_integrated_graphics_come_from_the_cpu(self, parser, olx_source):
        l = parser.parse(
            [raw(title="Lenovo IdeaPad 5 Ryzen 7 8845HS 16GB LPDDR5X 1TB")], olx_source
        ).listings[0]
        gpu = l.parsed_specs.gpu
        assert gpu.normalized_name == "AMD Radeon 780M"
        assert gpu.gpu_type == "integrated"
        assert gpu.from_cpu is True
        assert gpu.raw is None  # the ad itself never named it
        assert l.parsed_specs.ram_type == "LPDDR5X"

    def test_a_named_graphics_card_is_kept(self, parser, olx_source):
        l = parser.parse([raw(title="Asus TUF i7-13620H RTX 4060 16GB DDR5")], olx_source).listings[0]
        assert l.parsed_specs.gpu.normalized_name == "NVIDIA GeForce RTX 4060 Laptop"
        assert l.parsed_specs.gpu.from_cpu is False

    def test_an_unnamed_graphics_card_is_not_replaced(self, parser, olx_source):
        listing = raw(
            title="HP ZBook i7-11850H 32GB",
            fields={"raw_attributes": {"Vrsta grafičke": "Zasebna"}},
        )
        gpu = parser.parse([listing], olx_source).listings[0].parsed_specs.gpu
        assert gpu.normalized_name is None
        assert gpu.is_dedicated is True

    @pytest.mark.parametrize("kind", ["Integrisana + Zasebna", "Zasebna", "Integrisana", None])
    def test_a_card_the_description_names_is_believed_whatever_graphics_type_is_ticked(self, kind):
        # Lenovo Legion 5, olx.ba ad 82096928: both ticked, the card only in the description.
        params = {"Memorija grafičke": "8 GB", "Model procesora": "Intel Core i7-13650HX"}
        if kind:
            params["Vrsta grafičke"] = kind
        specs = parse_specs(
            "Lenovo Legion 5 ZADNJA CIJENA",
            "Grafička kartica: NVIDIA GeForce RTX 4060 8 GB GDDR6",
            params,
        )
        assert specs.gpu.normalized_name == "NVIDIA GeForce RTX 4060 Laptop"
        assert (specs.gpu.gpu_type, specs.gpu.vram_gb) == ("dedicated", 8)

    def test_a_card_the_description_names_beats_a_plain_integrated(self):
        # Acer Nitro V ANV16-42-R309, olx.ba ad 73723199: only "Integrisana" ticked.
        specs = parse_specs(
            "Gaming laptop ACER Nitro V ANV16-42-R309",
            "ACER Nitro V Gaming laptop ANV16-42-R309 AMD Ryzen 5 240, 16GB DDR5 RAM, "
            "512GB SSD, Nvidia GeForce RTX 5050 8GB",
            {"Vrsta grafičke": "Integrisana"},
        )
        assert (specs.gpu.normalized_name, specs.gpu.gpu_type) == (
            "NVIDIA GeForce RTX 5050 Laptop", "dedicated",
        )

    def test_a_plain_integrated_without_a_named_card_stays_integrated(self):
        specs = parse_specs(
            "Lenovo IdeaPad Slim 3 16GB", "Odličan laptop za školu.",
            {"Vrsta grafičke": "Integrisana", "Model procesora": "AMD Ryzen 5 7520U"},
        )
        assert (specs.gpu.normalized_name, specs.gpu.gpu_type) == ("AMD Radeon 610M", "integrated")

    def test_a_card_the_title_names_beats_the_integrated_characteristic(self):
        # HP EliteBook 850 G5, olx.ba ad 80165541.
        specs = parse_specs(
            "HP 850 G5 i7 8 GEN 16GB RAM 512GB NVME AMD RX 540X 2GB FULL HD",
            "GRAFIKA: AMD Radeon RX 540X 2 GB GDDR5",
            {"Vrsta grafičke": "Integrisana + Zasebna", "Grafička karta": "Intel UHD Graphics 620"},
        )
        assert (specs.gpu.normalized_name, specs.gpu.vram_gb) == ("AMD Radeon RX 540X", 2)
        assert specs.ram_gb == 16

    def test_a_vague_integrated_name_gets_the_exact_one(self, parser, olx_source):
        listing = raw(title="Dell Latitude 7490 i5-8250U 8GB Intel UHD Graphics")
        gpu = parser.parse([listing], olx_source).listings[0].parsed_specs.gpu
        assert gpu.normalized_name == "Intel UHD Graphics 620"
        assert gpu.from_cpu is True
        assert gpu.raw == "Intel UHD Graphics"

    @pytest.mark.parametrize(
        ("laptop", "called", "said", "graphics"),
        [
            ("ASUS Zenbook 14 Core Ultra 5 225H", "Intel Arc", "Intel Arc Graphics", "Intel Arc 130T"),
            ("HP EliteBook Core Ultra 5 235U", "Intel Arc", "Intel Arc Graphics", "Intel Graphics 4Xe"),
            ("Asus Vivobook 15 i5-13420H", "Iris Xe", "Intel Iris Xe Graphics", "Intel UHD Graphics 48EU"),
            ("Lenovo E595 Ryzen 5 3500U", "Radeon Vega", "AMD Radeon Vega Graphics", "AMD Radeon Vega 8 Graphics"),
            ("HP 255R G10 Ryzen 7 7735U", "Intel UHD", "Intel UHD Graphics", "AMD Radeon 680M"),
        ],
    )
    def test_the_cpu_tells_its_graphics_whatever_the_ad_calls_them(self, laptop, called, said, graphics):
        gpu = parse_specs(f"{laptop} {called}", None, {}).gpu
        assert (gpu.normalized_name, gpu.raw, gpu.from_cpu, gpu.gpu_type) == (graphics, said, True, "integrated")
        assert parse_specs(laptop, None, {}).gpu.normalized_name == graphics

    def test_graphics_the_ad_names_right_are_its_own(self):
        gpu = parse_specs("ASUS Zenbook 14 Core Ultra 5 225H Arc 130T", None, {}).gpu
        assert (gpu.normalized_name, gpu.raw, gpu.from_cpu) == ("Intel Arc 130T", "Intel Arc 130T", False)

    def test_a_radeon_beside_an_intel_cpu_may_be_a_card(self):
        gpu = parse_specs("Lenovo Thinkbook 16 Core 5 210H AMD Radeon Graphics", None, {}).gpu
        assert (gpu.normalized_name, gpu.from_cpu) == ("AMD Radeon Graphics", False)


class TestGamingLaptops:
    """Gaming lines are only sold with a graphics card, whatever the ad ticks."""

    def test_an_unnamed_card_is_unknown_not_the_processors_graphics(self):
        gpu = parse_specs("Lenovo LOQ 15IRX10 i7-13700HX 16GB", None, {"Vrsta grafičke": "Integrisana"}).gpu
        assert (gpu.normalized_name, gpu.is_dedicated, gpu.gpu_type, gpu.from_cpu) == (None, True, "dedicated", False)

    def test_the_model_code_tells_the_card(self):
        gpu = parse_specs("ASUS ROG Strix G614PR-RV036 R9 8940HX", None, {"Vrsta grafičke": "Integrisana"}).gpu
        assert gpu.normalized_name == "NVIDIA GeForce RTX 5070 Ti Laptop"
        assert (gpu.raw, gpu.inferred_from) == (None, "its model code G614PR")

    def test_a_card_the_ad_names_counts_before_the_code(self):
        gpu = parse_specs("ASUS ROG Strix G614PR RTX 5070", None, {}).gpu
        assert (gpu.normalized_name, gpu.inferred_from) == ("NVIDIA GeForce RTX 5070 Laptop", None)

    def test_a_number_in_the_title(self):
        specs = parse_specs("Laptop Lenovo LOQ 15IRX9 83DV00TVSC i7 4050 24G", None, {})
        assert (specs.gpu.normalized_name, specs.gpu.inferred_from) == ("NVIDIA GeForce RTX 4050 Laptop", None)
        assert specs.cpu.normalized_name == "Intel Core i7"  # not an i7-4050

    def test_strix_halo_has_no_card(self):
        gpu = parse_specs("ASUS TUF Gaming A14 Ryzen AI Max+ 392 32GB", None, {}).gpu
        assert gpu.is_dedicated is not True

    def test_other_laptops_keep_their_built_in_graphics(self):
        gpu = parse_specs("Lenovo IdeaPad Slim 3 i7-13620H", None, {}).gpu
        assert (gpu.normalized_name, gpu.from_cpu) == ("Intel UHD Graphics 64EU", True)


class TestSourcesThatDisagree:
    """Title, characteristics and description each say a size: two that agree
    outvote the third (December 2026 ads)."""

    @pytest.mark.parametrize(
        ("title", "ram", "description", "expected"),
        [
            ("Vivobook 16 X1607QA 16GB 512GB", "32 GB", "RAM 16GB LPDDR5X", 16),  # the characteristic is wrong
            ("HP Victus RTX 4060 8 GB", "16 GB", "16 GB RAM DDR5", 16),  # the title's is the card's memory
            ("MSI Cyborg 15 16GB/512GB", "16 GB", "GeForce RTX 5050 8GB", 16),
            ("HP 200 G2i 8GB 512GB", "12 GB", None, 8),  # 12 GB is what shops leave ticked
            ("Dell Latitude 5420", "12 GB", None, 12),  # ... but all this ad says
            ("RTX 4060 8GB", None, None, 8),
        ],
    )
    def test_memory(self, title, ram, description, expected):
        specs = parse_specs(title, description, {"RAM": ram} if ram else {})
        assert (specs.ram_gb, specs.also_said) == (expected, {})

    @pytest.mark.parametrize(
        ("title", "ssd", "hdd", "description", "expected"),
        [
            ("Lenovo ThinkPad L540 128GB SSD", "250 gb", None, "SSD 128 GB", 128),
            ("HP ProBook 1TB SSD", "1000 gb", None, "512 GB", 1024),  # one drive, two ways to write it
            ("HP 470 G7 i5-10210U/16/256/1tb", "256 gb", None, None, 256),  # the terabyte is the hard drive
            ("MSI GF72 256GB SSD", "256 gb", "1000 gb", None, 256),
            ("Dell Latitude 5410", "2470 gb", None, "SSD 238 GB", 238),  # no laptop has 2470 GB
        ],
    )
    def test_storage(self, title, ssd, hdd, description, expected):
        params = {k: v for k, v in (("SSD kapacitet", ssd), ("HDD kapacitet", hdd)) if v}
        specs = parse_specs(title, description, params)
        assert (specs.storage_gb, specs.also_said) == (expected, {})

    @pytest.mark.parametrize(
        ("title", "display", "description", "expected"),
        [
            ("Lenovo IdeaPad Slim 3 15.6 FHD", '10.1"', 'Ekran 15.6"', 15.6),
            ("HP ProBook 4 G1iR", '12"', 'Ekran: 16" WUXGA', 16),
            ('MacBook Pro 15" 2019', '15.4"', None, 15.4),  # "15" is the name of a 15.4
            ("Lenovo V15", '15.6"', None, 15.6),
        ],
    )
    def test_screen(self, title, display, description, expected):
        assert parse_specs(title, description, {"Display": display}).screen_size_inches == expected

    def test_two_figures_nothing_settles_cost_some_confidence(self):
        specs = parse_specs("HP 17-cp3000nm i5-1335U 32GB 512GB", None, {"RAM": "16 GB"})
        assert (specs.ram_gb, specs.also_said) == (32, {"ram": "16 GB"})  # the title's
        settled = parse_specs("HP 17-cp3000nm i5-1335U 32GB 512GB", None, {"RAM": "32 GB"})
        assert spec_confidence(specs, 900) == pytest.approx(spec_confidence(settled, 900) - 0.05)


class TestRefreshSpecs:
    def test_stored_specs_are_read_again(self, parser, olx_source):
        listing = parser.parse([raw(title="Acer Aspire Core 7 150U 16GB DDR5 512GB")], olx_source).listings[0]
        old = listing.model_copy(update={
            "parsed_specs": listing.parsed_specs.model_copy(update={
                "gpu": listing.parsed_specs.gpu.model_copy(
                    update={"normalized_name": None, "from_cpu": False}
                ),
                "ram_type": None,
            }),
            "confidence": 0.1,
        })
        fresh = parser.refresh_specs(old)
        assert fresh.parsed_specs == listing.parsed_specs
        assert fresh.confidence == listing.confidence
        assert fresh.last_seen_at == old.last_seen_at

    def test_unchanged_specs_return_the_same_listing(self, parser, olx_source):
        listing = parser.parse([raw()], olx_source).listings[0]
        assert parser.refresh_specs(listing) is listing

    def test_the_adapters_own_attributes_are_not_specs(self, parser, olx_source):
        listing = parser.parse(
            [raw(title="Laptop i5-8250U", fields={"source_attributes": {"original_price": "16/512"}})],
            olx_source,
        ).listings[0]
        assert listing.parsed_specs.ram_gb is None
        assert parser.refresh_specs(listing) is listing


def test_the_screen_and_battery_are_read_from_the_ad():
    from src.services.listing_parser import parse_specs

    specs = parse_specs("Lenovo IdeaPad 5 OLED 16GB", "Baterija 57Wh, 120Hz", {"Rezolucija": "2880 x 1800"})
    assert (specs.screen.width_px, specs.screen.height_px, specs.screen.panel, specs.screen.refresh_hz) == (
        2880, 1800, "OLED", 120)
    assert specs.battery_wh == 57.0
