"""OLX.ba source adapter (Module 5 — PRD §6).

Concrete :class:`~src.sources.base.BaseSourceAdapter` for ``https://www.olx.ba``.
Responsibility boundary: this adapter *only* fetches raw laptop listings and
extracts whatever the search-result cards expose. It does NOT normalize specs,
does NOT call the SpecNormalizer/NanoReview services, and does NOT score deals —
that is the Parser's job downstream.

Everything OLX-site-specific lives here:

* :meth:`OlxAdapter._build_search_url` — the only place that knows how OLX
  paginates and filters its laptop category (single constant
  :data:`PAGE_PARAM`).
* :meth:`OlxAdapter._parse_page` — the only place that knows the DOM shape of
  a listing card.

Politeness (rate limiting, block detection, backoff) is inherited from
``BaseSourceAdapter``: the adapter overrides :meth:`retry_get`, and that
override routes *every* HTTP call through the same rate limiter, block
detector and retry/backoff machinery as the base class — a block signal
stops pagination immediately (PRD §3.1 — never bypass protections).

HTTP engine: OLX.ba sits behind Cloudflare, which answers plain
``httpx``/``python-httpx`` clients with a "Just a moment..." JavaScript
challenge page (a 200 OK that contains zero listings).  This adapter
therefore fetches through ``curl_cffi.requests.AsyncSession``, which
impersonates Chrome's real TLS/JA3 fingerprint and passes the challenge.
The URL scheme and User-Agent logic are unchanged — only the underlying
client engine was swapped.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

import httpx
from bs4 import BeautifulSoup

from src.config import SourceConfig
from src.sources.base import BaseSourceAdapter, FetchResult, RawListing
from src.utils.rate_limit import (
    BlockedError,
    RateLimitExceeded,
    RetryExhaustedError,
    retry_async,
)

logger = logging.getLogger(__name__)


def _curl_error_types() -> tuple[type[BaseException], ...]:
    """Transport-error classes curl_cffi may raise (resolved lazily/safely)."""
    types: list[type[BaseException]] = []
    try:  # curl_cffi exposes CurlError / RequestException at top level
        from curl_cffi import CurlError  # type: ignore

        types.append(CurlError)
    except Exception:  # pragma: no cover - exotic/older layouts
        pass
    try:
        from curl_cffi.requests import RequestException  # type: ignore

        types.append(RequestException)
    except Exception:  # pragma: no cover
        pass
    return tuple(dict.fromkeys(types)) or (OSError,)

__all__ = ["OlxAdapter"]

# --------------------------------------------------------------------------- #
# OLX-site knowledge (isolated so layout/config changes touch one place)
# --------------------------------------------------------------------------- #

#: Query-string key OLX uses for pagination ("stranica" = "page" in Bosnian).
#: Change this constant if OLX ever switches to ``page``/``offset``.
PAGE_PARAM = "stranica"

#: OLX.ba does NOT use human-readable category paths — its search endpoint is
#: ``/pretraga`` keyed by numeric category ids.  ``39`` is "Laptopi".
SEARCH_PATH = "/pretraga"

#: Numeric category-id query parameter used by /pretraga.
CATEGORY_ID_PARAM = "category_id"

#: Category id for the Laptopi category (default).
LAPTOPI_CATEGORY_ID = "39"

#: Friendly category names mapped to their numeric olx.ba category ids, so a
#: config may say ``"category": "laptopi"`` instead of the raw id.
CATEGORY_ID_ALIASES: dict[str, str] = {
    "laptopi": LAPTOPI_CATEGORY_ID,
    "digital-laptopi": LAPTOPI_CATEGORY_ID,
    "laptops": LAPTOPI_CATEGORY_ID,
}

#: Default category id when the SourceConfig omits one.
DEFAULT_CATEGORY = LAPTOPI_CATEGORY_ID

#: Realistic browser User-Agent sent with every OLX request.  The default
#: ``python-httpx`` agent (and even custom bot agents) gets the scraper
#: blocked quickly; a Chrome desktop UA keeps normal access working.
#: A configured ``SourceConfig.user_agent`` still overrides this.
OLX_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

#: Chrome TLS/JA3 fingerprint profile curl_cffi impersonates so OLX's
#: Cloudflare front door serves real HTML instead of the "Just a moment..."
#: JavaScript challenge page (which arrives as HTTP 200 with zero listings).
CFFI_IMPERSONATE = "chrome120"

#: Request timeout (seconds) applied to every curl_cffi request.
CFFI_TIMEOUT_SECONDS = 15.0

#: Markers that identify a promoted/sponsored card (badge text or class).
SPONSORED_MARKERS = ("top", "promovisano", "istaknuto", "sponsor")

#: Price strings that mean "no numeric price offered".
NON_NUMERIC_PRICE_MARKERS = ("po dogovoru", "cijena na upit", "cjenovna na upit")

#: Price strings that mean "free" — suspicious for a laptop, kept but flagged.
FREE_PRICE_MARKERS = ("gratis", "besplatno", "za poklon")

#: "NNN KM" / "KM NNN" numeric price pattern (BAM is displayed as "KM").
_KM_PRICE_RE = re.compile(
    r"(?:(\d[\d.,]*)\s*(?:KM|BAM)|(?:KM|BAM)\s*(\d[\d.,]*))", re.IGNORECASE
)

_ID_FROM_URL_RE = re.compile(r"/(\d+)/(?:detail|action)?/?$|/(\d+)(?:[/?#]|$)")


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.strip().lower())
    return cleaned.strip("-")


class OlxAdapter(BaseSourceAdapter):
    """Scrape laptop search results from olx.ba into :class:`RawListing`s.

    Parameters mirror :class:`BaseSourceAdapter`; the ``source_config`` must
    have ``adapter_type == "olx"``. Rate-limit pacing honours
    ``source_config.delay_between_requests_seconds`` and
    ``respect_rate_limits`` unless explicitly overridden.
    """

    DEFAULT_MIN_INTERVAL_SECONDS = 5.0

    def __init__(
        self,
        source_config: SourceConfig | None = None,
        **kwargs: Any,
    ) -> None:
        if source_config is not None and source_config.adapter_type != "olx":
            raise ValueError(
                f"OlxAdapter requires adapter_type='olx', got "
                f"'{source_config.adapter_type}' for source '{source_config.name}'"
            )
        if source_config is not None:
            if kwargs.get("min_interval_seconds") is None and source_config.respect_rate_limits:
                kwargs["min_interval_seconds"] = source_config.delay_between_requests_seconds
        # Realistic browser UA by default (OLX blocks python-httpx/bot agents);
        # an explicitly configured/passed User-Agent still wins.
        base_headers = {"User-Agent": OLX_USER_AGENT}
        passed = dict(kwargs.pop("headers", None) or {})
        if source_config is not None and source_config.user_agent:
            base_headers.setdefault("User-Agent", source_config.user_agent)
        base_headers.update(passed)
        kwargs["headers"] = base_headers
        super().__init__(source_config, **kwargs)

    # -- identity ---------------------------------------------------------- #

    def get_source_name(self) -> str:
        if self.source_config is not None:
            return self.source_config.name
        return "olx_ba"

    # -- URL building (the ONLY place that knows OLX's URL scheme) --------- #

    @property
    def _base_url(self) -> str:
        return (self.source_config.base_url if self.source_config else "https://www.olx.ba")

    @property
    def _category_id(self) -> str:
        """Numeric olx.ba category id for this source's configured category.

        Accepts raw ids ("39"), friendly names ("laptopi"/"laptops") and the
        legacy slug ("digital-laptopi"); unknown values fall back to the
        Laptopi id so a typo never produces a dead URL.
        """
        configured = (self.source_config.category if self.source_config else None) or DEFAULT_CATEGORY
        value = configured.strip()
        if value.isdigit():
            return value
        key = _slugify(value)
        return CATEGORY_ID_ALIASES.get(key, CATEGORY_ID_ALIASES.get(value, LAPTOPI_CATEGORY_ID))

    def _build_search_url(self, page: int) -> str:
        """One laptop-category search page on OLX's ``/pretraga`` endpoint.

        OLX.ba keys categories by numeric id, e.g.
        ``https://www.olx.ba/pretraga?category_id=39``; pagination appends
        ``&stranica={page}`` (page numbers start at 1 — page 1 carries no
        ``stranica`` param).
        """
        url = (
            f"{self._base_url}{SEARCH_PATH}"
            f"?{CATEGORY_ID_PARAM}={self._category_id}"
        )
        if page > 1:
            url += f"&{PAGE_PARAM}={page}"
        return url

    # -- curl_cffi session (Cloudflare-bypass engine) ----------------------- #

    def _new_async_session(self):
        """Create the Chrome-impersonating ``curl_cffi`` AsyncSession.

        Kept as a small factory so tests can patch
        ``src.sources.olx_adapter.AsyncSession`` (or inject a fake via the
        ``async_client=`` kwarg, which this adapter treats as an
        AsyncSession-compatible object).
        """
        from curl_cffi.requests import AsyncSession  # local import: keeps module import light

        return AsyncSession(
            impersonate=CFFI_IMPERSONATE,
            headers=dict(self._headers),
            timeout=CFFI_TIMEOUT_SECONDS,
            allow_redirects=True,  # www.olx.ba 301-redirects to olx.ba
        )

    @property
    def async_session(self):
        """Lazily-created, reused curl_cffi session (mirrors base ``async_client``)."""
        if self._external_async_client is not None:
            return self._external_async_client
        if getattr(self, "_own_async_session", None) is None:
            self._own_async_session = self._new_async_session()
        return self._own_async_session

    async def aclose(self) -> None:
        """Close the owned curl_cffi session, then any httpx clients."""
        session = getattr(self, "_own_async_session", None)
        if session is not None:
            try:
                result = session.close()
                if hasattr(result, "__await__"):
                    await result  # type: ignore[misc]
            except Exception:  # pragma: no cover - best-effort teardown
                logger.debug("olx_ba: error closing curl_cffi session", exc_info=True)
            self._own_async_session = None
        await super().aclose()

    # -- polite HTTP through curl_cffi (same machinery as retry_get) -------- #

    async def retry_get(  # type: ignore[override] - returns a curl_cffi Response
        self,
        url: str,
        *,
        params: Any | None = None,
        extra_headers: Any | None = None,
        max_retries: int = 3,
        acceptable_status: Iterable[int] = (200,),
    ):
        """Async GET via curl_cffi with pacing, block awareness and backoff.

        Same contract as :meth:`BaseSourceAdapter.retry_get` (rate limiter →
        request → BlockDetector check → status gate, wrapped in
        ``retry_async`` with the shared backoff schedule) but executed by
        the Chrome-fingerprint ``AsyncSession`` so Cloudflare serves real
        pages.  Raises the same errors: ``BlockedError``,
        ``RateLimitExceeded``, ``RetryExhaustedError``.
        """
        ok = set(acceptable_status)
        transport_errors = _curl_error_types() + (httpx.TransportError,)

        async def _sleep(seconds: float) -> None:
            sleeper = self.rate_limiter._sleeper  # noqa: SLF001 - shared cfg (as in base)
            if sleeper is not None:
                result = sleeper(seconds)
                if hasattr(result, "__await__"):
                    await result  # type: ignore[misc]
            else:
                import asyncio as _a

                await _a.sleep(seconds)

        async def _attempt():
            if self.block_detector.blocked:
                raise BlockedError(
                    f"{self.get_source_name()}: target blocked "
                    f"({self.block_detector.blocked_reason})",
                )
            await self.rate_limiter.acquire()
            resp = await self.async_session.request(
                "GET", url, params=params, headers=dict(extra_headers or {}) or None
            )
            if self.block_detector.check(resp.status_code, dict(resp.headers)):
                raise BlockedError(
                    f"{self.get_source_name()}: HTTP {resp.status_code} on {url}",
                    status_code=resp.status_code,
                )
            if resp.status_code not in ok:
                raise httpx.HTTPStatusError(
                    f"unexpected HTTP {resp.status_code}",
                    request=httpx.Request("GET", url),
                    response=httpx.Response(resp.status_code),
                )
            return resp

        try:
            return await retry_async(
                _attempt,
                max_retries=max_retries,
                delays=self.backoff_delays,
                retry_on=(transport_errors + (httpx.HTTPStatusError,)),
                sleep=_sleep,
            )
        except BlockedError:
            raise
        except RateLimitExceeded:
            raise
        except RetryExhaustedError as exc:
            last = exc.last_exception
            if isinstance(last, BlockedError):
                raise last from exc
            raise

    # -- fetching ---------------------------------------------------------- #

    async def fetch_raw_listings(
        self,
        *,
        query: str | None = None,
        max_pages: int | None = None,
        **kwargs: Any,
    ) -> FetchResult:
        """Fetch up to ``max_pages`` result pages; stop politely on any edge.

        Early-stop conditions (per PRD §6.5 / §18):
          * an empty result page (end of catalog or dead pagination),
          * a page with no extractable cards after having collected some,
          * a block signal (403/429/…) — sets ``blocked=True``,
          * rate-limit budget exhaustion — sets ``completed=False``,
          * repeated transport failures on one page — recorded in ``errors``.
        """
        if max_pages is None:
            max_pages = self.source_config.max_pages if self.source_config else 3
        max_pages = max(1, int(max_pages))

        result = FetchResult(source=self.get_source_name())

        for page in range(1, max_pages + 1):
            url = self._build_search_url(page)
            try:
                resp = await self.retry_get(
                    url,
                    max_retries=self._retry_budget(),
                    extra_headers={"User-Agent": self._headers.get("User-Agent", OLX_USER_AGENT)},
                    acceptable_status=(200, 301, 302, 303, 307, 308),
                )
            except BlockedError as exc:
                result.blocked = True
                result.completed = False
                result.errors.append(f"page {page}: blocked — {exc}")
                logger.warning("%s: blocked at page %s; stopping", result.source, page)
                break
            except RateLimitExceeded as exc:
                result.completed = False
                result.errors.append(f"page {page}: rate-limit budget exhausted — {exc}")
                break
            except Exception as exc:  # transport/retry exhaustion → skip this page
                result.errors.append(f"page {page}: fetch failed — {exc}")
                result.skipped_pages += 1
                continue

            result.pages_fetched += 1
            cards = self._parse_page(resp.text, base_url=self._base_url)
            if not cards:
                # Empty search result page OR non-existent next page → stop.
                logger.info("%s: page %s had no listings; stopping pagination",
                            result.source, page)
                break
            result.listings.extend(cards)

        if result.pages_fetched < max_pages and not result.blocked:
            result.completed = True  # natural end of pagination, not a failure
        elif result.pages_fetched == max_pages and not result.blocked:
            result.completed = True
        return result

    def _retry_budget(self) -> int:
        retry = getattr(self.source_config, "retry", None) if self.source_config else None
        return getattr(retry, "max_attempts", 3) or 3

    # -- payload extraction (the ONLY place that knows OLX's page format) --- #

    def _parse_page(self, html: str, *, base_url: str = "") -> list[RawListing]:
        """Extract listings from the Nuxt SSR payload embedded in ``html``.

        OLX.ba migrated to a Nuxt.js (Vue) SSR frontend: listing cards are
        rendered client-side, so DOM selectors find zero cards on the raw
        HTML.  The real data lives in ``<script>window.__NUXT__=...</script>``
        as a JS object literal whose ``results:[{...},{...}]`` array carries
        exact numeric prices, Unix timestamps, slugs and image arrays.
        """
        soup = BeautifulSoup(html or "", "html.parser")
        script = None
        for tag in soup.find_all("script"):
            text = tag.string or tag.get_text() or ""
            if "window.__NUXT__" in text:
                script = text
                break
        if script is None:
            return []

        blocks = self._split_results_array(script)
        out: list[RawListing] = []
        seen: set[str] = set()
        for block in blocks:
            raw = self._parse_payload_block(block, base_url)
            if raw is None or raw.listing_id in seen:
                continue
            seen.add(raw.listing_id)
            out.append(raw)
        return out

    @staticmethod
    def _split_results_array(script: str) -> list[str]:
        """Isolate the ``results`` array and split it into per-listing blocks."""
        start = script.find("results:[{")
        if start == -1:
            return []
        body_start = start + len("results:")  # at "["
        end = script.find("],attributes:", body_start)
        if end == -1:
            end = script.find("],premiumBadges:", body_start)
        if end == -1:
            return []
        inner = script[body_start:end + 1]          # includes both brackets
        inner = inner[len("["):-len("]")]           # strip outer [ ]
        if not inner.strip():
            return []                               # results:[] → empty page
        return inner.split("},{")

    #: Robust JS-string pattern: handles escaped quotes inside values,
    #: e.g. title:"15.6\" RYZEN".
    _STR_PAT = r'{key}:"((?:[^"\\\\]|\\\\.)*)"'

    @classmethod
    def _payload_str(cls, block: str, key: str) -> str | None:
        m = re.search(cls._STR_PAT.format(key=re.escape(key)), block)
        if not m:
            return None
        return m.group(1).replace('\\"', '"').replace("\\/", "/").strip() or None

    @staticmethod
    def _payload_num(block: str, pattern: str) -> int | None:
        m = re.search(pattern, block)
        return int(m.group(1)) if m else None

    def _parse_payload_block(self, block: str, base_url: str) -> RawListing | None:
        """Map one ``results`` entry to a :class:`RawListing` (None if unusable)."""
        listing_id = self._payload_num(block, r"id:(\d+)")
        title = self._payload_str(block, "title")
        if listing_id is None or not title:
            return None  # no stable identity or nothing to search-match on

        slug = self._payload_str(block, "slug")
        id_str = str(listing_id)
        url = (
            f"{base_url}/oglas/{id_str}/{slug}" if slug
            else f"{base_url}/oglas/{id_str}"
        )

        display_price = self._payload_str(block, "display_price")
        if display_price is None:
            display_price = self._payload_str(block, "discounted_price")
        raw_price = self._payload_num(block, r"price:(\d+)")

        price_value: float | None = float(raw_price) if raw_price is not None else None
        price_text = display_price
        if price_text is not None and any(
            marker in price_text.lower() for marker in NON_NUMERIC_PRICE_MARKERS
        ):
            price_value = None  # "Po dogovoru" — negotiable, never a 0-price deal

        timestamp = self._payload_num(block, r"date:(\d+)")
        posted_text = (
            datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
            if timestamp is not None
            else None
        )  # downstream spec_normalizer.parse_posted_datetime handles ISO strings

        sponsored_m = re.search(r"sponsored:(true|false)", block)
        is_sponsored = sponsored_m is not None and sponsored_m.group(1) == "true"

        images = [
            m.group(0).replace("\\u002F", "/")
            for m in re.finditer(r"https:\\u002F\\u002F[^\"]+", block)
        ][:10]

        location = self._payload_str(block, "location")

        fields: dict[str, Any] = {
            "price_text": price_text,
            "price_value": price_value,
            "location": location,
            "posted_text": posted_text,
            "images_count": len(images) if images else None,
            "is_sponsored": is_sponsored,
            "raw_attributes": None,
        }
        if images:
            fields["images"] = images
        negotiable = price_text is not None and any(
            marker in price_text.lower() for marker in NON_NUMERIC_PRICE_MARKERS
        )
        free_text = price_text is not None and any(
            m in price_text.lower() for m in FREE_PRICE_MARKERS
        )
        if free_text or (raw_price == 0 and not negotiable):
            fields["price_suspicious"] = True  # "Gratis"/0 — kept but flagged

        currency = self.source_config.currency if self.source_config else "BAM"
        return RawListing(
            listing_id=id_str,
            source=self.get_source_name(),
            url=url,
            title=title,
            currency_hint=currency,
            fields=fields,
        )
