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
* :meth:`OlxAdapter._to_raw_listing` — the only place that knows the fields of
  an OLX search result (:mod:`src.sources.nuxt_payload` decodes the page).

Politeness (rate limiting, block detection, backoff) is inherited from
``BaseSourceAdapter``; a block signal stops pagination immediately.

OLX.ba sits behind Cloudflare, which may refuse automated clients. The adapter
says what it is (``SourceConfig.user_agent``) and treats a refusal or a
bot-check page as final: PRD §3.1 rules out disguising it as a browser.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from src.config import SourceConfig
from src.sources.base import BaseSourceAdapter, FetchResult, RawListing
from src.sources.nuxt_payload import PayloadError, SearchPage, extract_search_page
from src.utils.places import city_by_olx_id
from src.utils.rate_limit import BlockedError, RateLimitExceeded

logger = logging.getLogger(__name__)

__all__ = ["OlxAdapter"]

# --------------------------------------------------------------------------- #
# OLX-site knowledge (isolated so layout/config changes touch one place)
# --------------------------------------------------------------------------- #

#: Query-string key OLX uses for pagination. The older ``stranica`` is ignored by
#: the current site, which then answers every request with page 1.
PAGE_PARAM = "page"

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

#: Price strings that mean "no numeric price offered".
NON_NUMERIC_PRICE_MARKERS = ("po dogovoru", "na upit")

#: Price strings that mean "free" — suspicious for a laptop, kept but flagged.
FREE_PRICE_MARKERS = ("gratis", "besplatno", "za poklon")

#: Text found on Cloudflare's "prove you are human" page, which can arrive as HTTP 200.
CHALLENGE_MARKERS = ("just a moment", "cf-chl", "challenge-platform", "attention required!")

#: OLX seller / item-state vocabulary → domain vocabulary.
SELLER_TYPES = {"shop": "business", "user": "private"}
ITEM_STATES = {"new": "new", "used": "used"}

MAX_IMAGES = 10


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
            if kwargs.get("backoff_delays") is None:
                kwargs["backoff_delays"] = source_config.retry.backoff_seconds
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
        :data:`PAGE_PARAM` (page numbers start at 1 — page 1 carries no param).
        """
        url = (
            f"{self._base_url}{SEARCH_PATH}"
            f"?{CATEGORY_ID_PARAM}={self._category_id}"
        )
        if page > 1:
            url += f"&{PAGE_PARAM}={page}"
        return url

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
          * an empty result page or the catalogue's last page,
          * a page that only repeats listings already collected,
          * a block signal (403/429/challenge page) — sets ``blocked=True``,
          * rate-limit budget exhaustion,
          * a page whose format is not understood.

        ``completed`` is True only when every requested page was read; a page
        lost to a transport failure is recorded in ``errors`` and leaves it False.
        """
        if max_pages is None:
            max_pages = self.source_config.max_pages if self.source_config else 3
        max_pages = max(1, int(max_pages))

        result = FetchResult(source=self.get_source_name())
        seen: set[str] = set()

        for page in range(1, max_pages + 1):
            url = self._build_search_url(page)
            try:
                resp = await self.retry_get(url, max_retries=self._retry_budget())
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
                result.completed = False
                result.errors.append(f"page {page}: fetch failed — {exc}")
                result.skipped_pages += 1
                continue

            result.pages_fetched += 1
            try:
                search = extract_search_page(resp.text)
            except PayloadError as exc:
                result.completed = False
                result.errors.append(f"page {page}: page format not recognised — {exc}")
                logger.error("%s: page %s not understood: %s", result.source, page, exc)
                break
            if search is None:
                result.completed = False
                if _is_challenge_page(resp):
                    result.blocked = True
                    result.errors.append(f"page {page}: blocked — OLX returned a bot-check page")
                else:
                    result.errors.append(
                        f"page {page}: page format not recognised — no search data on the page"
                    )
                logger.warning("%s: %s", result.source, result.errors[-1])
                break

            if not search.results:
                logger.info("%s: page %s had no listings; stopping pagination",
                            result.source, page)
                result.exhausted = True
                break

            fresh = [
                raw for raw in self._to_raw_listings(search) if raw.listing_id not in seen
            ]
            seen.update(raw.listing_id for raw in fresh)
            result.listings.extend(fresh)

            served = search.meta.get("current_page")
            if page > 1 and (not fresh or (isinstance(served, int) and served != page)):
                result.completed = False
                result.errors.append(
                    f"page {page}: OLX repeated earlier results instead of serving this page"
                )
                break
            last_page = search.meta.get("last_page")
            if isinstance(last_page, int) and page >= last_page:
                result.exhausted = True
                break

        return result

    def _retry_budget(self) -> int:
        return self.source_config.retry.max_retries if self.source_config else 3

    # -- payload extraction (the ONLY place that knows OLX's result fields) - #

    def _to_raw_listings(self, page: SearchPage) -> list[RawListing]:
        out: list[RawListing] = []
        seen: set[str] = set()
        for item in page.results:
            raw = self._to_raw_listing(item)
            if raw is None or raw.listing_id in seen:
                continue
            seen.add(raw.listing_id)
            out.append(raw)
        return out

    def _to_raw_listing(self, item: dict[str, Any]) -> RawListing | None:
        """Map one search result to a :class:`RawListing` (None if unusable)."""
        if "priceLabel" in item:
            item = _in_previous_terms(item)
        listing_id = item.get("id")
        title = str(item.get("title") or "").strip()
        if not isinstance(listing_id, int) or not title:
            return None  # no stable identity or nothing to search-match on
        if item.get("visible") is False or item.get("status") not in (None, "active"):
            return None
        if item.get("listing_type") not in (None, "sell"):
            return None  # "wanted" and rental ads

        id_str = str(listing_id)
        slug = item.get("slug")
        path = item.get("path") or f"/artikal/{id_str}" + (f"/{slug}" if slug else "")
        url = f"{self._base_url}{path}"

        raw_price = item.get("price")
        if isinstance(raw_price, bool) or not isinstance(raw_price, (int, float)):
            raw_price = None
        # ``discounted_price`` is the old, crossed-out price, so it is never used.
        price_text = item.get("display_price") or None
        lowered = (price_text or "").lower()
        negotiable = any(marker in lowered for marker in NON_NUMERIC_PRICE_MARKERS)
        price_value = None if negotiable or raw_price is None else float(raw_price)

        timestamp = item.get("date")
        posted_text = (
            datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
            if isinstance(timestamp, (int, float)) and timestamp > 0
            else None
        )

        images = [u for u in item.get("images") or [] if isinstance(u, str)][:MAX_IMAGES]

        # Map coordinates arrive in the same field; only a place name is usable.
        # Without one, the city id names the place (the rebuilt site sends no name).
        location = item.get("location")
        location = location.strip() or None if isinstance(location, str) else None
        if location is None:
            city = city_by_olx_id(item.get("city_id"))
            location = city.name if city is not None else None

        badges = [
            b["name"] for b in item.get("premium_badges") or []
            if isinstance(b, dict) and b.get("name")
        ]
        attributes = {
            "city_id": item.get("city_id"),
            "sponsored_level": item.get("sponsored"),
            "original_price": item.get("original_price"),
            "badges": ", ".join(badges) or None,
        }

        fields: dict[str, Any] = {
            "price_text": price_text,
            "price_value": price_value,
            "negotiable": negotiable,
            "location": location,
            "posted_text": posted_text,
            "images_count": len(images) or None,
            "condition": ITEM_STATES.get(str(item.get("state") or "").lower()),
            "seller_type": SELLER_TYPES.get(str(item.get("user_type") or "").lower(), "unknown"),
            # OLX puts a promotion level (2) on every result it returns, so only an
            # explicit flag is trusted; otherwise no listing would ever qualify.
            "is_sponsored": item.get("sponsored") is True,
            "raw_attributes": item.get("specs"),
            "source_attributes": {k: v for k, v in attributes.items() if v is not None},
        }
        if images:
            fields["images"] = images
        if any(m in lowered for m in FREE_PRICE_MARKERS) or (raw_price == 0 and not negotiable):
            fields["price_suspicious"] = True  # "Gratis"/0 — kept but flagged

        return RawListing(
            listing_id=id_str,
            source=self.get_source_name(),
            url=url,
            title=title,
            currency_hint=self.source_config.currency if self.source_config else "BAM",
            fields=fields,
        )


def _in_previous_terms(item: dict[str, Any]) -> dict[str, Any]:
    """A search result of the rebuilt site, under the previous site's field names."""
    path = str(item.get("url") or "")
    bidding = bool(item.get("auction"))  # the shown amount is a bid, not a price
    shown = item.get("priceVisible") is not False and not bidding
    return {
        "id": item.get("id"),
        "title": item.get("title"),
        "path": path if path.startswith("/artikal/") else None,
        "price": item.get("price") if shown else None,
        "display_price": None if bidding else item.get("priceLabel"),
        "original_price": item.get("oldPrice"),
        "date": item.get("date"),
        "images": item.get("images"),
        "location": item.get("city"),
        "city_id": item.get("cityId"),
        "premium_badges": item.get("premiumBadges"),
        "sponsored": item.get("featured"),
        "state": item.get("state"),
        "user_type": {True: "shop", False: "user"}.get(item.get("shop")),
        "listing_type": "rent" if item.get("rent") else "sell",
        "specs": {
            str(a["label"]): str(a["value"])
            for a in item.get("attributes") or []
            if isinstance(a, dict) and a.get("label") and a.get("value")
        },
    }


def _is_challenge_page(resp: Any) -> bool:
    headers = {str(k).lower(): str(v).lower() for k, v in dict(resp.headers or {}).items()}
    if headers.get("cf-mitigated") == "challenge":
        return True
    body = (resp.text or "")[:20_000].lower()
    return any(marker in body for marker in CHALLENGE_MARKERS)
