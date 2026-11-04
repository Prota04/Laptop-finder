"""Unit tests for the OLX.ba source adapter (Module 5).

All HTTP is mocked via httpx.MockTransport — these tests NEVER touch the real
olx.ba website. Synthetic HTML fixtures live in tests/fixtures/olx/.
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from src.config import SourceConfig
from src.sources.base import BaseSourceAdapter, FetchResult, RawListing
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
    """Build an OlxAdapter whose async client is a MockTransport."""
    transport = httpx.MockTransport(handler)
    # follow_redirects=True mirrors production: www.olx.ba 301-redirects to olx.ba
    async_client = httpx.AsyncClient(transport=transport, follow_redirects=True)
    kw.setdefault("sleeper", lambda s: None)
    return OlxAdapter(config, async_client=async_client, **kw)


PAGE1_IDS = {"6543210", "6543211", "6543212", "6543213", "6543214"}


class TestIdentity:
    def test_source_name_from_config(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda req: httpx.Response(200, html="<html></html>"))
        assert adapter.get_source_name() == "olx_ba"

    def test_is_base_adapter(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda req: httpx.Response(200, html=""))
        assert isinstance(adapter, BaseSourceAdapter)

    def test_rejects_wrong_adapter_type(self, olx_source_config):
        with pytest.raises(ValueError):
            OlxAdapter(olx_source_config.model_copy(update={"adapter_type": "ebay"}))


class TestUrlBuilding:
    def test_first_page_uses_pretraga_category_id(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda req: httpx.Response(200, html=""))
        url = adapter._build_search_url(1)
        assert url == "https://www.olx.ba/pretraga?category_id=39"
        assert "stranica" not in url

    def test_pagination_appends_stranica_param(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda req: httpx.Response(200, html=""))
        assert adapter._build_search_url(2) == (
            "https://www.olx.ba/pretraga?category_id=39&stranica=2"
        )

    def test_numeric_category_id_passes_through(self, olx_source_config):
        cfg = olx_source_config.model_copy(update={"category": "42"})
        adapter = make_adapter(cfg, lambda req: httpx.Response(200, html=""))
        assert adapter._build_search_url(1).endswith("category_id=42")

    def test_realistic_user_agent_header(self, olx_source_config):
        seen: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen.append(req.headers.get("user-agent", ""))
            return httpx.Response(200, html=_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        import asyncio as _a

        _a.run(adapter.fetch_raw_listings(max_pages=1))
        assert seen and all("Chrome/120.0.0.0" in ua for ua in seen)
        assert not any(ua.startswith("python-httpx") for ua in seen)


class TestFetchHappyPath:
    @pytest.mark.asyncio
    async def test_returns_fetch_result_with_expected_listings(self, olx_source_config):
        def handler(req: httpx.Request) -> httpx.Response:
            if "stranica=2" in str(req.url):
                return httpx.Response(200, html=_read("results_page2.html"))
            if "stranica=3" in str(req.url):
                return httpx.Response(200, html=_read("empty_page.html"))
            return httpx.Response(200, html=_read("results_page1.html"))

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
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("results_page1.html")),
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        first = result.listings[0]
        assert isinstance(first, RawListing)
        assert first.listing_id == "6543210"
        assert "Lenovo ThinkPad T480" in (first.title or "")
        assert first.url == "https://www.olx.ba/detail/6543210-lenovo-thinkpad-t480-i5-8th-gen"
        assert first.source == "olx_ba"
        assert first.currency_hint == "BAM"
        assert first.fields["price_text"] == "900 KM"
        assert first.fields["price_value"] == 900.0
        assert first.fields["location"] == "Sarajevo"
        assert first.fields["posted_text"] == "Danas u 14:32"
        assert first.fields["images_count"] == 2
        assert first.fields["raw_attributes"] == {"RAM": "8GB"}


class TestEdgeCases:
    @pytest.mark.asyncio
    async def test_sponsored_flagged(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("results_page1.html")),
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        assert by_id["6543212"].fields["is_sponsored"] is True
        assert by_id["6543210"].fields["is_sponsored"] is False

    @pytest.mark.asyncio
    async def test_po_dogovoru_price_safe(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("results_page1.html")),
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        negotiable = by_id["6543211"]
        assert negotiable.fields["price_text"] == "Po dogovoru"
        assert negotiable.fields["price_value"] is None
        assert "price_suspicious" not in negotiable.fields

    @pytest.mark.asyncio
    async def test_gratis_price_marked_suspicious(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("results_page1.html")),
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        gratis = by_id["6543213"]
        assert gratis.fields["price_text"] == "Gratis"
        assert gratis.fields["price_value"] is None
        assert gratis.fields.get("price_suspicious") is True

    @pytest.mark.asyncio
    async def test_missing_price_and_location_graceful(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("results_page1.html")),
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        noprice = by_id["6543214"]
        assert noprice.fields["price_text"] is None
        assert noprice.fields["price_value"] is None
        assert noprice.fields["images_count"] is None  # missing image count ok
        sponsored_noloc = by_id["6543212"]
        assert sponsored_noloc.fields["location"] is None  # missing location ok

    @pytest.mark.asyncio
    async def test_thousands_separator_parsed(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("results_page1.html")),
        )
        result = await adapter.fetch_raw_listings(max_pages=1)
        by_id = {r.listing_id: r for r in result.listings}
        assert by_id["6543212"].fields["price_value"] == 1250.0


class TestPaginationBehavior:
    @pytest.mark.asyncio
    async def test_stops_at_max_pages(self, olx_source_config):
        calls: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append(str(req.url))
            return httpx.Response(200, html=_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        result = await adapter.fetch_raw_listings()  # config max_pages=3
        assert len(calls) == 3
        assert result.pages_fetched == 3
        assert len(result.listings) == 15  # 5 per page × 3, dedup keeps cross-page dupes out? see below
        # same ids repeat across pages → dedup within one page only; batch may repeat
        assert result.completed is True

    @pytest.mark.asyncio
    async def test_stops_on_empty_page(self, olx_source_config):
        calls: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append(str(req.url))
            if "stranica=2" in str(req.url):
                return httpx.Response(200, html=_read("empty_page.html"))
            return httpx.Response(200, html=_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        result = await adapter.fetch_raw_listings()
        assert len(calls) == 2          # stopped after empty page 2
        assert len(result.listings) == 5  # only page 1's listings
        assert result.completed is True   # natural end, not an error

    @pytest.mark.asyncio
    async def test_first_page_empty_returns_nothing(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("empty_page.html")),
        )
        result = await adapter.fetch_raw_listings()
        assert result.listings == []
        assert result.pages_fetched == 1


class TestPoliteness:
    @pytest.mark.asyncio
    async def test_block_signal_stops_pagination(self, olx_source_config):
        calls: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append(str(req.url))
            if "stranica=2" in str(req.url):
                return httpx.Response(429, headers={"Retry-After": "60"})
            return httpx.Response(200, html=_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler, backoff_delays=(0.0, 0.0, 0.0))
        result = await adapter.fetch_raw_listings()
        assert result.blocked is True
        assert result.completed is False
        assert any("blocked" in e for e in result.errors)
        # no further pages requested after the block
        assert not any("stranica=3" in c for c in calls)
        assert len(result.listings) == 5  # partial results preserved

    @pytest.mark.asyncio
    async def test_rate_limiter_paces_requests(self, olx_source_config):
        timestamps: list[float] = []

        def handler(req: httpx.Request) -> httpx.Response:
            timestamps.append(time.monotonic())
            if "stranica=1" in str(req.url) or "stranica" not in str(req.url):
                return httpx.Response(200, html=_read("results_page1.html"))
            return httpx.Response(200, html=_read("empty_page.html"))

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
    async def test_uses_inherited_retry_get(self, olx_source_config, monkeypatch):
        adapter = make_adapter(
            olx_source_config,
            lambda req: httpx.Response(200, html=_read("empty_page.html")),
        )
        seen = {}
        original = adapter.retry_get

        async def spy(url, **kw):
            seen["url"] = url
            return await original(url, **kw)

        monkeypatch.setattr(adapter, "retry_get", spy)
        await adapter.fetch_raw_listings(max_pages=1)
        assert seen["url"].startswith("https://www.olx.ba/pretraga?category_id=39")
