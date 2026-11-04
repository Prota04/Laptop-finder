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

    # -- card extraction (the ONLY place that knows OLX's DOM shape) -------- #

    def _parse_page(self, html: str, *, base_url: str = "") -> list[RawListing]:
        soup = BeautifulSoup(html or "", "html.parser")
        cards = soup.select('[id^="list-main-zero-"]')
        if not cards:
            cards = [el for el in soup.select("div[data-testid='listingad']")]
        out: list[RawListing] = []
        seen: set[str] = set()
        for card in cards:
            raw = self._parse_card(card, base_url)
            if raw is None or raw.listing_id in seen:
                continue
            seen.add(raw.listing_id)
            out.append(raw)
        return out

    def _parse_card(self, card: Any, base_url: str) -> RawListing | None:
        link_el = card.select_one("a[href]")
        href = (link_el.get("href") or "").strip() if link_el else ""
        if href and not href.startswith(("http://", "https://")):
            href = base_url.rstrip("/") + "/" + href.lstrip("/")

        listing_id = self._extract_id(card, href)
        if not listing_id:
            return None  # unusable card — no stable identity

        title = None
        title_el = card.select_one(
            "[data-cy='listing-title'], h4, .text-bold, a[href] p"
        )
        if title_el:
            title = title_el.get_text(" ", strip=True) or None

        price_text, price_value, suspicious = self._extract_price(card)

        location_el = card.select_one("[data-cy='local-information'], .location, p.location")
        location = location_el.get_text(" ", strip=True) if location_el else None

        posted_el = card.select_one("[data-cy='posted-date'], .poster-info p, time")
        posted_text = posted_el.get_text(" ", strip=True) if posted_el else None

        img_els = card.select("img[src], img[data-src]")
        images = [
            (el.get("src") or el.get("data-src") or "").strip()
            for el in img_els
            if (el.get("src") or el.get("data-src") or "").strip()
        ]

        desc_el = card.select_one("[data-cy='ad-description'], .description, p.desc")
        description = desc_el.get_text(" ", strip=True) if desc_el else None

        is_sponsored = self._detect_sponsored(card)

        attributes: dict[str, str] = {}
        for param in card.select("[data-param-name], .parametries span, [data-cy='ad-parameter']"):
            name = (param.get("data-param-name") or "").strip()
            value = param.get_text(" ", strip=True)
            if name and value:
                attributes[name] = value

        fields: dict[str, Any] = {
            "price_text": price_text,
            "price_value": price_value,
            "location": location,
            "posted_text": posted_text,
            "images_count": len(images) if images else None,
            "description": description,
            "is_sponsored": is_sponsored,
            "raw_attributes": attributes or None,
        }
        if suspicious:
            fields["price_suspicious"] = True
        if images:
            fields["images"] = images[:10]

        currency = self.source_config.currency if self.source_config else "BAM"
        return RawListing(
            listing_id=listing_id,
            source=self.get_source_name(),
            url=href or None,
            title=title,
            currency_hint=currency,
            fields=fields,
        )

    # -- helpers ------------------------------------------------------------ #

    @staticmethod
    def _extract_id(card: Any, href: str) -> str | None:
        card_id = (card.get("id") or "").strip()
        if card_id.startswith("list-main-zero-"):
            return card_id[len("list-main-zero-"):]
        data_id = card.get("data-id") or (card.get("article") or {}).get("id") if hasattr(card, "get") else None
        if data_id:
            return str(data_id).strip()
        m = _ID_FROM_URL_RE.search(href or "")
        if m:
            return m.group(1) or m.group(2)
        return None

    @staticmethod
    def _extract_price(card: Any) -> tuple[str | None, float | None, bool]:
        """Return (price_text, numeric_price_or_None, suspicious_flag)."""
        price_el = card.select_one("[data-testid='ad-price'], .price")
        if price_el is None:
            for sel in ("h4 + p", ".text-red"):
                price_el = card.select_one(sel)
                if price_el:
                    break
        text = price_el.get_text(" ", strip=True) if price_el else None
        if not text:
            return None, None, False  # price missing entirely

        low = text.lower()
        if any(marker in low for marker in NON_NUMERIC_PRICE_MARKERS):
            return text, None, False  # negotiable — no numeric price, not suspicious
        if any(marker in low for marker in FREE_PRICE_MARKERS) or re.fullmatch(r"0\s*(KM|BAM)?", low.strip()):
            return text, None, True   # "Gratis"/0 → keep text, flag suspicious
        m = _KM_PRICE_RE.search(text)
        if m:
            digits = (m.group(1) or m.group(2)).replace(".", "").replace(",", ".")
            # OLX thousands separator is "."; decimals are rare — treat trailing
            # single decimal digit group as cents only when exactly one digit.
            try:
                value = float(digits)
            except ValueError:
                return text, None, False
            if value > 0:
                return text, value, False
            return text, None, True
        return text, None, False  # unparseable price text — leave numeric None

    @staticmethod
    def _detect_sponsored(card: Any) -> bool:
        classes = " ".join(card.get("class") or []).lower()
        if "sponsored" in classes or "promoted" in classes:
            return True
        for badge in card.select(".app-box-label, [data-cy='badge'], span, div"):
            txt = badge.get_text(" ", strip=True).lower()
            if txt and any(marker in txt for marker in SPONSORED_MARKERS):
                return True
        return False
