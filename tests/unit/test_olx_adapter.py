"""Unit tests for the OLX.ba source adapter (Module 5).

All HTTP goes into an ``httpx.MockTransport`` — these tests NEVER touch the
real olx.ba website.
Synthetic HTML fixtures live in tests/fixtures/olx/.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest

from src.config import SourceConfig
from src.sources.base import BaseSourceAdapter, FetchPlan, FetchResult, RawListing
from src.sources.olx_adapter import OlxAdapter

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "olx"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture()
def olx_source_config() -> SourceConfig:
    return SourceConfig(
        name="olx_ba",
        adapter_type="olx",
        enabled=True,
        base_url="https://www.olx.ba",
        category="laptops",
        currency="BAM",
        target_shipping_country="BA",
        max_pages=3,
        delay_between_requests_seconds=0.0,
    )


def make_adapter(config: SourceConfig, handler, **kw) -> OlxAdapter:
    """OlxAdapter whose own HTTP client is answered by ``handler(url)``.

    The requests it makes are collected in ``adapter.requests``.
    """
    kw.setdefault("sleeper", lambda s: None)
    adapter = OlxAdapter(config, **kw)
    adapter.requests = []

    def answer(request: httpx.Request) -> httpx.Response:
        adapter.requests.append(request)
        return handler(str(request.url))

    adapter.async_client._transport = httpx.MockTransport(answer)
    adapter.async_client._mounts = {}
    return adapter


def _resp(html: str, status: int = 200, headers=None) -> httpx.Response:
    return httpx.Response(status, text=html, headers=headers)


PAGE1_IDS = {"6543210", "6543211", "6543212", "6543213", "6543214"}


class TestIdentity:
    def test_source_name_from_config(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp("<html></html>"))
        assert adapter.get_source_name() == "olx_ba"

    def test_is_base_adapter(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        assert isinstance(adapter, BaseSourceAdapter)

    def test_rejects_wrong_adapter_type(self, olx_source_config):
        with pytest.raises(ValueError):
            OlxAdapter(olx_source_config.model_copy(update={"adapter_type": "ebay"}))


class TestIdentification:
    """PRD §3.1: the app does not disguise itself to get past bot protection."""

    @pytest.mark.asyncio
    async def test_sends_the_configured_user_agent(self, olx_source_config):
        config = olx_source_config.model_copy(update={"user_agent": "my-tracker/2"})
        adapter = make_adapter(config, lambda url: _resp(_read("results_page1.html")))
        await adapter.fetch_raw_listings(max_pages=1)
        assert [r.headers["user-agent"] for r in adapter.requests] == ["my-tracker/2"]

    @pytest.mark.parametrize("configured", [True, False])
    def test_never_claims_to_be_a_browser(self, olx_source_config, configured):
        adapter = OlxAdapter(olx_source_config if configured else None)
        assert "Mozilla" not in adapter.async_client.headers["user-agent"]

    @pytest.mark.asyncio
    async def test_a_refusal_is_final(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda url: _resp("Just a moment...", status=403, headers={"cf-mitigated": "challenge"}),
        )
        result = await adapter.fetch_raw_listings()
        assert result.blocked is True
        assert len(adapter.requests) == 1


NEWEST_FIRST = "sort_by=date&sort_order=desc"


class TestUrlBuilding:
    def test_first_page_uses_pretraga_category_id(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        url = adapter._build_search_url(1)
        assert url == f"https://www.olx.ba/pretraga?category_id=39&{NEWEST_FIRST}"
        assert "page=" not in url

    def test_pagination_appends_page_param(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        assert adapter._build_search_url(2) == (
            f"https://www.olx.ba/pretraga?category_id=39&{NEWEST_FIRST}&page=2"
        )

    def test_numeric_category_id_passes_through(self, olx_source_config):
        cfg = olx_source_config.model_copy(update={"category": "42"})
        adapter = make_adapter(cfg, lambda url: _resp(""))
        assert "?category_id=42&" in adapter._build_search_url(1)

    def test_budget_narrows_the_search(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        params = adapter._search_params((1500.4, 2499.6))
        assert adapter._build_search_url(3, params) == (
            "https://www.olx.ba/pretraga?category_id=39&price_from=1500&price_to=2500"
            f"&{NEWEST_FIRST}&page=3"
        )

    def test_no_price_filter_without_a_real_bound(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        params = adapter._search_params((0, None))
        assert "price_" not in adapter._build_search_url(1, params)

    def test_no_price_filter_in_another_currency(self, olx_source_config):
        cfg = olx_source_config.model_copy(update={"currency": "EUR"})
        adapter = make_adapter(cfg, lambda url: _resp(""))
        params = adapter._search_params((100, 900))
        assert "price_" not in adapter._build_search_url(1, params)

    def test_pagination_params_reach_the_site(self, olx_source_config):
        def handler(url):
            if "page=2" in url:
                return _resp(_read("results_page2.html"))
            return _resp(_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        import asyncio as _a

        _a.run(adapter.fetch_raw_listings(max_pages=2))
        urls = [str(r.url) for r in adapter.requests]
        assert urls[0] == f"https://www.olx.ba/pretraga?category_id=39&{NEWEST_FIRST}"
        assert urls[1] == f"https://www.olx.ba/pretraga?category_id=39&{NEWEST_FIRST}&page=2"


class TestFetchHappyPath:
    @pytest.mark.asyncio
    async def test_returns_fetch_result_with_expected_listings(self, olx_source_config):
        def handler(url: str) -> httpx.Response:
            if "page=2" in url:
                return _resp(_read("results_page2.html"))
            if "page=3" in url:
                return _resp(_read("empty_page.html"))
            return _resp(_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        result = await adapter.fetch_raw_listings()

        assert isinstance(result, FetchResult)
        assert result.source == "olx_ba"
        # 5 cards on page 1 + 1 on page 2; page 3 empty stops pagination
        assert len(result.listings) == 6
        assert {r.listing_id for r in result.listings[:5]} == PAGE1_IDS
        assert result.pages_fetched == 3
        assert result.blocked is False
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_core_fields_extracted(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        first = result.listings[0]
        assert isinstance(first, RawListing)
        assert first.listing_id == "6543210"
        assert "Lenovo ThinkPad T480" in (first.title or "")
        assert first.url == "https://www.olx.ba/artikal/6543210/lenovo-thinkpad-t480"
        assert first.source == "olx_ba"
        assert first.currency_hint == "BAM"
        assert first.fields["price_text"] == "900 KM"
        assert first.fields["price_value"] == 900.0
        assert first.fields["location"] == "Sarajevo"
        assert first.fields["posted_text"] == "2026-11-04T18:58:39+00:00"  # date:1793818719 as ISO UTC
        assert first.fields["images_count"] == 2
        assert not first.fields.get("raw_attributes")  # Nuxt payload carries no card params


class TestEdgeCases:
    @pytest.mark.asyncio
    async def test_sponsored_flagged(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        assert by_id["6543212"].fields["is_sponsored"] is True
        assert by_id["6543210"].fields["is_sponsored"] is False

    @pytest.mark.asyncio
    async def test_po_dogovoru_price_safe(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        negotiable = by_id["6543211"]
        assert negotiable.fields["price_text"] == "Po dogovoru"
        assert not negotiable.fields["price_value"]  # negotiable -> no usable numeric price
        assert "price_suspicious" not in negotiable.fields

    @pytest.mark.asyncio
    async def test_gratis_price_marked_suspicious(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        gratis = by_id["6543213"]
        assert gratis.fields["price_text"] == "Gratis"
        assert not gratis.fields["price_value"]  # payload price is 0 ("Gratis")
        assert gratis.fields.get("price_suspicious") is True

    @pytest.mark.asyncio
    async def test_missing_price_and_location_graceful(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        noprice = by_id["6543214"]
        assert noprice.fields["price_text"] is None
        assert noprice.fields["price_value"] is None
        assert noprice.fields["images_count"] is None  # missing image count ok
        assert not noprice.fields.get("price_suspicious")  # price absent, not "free"
        sponsored_noloc = by_id["6543212"]
        assert not sponsored_noloc.fields.get("location")  # missing location ok

    @pytest.mark.asyncio
    async def test_thousands_separator_parsed(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        assert by_id["6543212"].fields["price_value"] == 1250.0


class TestHoistedPayload:
    """Real pages hoist repeated values into function parameters."""

    @pytest.fixture()
    def listings(self, olx_source_config):
        import asyncio as _a

        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_hoisted.html"))
        )
        result = _a.run(adapter.fetch_raw_listings(max_pages=1))
        assert result.errors == []
        return {r.listing_id: r for r in result.listings}

    def test_hoisted_price_is_resolved(self, listings):
        assert listings["80583685"].fields["price_value"] == 849.0
        assert listings["80583685"].fields["price_text"] == "849 KM"
        assert listings["80583686"].fields["price_value"] == 849.0

    def test_title_with_quotes_and_braces_survives(self, listings):
        assert listings["80583685"].title == (
            'Laptop LENOVO 15.6" RYZEN 3; 8GB DDR5 {Slim},{3}'
        )

    def test_condition_and_seller_type(self, listings):
        assert listings["80583685"].fields["condition"] == "new"
        assert listings["80583685"].fields["seller_type"] == "business"
        assert listings["80583686"].fields["condition"] == "used"
        assert listings["80583686"].fields["seller_type"] == "private"

    def test_wanted_and_hidden_ads_are_skipped(self, listings):
        assert set(listings) == {"80583685", "80583686", "80583688"}

    def test_price_on_request_has_no_price(self, listings):
        fields = listings["80583688"].fields
        assert fields["price_value"] is None
        assert fields["negotiable"] is True
        assert "price_suspicious" not in fields

    def test_coordinates_are_not_a_place_name(self, listings):
        assert listings["80583686"].fields["location"] is None

    def test_city_id_names_the_place(self, listings):
        assert listings["80583685"].fields["location"] == "Tuzla"

    def test_promotion_level_is_kept_but_not_trusted(self, listings):
        fields = listings["80583685"].fields
        assert fields["is_sponsored"] is False
        assert fields["source_attributes"]["sponsored_level"] == 2

    def test_image_urls_are_decoded(self, listings):
        assert listings["80583685"].fields["images"][0] == "https://cdn.olx.ba/1.webp"


class TestRebuiltSite:
    """Pages of the site OLX launched in late 2026."""

    @pytest.fixture()
    def page(self, olx_source_config):
        import asyncio as _a

        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_rebuilt_site.html"))
        )
        result = _a.run(adapter.fetch_raw_listings(max_pages=1))
        assert result.errors == []
        return {r.listing_id: r for r in result.listings}

    def test_rentals_are_skipped(self, page):
        assert set(page) == {"90000001", "90000002", "90000003", "90000005"}

    def test_listing_fields(self, page):
        listing = page["90000001"]
        assert listing.title == "ThinkPad T14 i5-1135G7"
        assert listing.url == "https://www.olx.ba/artikal/ad-90000001"
        assert listing.fields["price_value"] == 799.0  # not the crossed-out 999
        assert listing.fields["condition"] == "used"
        assert listing.fields["seller_type"] == "business"
        assert listing.fields["images_count"] == 2
        assert listing.fields["is_sponsored"] is False
        assert listing.fields["posted_text"].startswith("2026-12-11T")

    def test_city_id_names_the_place_when_the_name_is_blank(self, page):
        # The rebuilt site sends an empty city name and only the OLX city id.
        assert page["90000001"].fields["location"] == "Banja Luka"
        assert page["90000001"].fields["source_attributes"]["city_id"] == 79

    def test_private_seller_with_a_place(self, page):
        fields = page["90000002"].fields
        assert (fields["seller_type"], fields["location"]) == ("private", "Tuzla")
        assert fields["price_value"] == 1200.0

    @pytest.mark.parametrize("listing_id", ["90000003", "90000005"])
    def test_hidden_price_and_auction_bid_are_not_prices(self, page, listing_id):
        assert page[listing_id].fields["price_value"] is None

    def test_specs_stated_in_the_ad_form_are_used(self, page, olx_source_config, base_config_dict):
        from src.config import AppConfig
        from src.services.listing_parser import ListingParser

        parser = ListingParser(AppConfig.model_validate(base_config_dict))
        listing = parser.parse([page["90000001"]], olx_source_config).listings[0]
        assert listing.parsed_specs.ram_gb == 16
        assert listing.parsed_specs.storage_gb == 512
        auction = parser.parse([page["90000005"]], olx_source_config).listings[0]
        assert auction.price is None

    def test_page_number_is_checked(self, olx_source_config):
        import asyncio as _a

        # The site answers every request with its first page.
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_rebuilt_site.html"))
        )
        result = _a.run(adapter.fetch_raw_listings(max_pages=3))
        assert len(adapter.requests) == 2
        assert any("repeated" in e for e in result.errors)

    @pytest.mark.parametrize("table", ['[{"data":1},{}]', "[]", "{broken", '[{"data":9}]', '[["Ref"]]'])
    def test_damaged_payload_is_an_error(self, olx_source_config, table):
        import asyncio as _a

        html = f'<script id="__NUXT_DATA__">{table}</script>'
        adapter = make_adapter(olx_source_config, lambda url: _resp(html))
        result = _a.run(adapter.fetch_raw_listings(max_pages=1))
        assert result.completed is False
        assert any("not recognised" in e for e in result.errors)


class TestUnreadablePages:
    @pytest.mark.asyncio
    async def test_challenge_page_is_reported_as_blocked(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda url: _resp("<html><title>Just a moment...</title></html>"),
        )
        result = await adapter.fetch_raw_listings()
        assert result.blocked is True
        assert result.completed is False
        assert result.pages_fetched == 1
        assert any("bot-check" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_page_without_payload_is_an_error(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp("<html></html>"))
        result = await adapter.fetch_raw_listings()
        assert result.blocked is False
        assert result.completed is False
        assert any("not recognised" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_payload_without_results_is_an_error(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda url: _resp("<script>window.__NUXT__={state:{}};</script>"),
        )
        result = await adapter.fetch_raw_listings()
        assert result.completed is False
        assert any("not recognised" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_missing_page_is_not_retried(self, olx_source_config):
        calls: list[str] = []

        def handler(url: str) -> httpx.Response:
            calls.append(url)
            return _resp("", status=404)

        adapter = make_adapter(olx_source_config, handler)
        result = await adapter.fetch_raw_listings(max_pages=1)
        assert len(calls) == 1
        assert result.completed is False


class TestConfiguredPoliteness:
    def test_retry_and_timeout_come_from_config(self, olx_source_config):
        from src.config import RetryConfig

        cfg = olx_source_config.model_copy(
            update={
                "retry": RetryConfig(max_retries=1, backoff_seconds=[2.0]),
                "request_timeout_seconds": 42.0,
            }
        )
        adapter = OlxAdapter(cfg)
        assert adapter._retry_budget() == 1
        assert adapter.backoff_delays == (2.0,)
        assert adapter.async_client.timeout.read == 42.0


class TestPaginationBehavior:
    @pytest.mark.asyncio
    async def test_stops_at_max_pages(self, olx_source_config):
        calls: list[str] = []

        def handler(url: str) -> httpx.Response:
            calls.append(url)
            return _resp(_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        result = await adapter.fetch_raw_listings(max_pages=1)
        assert len(calls) == 1
        assert result.pages_fetched == 1
        assert len(result.listings) == 5
        assert result.completed is True
        assert result.exhausted is False  # more pages may exist

    @pytest.mark.asyncio
    async def test_repeated_page_stops_and_is_reported(self, olx_source_config):
        """OLX answers an unknown page parameter with page 1 again."""
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        result = await adapter.fetch_raw_listings()  # config max_pages=3
        assert result.pages_fetched == 2
        assert len(result.listings) == 5  # nothing counted twice
        assert result.completed is False
        assert any("repeated" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_stops_at_last_page_of_catalogue(self, olx_source_config):
        html = _read("results_hoisted.html").replace("last_page:674", "last_page:1")
        adapter = make_adapter(olx_source_config, lambda url: _resp(html))
        result = await adapter.fetch_raw_listings()
        assert result.pages_fetched == 1
        assert result.completed is True
        assert result.exhausted is True

    @pytest.mark.asyncio
    async def test_stops_on_empty_page(self, olx_source_config):
        calls: list[str] = []

        def handler(url: str) -> httpx.Response:
            calls.append(url)
            if "page=2" in url:
                return _resp(_read("empty_page.html"))
            return _resp(_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        result = await adapter.fetch_raw_listings()
        assert len(calls) == 2          # stopped after empty page 2
        assert len(result.listings) == 5  # only page 1's listings
        assert result.completed is True   # natural end, not an error

    @pytest.mark.asyncio
    async def test_first_page_empty_returns_nothing(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("empty_page.html"))
        )
        result = await adapter.fetch_raw_listings()
        assert result.listings == []
        assert result.pages_fetched == 1


class TestPoliteness:
    @pytest.mark.asyncio
    async def test_block_signal_stops_pagination(self, olx_source_config):
        calls: list[str] = []

        def handler(url: str) -> httpx.Response:
            calls.append(url)
            if "page=2" in url:
                return _resp("", status=429, headers={"Retry-After": "60"})
            return _resp(_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler, backoff_delays=(0.0, 0.0, 0.0))
        result = await adapter.fetch_raw_listings()
        assert result.blocked is True
        assert result.completed is False
        assert any("blocked" in e for e in result.errors)
        # no further pages requested after the block
        assert not any("page=3" in c for c in calls)
        assert len(result.listings) == 5  # partial results preserved

    @pytest.mark.asyncio
    async def test_rate_limiter_paces_requests(self, olx_source_config):
        def handler(url: str) -> httpx.Response:
            if "page=" not in url:
                return _resp(_read("results_page1.html"))
            return _resp(_read("empty_page.html"))

        slept: list[float] = []
        adapter = make_adapter(
            olx_source_config,
            handler,
            min_interval_seconds=0.05,
            sleeper=slept.append,
        )
        await adapter.fetch_raw_listings()
        assert len(slept) >= 1  # second request was paced

    @pytest.mark.asyncio
    async def test_transport_errors_are_retried_then_recorded(self, olx_source_config):
        def handler(url: str) -> httpx.Response:
            raise httpx.ConnectError("connection reset")

        adapter = make_adapter(olx_source_config, handler, backoff_delays=(0.0, 0.0, 0.0))
        result = await adapter.fetch_raw_listings(max_pages=1)
        # retry_async semantics: initial attempt + max_retries backoff attempts
        assert len(adapter.requests) == 4          # 1 + 3 (config RetryConfig.max_retries)
        assert result.skipped_pages == 1
        assert result.completed is False
        assert any("fetch failed" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_uses_inherited_retry_get(self, olx_source_config, monkeypatch):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("empty_page.html"))
        )
        seen = {}
        original = adapter.retry_get

        async def spy(url, **kw):
            seen["url"] = url
            return await original(url, **kw)

        monkeypatch.setattr(adapter, "retry_get", spy)
        await adapter.fetch_raw_listings(max_pages=1)
        assert seen["url"].startswith("https://www.olx.ba/pretraga?category_id=39")


# --------------------------------------------------------------------------- #
# Reading the newest pages, then a rolling scan of the older ones
# --------------------------------------------------------------------------- #

NEWEST_AD = 1797000000  # unix time of the newest ad on the fake marketplace
PER_PAGE = 4


def market_page(ads: list[tuple[int, int]], page: int) -> str:
    """Page ``page`` of ``ads`` ((id, unix time), newest first) in OLX's older payload format."""
    last_page = max(1, -(-len(ads) // PER_PAGE))
    items = ",".join(
        f'{{id:{ad_id},title:"Laptop {ad_id}",price:2000,display_price:"2.000 KM",'
        f'date:{ts},visible:true,status:"active",listing_type:"sell"}}'
        for ad_id, ts in ads[(page - 1) * PER_PAGE: page * PER_PAGE]
    )
    meta = f"total:{len(ads)},last_page:{last_page},current_page:{page},per_page:{PER_PAGE}"
    return (
        "<script>window.__NUXT__=(function(a){return {state:{search:{results:["
        + items + "],meta:{" + meta + "}}}}}(0));</script>"
    )


class Market:
    """A marketplace of ``count`` ads ten minutes apart, newest first.

    Like OLX, it answers a page past ``serves_up_to`` with that last page.
    """

    def __init__(self, count: int = 40, *, block_page: int | None = None,
                 serves_up_to: int = 50):
        self.ads = [(1000 + k, NEWEST_AD - k * 600) for k in range(count)]
        self.block_page = block_page
        self.serves_up_to = serves_up_to
        self.pages: list[int] = []

    def __call__(self, url: str) -> httpx.Response:
        from urllib.parse import parse_qs, urlsplit

        page = int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])
        self.pages.append(page)
        if page == self.block_page:
            return _resp("", status=429, headers={"Retry-After": "60"})
        return _resp(market_page(self.ads, min(page, self.serves_up_to)))

    def ids(self, *pages: int) -> set[str]:
        return {
            str(ad_id)
            for page in pages
            for ad_id, _ in self.ads[(page - 1) * PER_PAGE: page * PER_PAGE]
        }

    def dates(self, *pages: int) -> dict[str, datetime]:
        """The ads of ``pages`` as stored by a run that read them as they are now."""
        return {
            str(ad_id): datetime.fromtimestamp(ts, tz=timezone.utc)
            for page in pages
            for ad_id, ts in self.ads[(page - 1) * PER_PAGE: page * PER_PAGE]
        }

    def posted(self, position: int) -> datetime:
        return datetime.fromtimestamp(self.ads[position][1], tz=timezone.utc)


def walker(config: SourceConfig, market: Market, *, max_pages: int = 3, older: int = 2):
    cfg = config.model_copy(update={"max_pages": max_pages, "older_pages_per_run": older})
    return make_adapter(cfg, market, backoff_delays=(0.0, 0.0, 0.0))


#: When the positions the tests start from were saved.
EARLIER = "2026-12-01T08:00:00+00:00"


def saved_at(adapter: OlxAdapter, next_page: int, prices=(None, None), city_ids=()) -> dict:
    """A scan position as an earlier run saved it."""
    search = urlencode(adapter._search_params(prices, city_ids))
    position = {"next_page": next_page, "started_at": EARLIER, "scanned_at": EARLIER, "pages": 12}
    return {"searches": {search: position}}


def next_pages(result) -> list[int]:
    """Where each search's scan continues, in the order of the searches."""
    return [position["next_page"] for position in result.resume["searches"].values()]


def started_over(result) -> bool:
    """Whether the run's (only) scan started over in it."""
    (position,) = result.resume["searches"].values()
    return position["started_at"] != EARLIER


class TestNewestThenOlderPages:
    @pytest.mark.asyncio
    async def test_stops_at_an_unchanged_stored_ad_and_continues_the_scan(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market)
        plan = FetchPlan(known_ads=market.dates(2, 3) | {"1003": market.posted(3)},
                         resume=saved_at(adapter, 6))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 6, 7]
        assert {r.listing_id for r in result.listings} == market.ids(1, 6, 7)
        assert next_pages(result) == [8]
        assert not started_over(result)
        assert result.completed is True
        assert result.exhausted is False

    @pytest.mark.asyncio
    async def test_a_renewed_ad_does_not_stop_the_run(self, olx_source_config):
        # Renewing moved stored ad 1003 up to the end of page 1; page 2 is unread.
        market = Market()
        adapter = walker(olx_source_config, market)
        before = market.posted(3) - timedelta(days=5)
        plan = FetchPlan(known_ads=market.dates(3, 4) | {"1003": before},
                         resume=saved_at(adapter, 6))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 2, 3, 6, 7]  # page 3 ends with an unchanged ad
        assert next_pages(result) == [8]

    @pytest.mark.asyncio
    async def test_only_renewed_ads_on_the_newest_pages(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market, max_pages=2)
        renewed = {ad: at - timedelta(days=5) for ad, at in market.dates(1, 2).items()}
        plan = FetchPlan(known_ads=renewed, resume=saved_at(adapter, 7))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 2, 3, 4]  # the unread ads continue right after them
        assert next_pages(result) == [5]
        assert started_over(result)

    @pytest.mark.asyncio
    async def test_unread_ads_right_after_the_newest_pages_come_first(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market, max_pages=2)
        result = await adapter.fetch_raw_listings(
            plan=FetchPlan(resume=saved_at(adapter, 7))  # nothing stored yet
        )
        assert market.pages == [1, 2, 3, 4]
        assert next_pages(result) == [5]

    @pytest.mark.asyncio
    async def test_position_of_another_search_is_ignored(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market)
        plan = FetchPlan(
            price_ranges=((None, 2500),),
            known_ads=market.dates(1),
            resume=saved_at(adapter, 6),  # saved before the budget narrowed the search
        )
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 2, 3]
        assert next_pages(result) == [4]

    @pytest.mark.asyncio
    async def test_a_position_saved_by_an_earlier_version_still_counts(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market)
        search = urlencode(adapter._search_params())
        plan = FetchPlan(known_ads=market.dates(1), resume={"search": search, "next_page": 6})
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 6, 7]
        assert next_pages(result) == [8]
        assert "started_at" not in result.resume["searches"][search]  # nobody noted it

    @pytest.mark.asyncio
    async def test_position_past_the_last_page_starts_over(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market)
        plan = FetchPlan(known_ads=market.dates(1), resume=saved_at(adapter, 15))
        await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_scan_starts_over_after_the_last_page(self, olx_source_config):
        market = Market()  # 10 pages
        adapter = walker(olx_source_config, market, older=3)
        plan = FetchPlan(known_ads=market.dates(1), resume=saved_at(adapter, 9))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 9, 10]
        assert next_pages(result) == [2]
        assert started_over(result)
        (position,) = result.resume["searches"].values()
        assert position["pages"] == 10

    @pytest.mark.asyncio
    async def test_scan_starts_over_after_the_last_page_olx_serves(self, olx_source_config):
        market = Market(serves_up_to=6)  # 10 pages exist, OLX shows 6
        adapter = walker(olx_source_config, market, older=3)
        plan = FetchPlan(known_ads=market.dates(1), resume=saved_at(adapter, 6))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 6, 7]
        assert {r.listing_id for r in result.listings} == market.ids(1, 6)
        assert next_pages(result) == [2]
        assert result.resume["searches"].popitem()[1]["pages"] == 6
        assert result.completed is True
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_ignored_page_parameter_is_still_an_error(self, olx_source_config):
        market = Market(serves_up_to=1)  # every page request answered with page 1
        adapter = walker(olx_source_config, market)
        result = await adapter.fetch_raw_listings(plan=FetchPlan())
        assert market.pages == [1, 2]
        assert result.completed is False
        assert any("repeated" in e for e in result.errors)

    @pytest.mark.asyncio
    async def test_scan_starts_over_at_ads_too_old_for_every_profile(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market, older=3)
        plan = FetchPlan(
            known_ads=market.dates(1),
            posted_after=market.posted(18),  # page 5 ends with older ads
            resume=saved_at(adapter, 4),
        )
        result = await adapter.fetch_raw_listings(plan=plan)
        assert market.pages == [1, 4, 5]
        assert next_pages(result) == [2]
        assert result.resume["searches"].popitem()[1]["pages"] == 5

    @pytest.mark.asyncio
    async def test_newest_page_already_too_old_needs_no_scan(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market)
        result = await adapter.fetch_raw_listings(
            plan=FetchPlan(posted_after=market.posted(2), resume=saved_at(adapter, 6))
        )
        assert market.pages == [1]
        assert next_pages(result) == [2]

    @pytest.mark.asyncio
    async def test_block_in_the_scan_keeps_its_place(self, olx_source_config):
        market = Market(block_page=7)
        adapter = walker(olx_source_config, market)
        plan = FetchPlan(known_ads=market.dates(1), resume=saved_at(adapter, 6))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert result.blocked is True
        assert 8 not in market.pages
        assert next_pages(result) == [7]
        assert {r.listing_id for r in result.listings} == market.ids(1, 6)

    @pytest.mark.asyncio
    async def test_block_on_the_newest_pages_leaves_the_position_alone(self, olx_source_config):
        market = Market(block_page=1)
        adapter = walker(olx_source_config, market)
        result = await adapter.fetch_raw_listings(plan=FetchPlan(resume=saved_at(adapter, 6)))
        assert result.blocked is True
        assert result.resume is None

    @pytest.mark.asyncio
    async def test_no_older_pages_when_the_scan_is_off(self, olx_source_config):
        market = Market()
        adapter = walker(olx_source_config, market, older=0)
        result = await adapter.fetch_raw_listings(plan=FetchPlan(known_ads=market.dates(1)))
        assert market.pages == [1]
        assert result.resume is None

    @pytest.mark.asyncio
    async def test_reading_every_page_is_the_whole_catalogue(self, olx_source_config):
        market = Market(count=8)  # 2 pages
        result = await walker(olx_source_config, market).fetch_raw_listings(plan=FetchPlan())
        assert market.pages == [1, 2]
        assert result.exhausted is True

    @pytest.mark.asyncio
    async def test_budget_narrowed_search_is_never_the_whole_catalogue(self, olx_source_config):
        market = Market(count=8)
        result = await walker(olx_source_config, market).fetch_raw_listings(
            plan=FetchPlan(price_ranges=((1500, 2500),))
        )
        assert market.pages == [1, 2]
        assert result.completed is True
        assert result.exhausted is False


class TestSeparateBudgets:
    """Budgets with a gap between them have a search each."""

    BUDGETS = ((None, 400), (1500, 2500))

    def markets(self, *counts: int, **kwargs):
        """One market for each budget; the ads of the second have ids of their own."""
        cheap, dear = (Market(count, **kwargs) for count in counts or (40, 24))
        dear.ads = [(ad_id + 1000, ts) for ad_id, ts in dear.ads]

        def answer(url: str) -> httpx.Response:
            return (cheap if "price_to=400" in url else dear)(url)

        return cheap, dear, answer

    def plan(self, cheap, dear, resume=None, **kwargs) -> FetchPlan:
        known = {**cheap.dates(1), **dear.dates(1)}
        return FetchPlan(**{"price_ranges": self.BUDGETS, "known_ads": known, "resume": resume, **kwargs})

    @pytest.mark.asyncio
    async def test_newest_pages_of_each_and_older_pages_of_one_in_turn(self, olx_source_config):
        cheap, dear, answer = self.markets()
        adapter = walker(olx_source_config, answer)
        resume, turns = None, []
        for _ in range(4):
            cheap.pages.clear(), dear.pages.clear()
            result = await adapter.fetch_raw_listings(plan=self.plan(cheap, dear, resume))
            resume = result.resume
            turns.append((list(cheap.pages), list(dear.pages)))
        assert turns == [
            ([1, 2, 3], [1]), ([1], [1, 2, 3]), ([1, 4, 5], [1]), ([1], [1, 4, 5]),
        ]
        assert next_pages(result) == [6, 6]
        assert result.exhausted is False

    @pytest.mark.asyncio
    async def test_ads_of_both_come_back(self, olx_source_config):
        cheap, dear, answer = self.markets()
        result = await walker(olx_source_config, answer).fetch_raw_listings(plan=self.plan(cheap, dear))
        assert {r.listing_id for r in result.listings} == cheap.ids(1, 2, 3) | dear.ids(1)
        assert [
            (p["price_min"], p["price_max"], p["places"]) for p in result.resume["searches"].values()
        ] == [(None, 400, False), (1500, 2500, False)]

    @pytest.mark.asyncio
    async def test_unread_new_ads_wait_for_their_searchs_turn(self, olx_source_config):
        cheap, dear, answer = self.markets()
        adapter = walker(olx_source_config, answer, max_pages=2)
        saved = {
            **saved_at(adapter, 5, (None, 400))["searches"],
            **saved_at(adapter, 6, (1500, 2500))["searches"],
        }
        # Neither budget's newest pages reach an ad stored earlier.
        plan = self.plan(cheap, dear, {"searches": saved}, known_ads={})
        result = await adapter.fetch_raw_listings(plan=plan)
        assert (cheap.pages, dear.pages) == ([1, 2, 3, 4], [1, 2])
        assert next_pages(result) == [5, 3]  # the dear ones continue at page 3 next time

    @pytest.mark.asyncio
    async def test_a_block_ends_all_searches(self, olx_source_config):
        cheap, dear, answer = self.markets(40, 24, block_page=1)
        adapter = walker(olx_source_config, answer)
        plan = self.plan(cheap, dear, saved_at(adapter, 5, (None, 400)))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert (len(cheap.pages), dear.pages) == (1, [])
        assert (result.blocked, result.resume) == (True, None)

    @pytest.mark.asyncio
    async def test_one_search_where_prices_cannot_be_asked_for(self, olx_source_config):
        market = Market()
        cfg = olx_source_config.model_copy(update={"currency": "EUR"})
        plan = FetchPlan(price_ranges=self.BUDGETS, known_ads=market.dates(1))
        await walker(cfg, market).fetch_raw_listings(plan=plan)
        assert market.pages == [1, 2, 3]


class TestScanLimitedToPlaces:
    """In strict location mode the scan of older pages asks OLX for the user's
    places only; the newest pages stay country-wide."""

    #: The country's ads, and those of the places: every fourth one.
    PLACES = frozenset({37, 95})

    def markets(self, count: int = 40, local: int | None = None):
        country, places = Market(count), Market(0)
        places.ads = country.ads[::4] if local is None else country.ads[:local]
        asked: list[str | None] = []

        def answer(url: str) -> httpx.Response:
            from urllib.parse import parse_qs, urlsplit

            cities = parse_qs(urlsplit(url).query).get("cities", [None])[0]
            asked.append(cities)
            return (country if cities is None else places)(url)

        return country, places, asked, answer

    @staticmethod
    def at(adapter: OlxAdapter, plan: FetchPlan, next_page: int) -> dict:
        return saved_at(adapter, next_page, plan.price_ranges[0], plan.city_ids)

    @pytest.mark.asyncio
    async def test_only_the_scan_asks_for_the_places(self, olx_source_config):
        country, places, asked, answer = self.markets()
        adapter = walker(olx_source_config, answer)
        plan = FetchPlan(price_ranges=((None, 2500),), city_ids=self.PLACES, known_ads=country.dates(1))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert (country.pages, places.pages) == ([1], [1, 2])
        assert asked == [None, "37,95", "37,95"]
        # An ad on both the newest page and the places' pages comes back once.
        ids = [r.listing_id for r in result.listings]
        assert len(ids) == len(set(ids)) and set(ids) == country.ids(1) | places.ids(1, 2)
        assert next_pages(result) == [3]
        (position,) = result.resume["searches"].values()
        assert (position["price_min"], position["price_max"], position["places"]) == (None, 2500, True)
        assert (result.completed, result.exhausted) == (True, False)

    @pytest.mark.asyncio
    async def test_scan_continues_and_starts_over_at_page_one(self, olx_source_config):
        # Nothing else reads the places' first page, so the scan has to.
        country, places, _, answer = self.markets()  # the places have 3 pages
        adapter = walker(olx_source_config, answer)
        plan = FetchPlan(city_ids=self.PLACES, known_ads=country.dates(1))
        plan = replace(plan, resume=self.at(adapter, plan, 3))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert (country.pages, places.pages) == ([1], [3])
        assert next_pages(result) == [1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved_for", [frozenset(), frozenset({42})])
    async def test_position_of_other_places_is_ignored(self, olx_source_config, saved_for):
        country, places, _, answer = self.markets()
        adapter = walker(olx_source_config, answer)
        plan = FetchPlan(city_ids=self.PLACES, known_ads=country.dates(1),
                         resume=saved_at(adapter, 3, city_ids=saved_for))
        await adapter.fetch_raw_listings(plan=plan)
        assert places.pages == [1, 2]

    @pytest.mark.asyncio
    async def test_scan_starts_at_the_top_when_new_ads_were_left_unread(self, olx_source_config):
        country, places, _, answer = self.markets()
        adapter = walker(olx_source_config, answer, max_pages=2)
        plan = FetchPlan(city_ids=self.PLACES)  # nothing stored yet
        plan = replace(plan, resume=self.at(adapter, plan, 3))
        await adapter.fetch_raw_listings(plan=plan)
        assert (country.pages, places.pages) == ([1, 2], [1, 2])

    @pytest.mark.asyncio
    async def test_places_whose_ads_were_all_on_the_newest_pages(self, olx_source_config):
        country, places, _, answer = self.markets(local=10)  # the ten newest are all theirs
        adapter = walker(olx_source_config, answer, older=3)
        result = await adapter.fetch_raw_listings(plan=FetchPlan(city_ids=self.PLACES))
        assert (country.pages, places.pages) == ([1, 2, 3], [1, 2, 3])
        assert {r.listing_id for r in result.listings} == country.ids(1, 2, 3)
        assert (result.completed, result.errors) == (True, [])

    @pytest.mark.asyncio
    async def test_places_with_no_laptops_for_sale(self, olx_source_config):
        country, places, _, answer = self.markets(local=0)
        adapter = walker(olx_source_config, answer)
        plan = FetchPlan(city_ids=self.PLACES, known_ads=country.dates(1))
        result = await adapter.fetch_raw_listings(plan=plan)
        assert places.pages == [1]
        assert {r.listing_id for r in result.listings} == country.ids(1)
        assert next_pages(result) == [1]
        assert (result.completed, result.errors) == (True, [])
