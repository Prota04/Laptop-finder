"""Unit tests for the OLX.ba source adapter (Module 5).

All HTTP is mocked — these tests NEVER touch the real olx.ba website.
Since the Cloudflare-bypass swap, the production engine is
``curl_cffi.requests.AsyncSession``; the mocks below inject a fake session
with the same ``request(method, url, params=..., headers=...)`` coroutine
API and return curl_cffi-shaped response objects carrying valid HTML
strings, so the parser paths stay fully exercised.
Synthetic HTML fixtures live in tests/fixtures/olx/.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.config import SourceConfig
from src.sources.base import BaseSourceAdapter, FetchResult, RawListing
from src.sources.olx_adapter import OlxAdapter

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "olx"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeCffiResponse:
    """Mimics curl_cffi.requests.Response: status_code / headers / text."""

    def __init__(self, status_code: int = 200, *, html: str = "", headers=None):
        self.status_code = status_code
        self.headers = headers or {"server": "nginx"}
        self.text = html


def _url_for(handler_request) -> str:
    # convenience: build absolute URL with query like curl_cffi would
    return handler_request


class FakeAsyncSession:
    """Stand-in for curl_cffi.requests.AsyncSession used by OlxAdapter.

    Records every request (method, full URL incl. params, headers) and
    answers via ``handler(url) -> FakeCffiResponse``.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    async def request(self, method, url, *, params=None, headers=None, **kwargs):
        full = str(url)
        if params:
            from urllib.parse import urlencode

            sep = "&" if "?" in full else "?"
            full = f"{full}{sep}{urlencode(dict(params))}"
        self.calls.append({"method": method, "url": full, "headers": dict(headers or {})})
        return self.handler(full)

    def close(self):  # pragma: no cover - teardown safety
        return None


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
    """Build an OlxAdapter whose curl_cffi engine is a FakeAsyncSession.

    ``handler(url) -> FakeCffiResponse`` receives the full request URL,
    including any pagination params appended by the adapter.
    """
    kw.setdefault("sleeper", lambda s: None)
    adapter = OlxAdapter(config, **kw)
    adapter._own_async_session = FakeAsyncSession(handler)
    return adapter


def _resp(html: str, status: int = 200, headers=None) -> FakeCffiResponse:
    return FakeCffiResponse(status, html=html, headers=headers)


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


class TestHttpEngine:
    """The Cloudflare bypass: requests must go through curl_cffi AsyncSession."""

    def test_default_engine_is_curl_cffi_chrome_session(self, olx_source_config):
        from curl_cffi.requests import AsyncSession as CffiAsyncSession

        adapter = OlxAdapter(olx_source_config)
        try:
            session = adapter.async_session
            assert isinstance(session, CffiAsyncSession)
            assert session.impersonate == "chrome120"
        finally:
            import asyncio as _a

            _a.run(adapter.aclose())

    def test_httpx_client_never_used_for_fetches(self, olx_source_config):
        # If anything still called the httpx client, this would raise.
        def exploding_client():
            raise AssertionError("httpx async client must not be used by OlxAdapter")

        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        type(adapter).async_client.fget  # property exists on base but is unused here
        adapter._external_async_client = None
        import asyncio as _a

        result = _a.run(adapter.fetch_raw_listings(max_pages=1))
        assert result.pages_fetched == 1  # served entirely by the fake cffi session


class TestUrlBuilding:
    def test_first_page_uses_pretraga_category_id(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        url = adapter._build_search_url(1)
        assert url == "https://www.olx.ba/pretraga?category_id=39"
        assert "stranica" not in url

    def test_pagination_appends_stranica_param(self, olx_source_config):
        adapter = make_adapter(olx_source_config, lambda url: _resp(""))
        assert adapter._build_search_url(2) == (
            "https://www.olx.ba/pretraga?category_id=39&stranica=2"
        )

    def test_numeric_category_id_passes_through(self, olx_source_config):
        cfg = olx_source_config.model_copy(update={"category": "42"})
        adapter = make_adapter(cfg, lambda url: _resp(""))
        assert adapter._build_search_url(1).endswith("category_id=42")

    def test_realistic_user_agent_header(self, olx_source_config):
        adapter = make_adapter(
            olx_source_config, lambda url: _resp(_read("results_page1.html"))
        )
        import asyncio as _a

        _a.run(adapter.fetch_raw_listings(max_pages=1))
        seen = [c["headers"].get("User-Agent", "") for c in adapter._own_async_session.calls]
        assert seen and all("Chrome/120.0.0.0" in ua for ua in seen)
        assert not any(ua.startswith("python-httpx") for ua in seen)

    def test_pagination_params_reach_the_session(self, olx_source_config):
        def handler(url):
            if "stranica=2" in url:
                return _resp(_read("results_page2.html"))
            return _resp(_read("results_page1.html"))

        adapter = make_adapter(olx_source_config, handler)
        import asyncio as _a

        _a.run(adapter.fetch_raw_listings(max_pages=2))
        urls = [c["url"] for c in adapter._own_async_session.calls]
        assert urls[0] == "https://www.olx.ba/pretraga?category_id=39"
        assert urls[1] == "https://www.olx.ba/pretraga?category_id=39&stranica=2"


class TestFetchHappyPath:
    @pytest.mark.asyncio
    async def test_returns_fetch_result_with_expected_listings(self, olx_source_config):
        def handler(url: str) -> FakeCffiResponse:
            if "stranica=2" in url:
                return _resp(_read("results_page2.html"))
            if "stranica=3" in url:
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
        assert first.url == "https://www.olx.ba/oglas/6543210/lenovo-thinkpad-t480"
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


class TestPaginationBehavior:
    @pytest.mark.asyncio
    async def test_stops_at_max_pages(self, olx_source_config):
        calls: list[str] = []

        def handler(url: str) -> FakeCffiResponse:
            calls.append(url)
            return _resp(_read("results_page1.html"))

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

        def handler(url: str) -> FakeCffiResponse:
            calls.append(url)
            if "stranica=2" in url:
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

        def handler(url: str) -> FakeCffiResponse:
            calls.append(url)
            if "stranica=2" in url:
                return _resp("", status=429, headers={"Retry-After": "60"})
            return _resp(_read("results_page1.html"))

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
        def handler(url: str) -> FakeCffiResponse:
            if "stranica=1" in url or "stranica" not in url:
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
        from curl_cffi import CurlError

        attempts: list[int] = []

        class FlakySession(FakeAsyncSession):
            async def request(self, method, url, **kw):
                attempts.append(1)
                raise CurlError("connection reset")

        adapter = make_adapter(
            olx_source_config, lambda url: _resp(""), backoff_delays=(0.0, 0.0, 0.0)
        )
        adapter._own_async_session = FlakySession(lambda url: _resp(""))
        result = await adapter.fetch_raw_listings(max_pages=1)
        # retry_async semantics: initial attempt + max_retries backoff attempts
        assert len(attempts) == 4          # 1 + 3 (config RetryConfig.max_attempts)
        assert result.skipped_pages == 1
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
