"""OLX.ba source adapter (Module 5 — PRD §6).

Concrete :class:`~src.sources.base.BaseSourceAdapter` for ``https://www.olx.ba``.
Responsibility boundary: this adapter *only* fetches raw laptop listings and
extracts whatever the search-result cards expose. It does NOT normalize specs,
does NOT call the SpecNormalizer, does NOT look up benchmarks, does NOT score deals —
that is the Parser's job downstream.

Everything OLX-site-specific lives here:

* :meth:`OlxAdapter._build_search_url` — the only place that knows how OLX
  paginates and filters its laptop category (single constant
  :data:`PAGE_PARAM`).
* :meth:`OlxAdapter._to_raw_listing` — the only place that knows the fields of
  an OLX search result (:mod:`src.sources.nuxt_payload` decodes the page).

Politeness (rate limiting, block detection, backoff) is inherited from
``BaseSourceAdapter``; a block signal stops pagination immediately.

What a run reads (see :meth:`OlxAdapter.fetch_raw_listings`): the search is
sorted newest first and, given a :class:`~src.sources.base.FetchPlan`, limited
to the active profiles' budgets, one search for each price range. The run reads
the newest pages of each search until it meets ads it already knows, then
continues a scan through the older pages of one of them where the previous run
left off, a few pages at a time; the searches take turns. When ads may only be
from certain cities, that scan searches those cities alone. OLX's default order
("Preporučeno") lists every promoted ad before any ordinary one, so it is
never used: its first pages hold promoted ads only.

OLX.ba sits behind Cloudflare, which may refuse automated clients. The adapter
says what it is (``SourceConfig.user_agent``) and treats a refusal or a
bot-check page as final: PRD §3.1 rules out disguising it as a browser.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import urlencode

from src.config import SourceConfig
from src.models.domain import AdDetails
from src.sources.base import (
    BaseSourceAdapter,
    FetchPlan,
    FetchResult,
    PermanentHTTPError,
    PriceRange,
    RawListing,
)
from src.sources.nuxt_payload import PayloadError, SearchPage, extract_ad_page, extract_search_page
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

#: Newest first ("Datum objave: najnoviji"). The site's default order lists all
#: promoted ads before ordinary ones, whatever their age.
SORT_NEWEST_FIRST = (("sort_by", "date"), ("sort_order", "desc"))

#: Price range filters, in KM, as the site's own "Cijena" filter sends them.
PRICE_FROM_PARAM = "price_from"
PRICE_TO_PARAM = "price_to"

#: City filter: OLX's city ids, separated by commas.
CITIES_PARAM = "cities"

#: Where a scan of the older pages starts over (page 1 is read every run).
FIRST_OLDER_PAGE = 2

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
        #: The gap kept before an ad page request; None: the same as before a search page.
        self.ad_page_interval: float | None = (
            source_config.ad_page_delay_seconds
            if source_config is not None and source_config.respect_rate_limits
            else None
        )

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

    def _search_params(
        self, prices: PriceRange = (None, None), city_ids: Iterable[int] = ()
    ) -> list[tuple[str, str]]:
        """Query parameters of a search, apart from the page number.

        The laptop category, the price range in whole KM (widened outwards,
        so no ad on the edge is lost), the cities, if any, and newest-first
        order.
        """
        params = [(CATEGORY_ID_PARAM, self._category_id)]
        currency = self.source_config.currency if self.source_config else "BAM"
        if currency == "BAM":
            lowest, highest = prices
            if lowest is not None and lowest > 0:
                params.append((PRICE_FROM_PARAM, str(math.floor(lowest))))
            if highest is not None:
                params.append((PRICE_TO_PARAM, str(math.ceil(highest))))
        if city_ids:
            params.append((CITIES_PARAM, ",".join(map(str, sorted(city_ids)))))
        params.extend(SORT_NEWEST_FIRST)
        return params

    def _build_search_url(
        self, page: int, params: list[tuple[str, str]] | None = None
    ) -> str:
        """One laptop-category search page on OLX's ``/pretraga`` endpoint.

        OLX.ba keys categories by numeric id, e.g.
        ``https://www.olx.ba/pretraga?category_id=39&sort_by=date&sort_order=desc``;
        pagination appends :data:`PAGE_PARAM` (page 1 carries no param).
        """
        query = list(params if params is not None else self._search_params())
        if page > 1:
            query.append((PAGE_PARAM, str(page)))
        return f"{self._base_url}{SEARCH_PATH}?{urlencode(query)}"

    # -- fetching ---------------------------------------------------------- #

    async def fetch_raw_listings(
        self,
        *,
        query: str | None = None,
        max_pages: int | None = None,
        plan: FetchPlan | None = None,
        **kwargs: Any,
    ) -> FetchResult:
        """Read the newest result pages, then (given a ``plan``) some older ones.

        There is one search for each of ``plan.price_ranges``.

        1. **Newest pages** of every search, up to ``max_pages`` of each
           (default: the source's ``max_pages``). With a plan this stops early
           at the first page whose oldest ad is stored with the same date
           (``plan.known_ads``) or was posted before ``plan.posted_after``:
           every later page holds older ads.
        2. **Older pages**, only with a plan: ``older_pages_per_run`` pages of
           one search, the one whose turn is longest ago, continuing where
           that search's scan stopped (``plan.resume``). A scan starts over
           at page 2 after the last page OLX serves (it serves only the first
           50), or once pages only hold ads older than ``plan.posted_after``.
           The positions come back in :attr:`FetchResult.resume`. With
           ``plan.city_ids`` the scan searches those cities only, from page 1.
           The newest pages stay country-wide: ads from elsewhere teach the
           market prices too.

        Everything stops at a block signal (403/429/challenge page, sets
        ``blocked``), when the rate-limit budget is spent, or at a page that
        is not understood or only repeats earlier results. ``completed`` is
        True only if no page was lost; ``exhausted`` only if this run read
        every page of the whole category (never with a price range).
        """
        if max_pages is None:
            max_pages = self.source_config.max_pages if self.source_config else 3
        max_pages = max(1, int(max_pages))
        older = self.source_config.older_pages_per_run if plan and self.source_config else 0
        result = FetchResult(source=self.get_source_name())
        now = result.fetched_at.isoformat()

        # By search, as price ranges a source cannot ask for make the same one.
        searches: dict[str, tuple[_Walk, _Walk]] = {}
        for prices in plan.price_ranges if plan is not None else ((None, None),):
            walk = scan = _Walk(self._search_params(prices), result)
            if plan is not None and plan.city_ids:
                scan = _Walk(self._search_params(prices, plan.city_ids), result, scan_from=1)
            searches.setdefault(walk.search_key, (walk, scan))
        saved = _saved_positions(plan)
        before = {
            scan.search_key: saved[scan.search_key]
            for _, scan in searches.values() if scan.search_key in saved
        }
        positions = dict(before)

        status = "ok"
        scans: list[_Walk] = []  # those with older pages to read
        for walk, scan in searches.values():
            status, reached, page = await self._read_newest_pages(walk, plan, max_pages)
            if status == "stop":
                break
            if older <= 0:
                continue
            position = {**positions.get(scan.search_key, {}), **scan.described()}
            if status == "end" or walk.at_last_page(page) or reached == "old":
                # The newest pages held everything a profile can use.
                position |= {"next_page": scan.scan_from, "started_at": now}
            else:
                scans.append(scan)
                first = page + 1 if scan is walk else scan.scan_from
                following = max(first, position.get("next_page", 0))
                if (
                    reached == "known"
                    and "next_page" in position
                    and not scan.at_last_page(following - 1)
                ):
                    position["next_page"] = following
                else:
                    # A new search, one with fewer results than when its position
                    # was saved, or unread ads right after the newest pages.
                    position |= {"next_page": first, "started_at": now}
            positions[scan.search_key] = position

        if status != "stop" and scans:
            scan = min(scans, key=lambda s: positions[s.search_key].get("scanned_at") or "")
            positions[scan.search_key] = await self._read_older_pages(
                scan, plan, positions[scan.search_key], older, now
            )
        if positions != before:
            result.resume = {"searches": positions}

        if len(searches) == 1:
            narrowed = any(key in (PRICE_FROM_PARAM, PRICE_TO_PARAM) for key, _ in walk.params)
            result.exhausted = walk.read_everything() and not narrowed
        return result

    async def _read_newest_pages(
        self, walk: "_Walk", plan: FetchPlan | None, max_pages: int
    ) -> tuple[str, str | None, int]:
        """Read ``walk``'s first pages until they hold nothing new.

        Returns the last page's status (see :meth:`_read_page`), why the pages
        after it hold nothing new (see :func:`_reached_older_ads`; None: they
        may) and its number.
        """
        status, page = "ok", 0
        for page in range(1, max_pages + 1):
            status, fresh = await self._read_page(walk, page)
            if plan is not None:
                plan.page_read()
            if status in ("stop", "end") or walk.at_last_page(page):
                break
            if status == "ok" and plan is not None:
                reached = _reached_older_ads(fresh, plan)
                if reached:
                    return status, reached, page
        return status, None, page

    async def _read_older_pages(
        self, scan: "_Walk", plan: FetchPlan, position: dict[str, Any], older: int, now: str
    ) -> dict[str, Any]:
        """Read the next ``older`` pages of ``scan`` from ``position`` on;
        returns the position the next run continues from."""
        page = position["next_page"]
        for _ in range(older):
            status, fresh = await self._read_page(scan, page)
            plan.page_read()
            if status == "stop":
                break  # this page is tried again next run
            last = scan.last_page if status == "end" else page
            if (
                status == "end"
                or scan.at_last_page(page)
                # Later pages only hold ads too old for every profile.
                or (plan.posted_after is not None and _oldest_before(fresh, plan.posted_after))
            ):
                return {
                    **position, "next_page": scan.scan_from, "pages": last,
                    "started_at": now, "scanned_at": now,
                }
            page += 1
        return {**position, "next_page": page, "scanned_at": now}

    async def _read_page(self, walk: "_Walk", page: int) -> tuple[str, list[RawListing]]:
        """Fetch and decode one result page into ``walk``.

        Returns ``("ok", new listings)``, ``("skip", [])`` when the page was
        lost to a transport failure, ``("end", [])`` past the last result,
        or ``("stop", [])`` when nothing more should be requested.
        """
        result = walk.result
        url = self._build_search_url(page, walk.params)
        try:
            resp = await self.retry_get(url, max_retries=self._retry_budget())
        except BlockedError as exc:
            result.blocked = True
            result.completed = False
            result.errors.append(f"page {page}: blocked — {exc}")
            logger.warning("%s: blocked at page %s; stopping", result.source, page)
            return "stop", []
        except RateLimitExceeded as exc:
            result.completed = False
            result.errors.append(f"page {page}: rate-limit budget exhausted — {exc}")
            return "stop", []
        except Exception as exc:  # transport/retry exhaustion → skip this page
            result.completed = False
            result.errors.append(f"page {page}: fetch failed — {exc}")
            result.skipped_pages += 1
            return "skip", []

        result.pages_fetched += 1
        try:
            search = extract_search_page(resp.text)
        except PayloadError as exc:
            result.completed = False
            result.errors.append(f"page {page}: page format not recognised — {exc}")
            logger.error("%s: page %s not understood: %s", result.source, page, exc)
            return "stop", []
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
            return "stop", []

        last_page = search.meta.get("last_page")
        if isinstance(last_page, int):
            walk.last_page = last_page
        if not search.results:
            logger.info("%s: page %s had no listings; stopping pagination", result.source, page)
            walk.last_page = min(page - 1, walk.last_page if walk.last_page is not None else page)
            return "end", []

        served = search.meta.get("current_page")
        if isinstance(served, int) and 1 < served < page:
            # OLX serves only the first pages of a search (50 in December 2026)
            # and answers any later one with the last of them.
            logger.info(
                "%s: OLX serves no page past %s of this search", result.source, served
            )
            walk.last_page, walk.capped = served, True
            return "end", []
        fresh = [raw for raw in self._to_raw_listings(search) if raw.listing_id not in walk.seen]
        if page > 1 and (not fresh or (isinstance(served, int) and served != page)):
            result.completed = False
            result.errors.append(
                f"page {page}: OLX repeated earlier results instead of serving this page"
            )
            return "stop", []
        walk.seen.update(raw.listing_id for raw in fresh)
        walk.read.add(page)
        taken = {raw.listing_id for raw in result.listings}  # by the run's other search
        result.listings.extend(raw for raw in fresh if raw.listing_id not in taken)
        return "ok", fresh

    reads_ad_pages = True

    async def fetch_ad_details(self, listing_id: str, url: str) -> AdDetails:
        """Read the ad's own page: its description and characteristics, its
        price, and whether it is still for sale.

        Search results carry only a few characteristics; the CPU and GPU model
        are on this page. Paced :attr:`ad_page_interval` after the previous
        request.

        Raises:
            BlockedError: OLX refused the request or served a bot check.
            RateLimitExceeded: the per-run request budget is spent.
            PayloadError: the page was served but could not be read.
            Exception: transport failures once the retries are spent.
        """
        now = datetime.now(timezone.utc)
        try:
            resp = await self.retry_get(
                url, max_retries=self._retry_budget(), min_interval=self.ad_page_interval
            )
        except PermanentHTTPError as exc:
            if exc.status_code in (404, 410):  # the ad was removed
                return AdDetails(source=self.get_source_name(), listing_id=listing_id,
                                 fetched_at=now, found=False)
            raise
        page = extract_ad_page(resp.text)
        if page is None:
            if _is_challenge_page(resp):
                self.block_detector.blocked = True
                self.block_detector.blocked_reason = "bot-check page"
                raise BlockedError(f"{self.get_source_name()}: OLX returned a bot-check page")
            raise PayloadError("no ad data on the page")
        return AdDetails(
            source=self.get_source_name(),
            listing_id=listing_id,
            attributes=page.attributes,
            description=page.description or None,
            fetched_at=now,
            found=page.for_sale,
            price=page.price,
        )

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
            # OLX's level is a paid placement (2: home page and category, 1: category,
            # 0: none) that shops buy for ordinary sales. It is kept as
            # ``sponsored_level``; only an explicit flag marks an ad as sponsored.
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


@dataclass
class _Walk:
    """One run's progress through the result pages of a search."""

    params: list[tuple[str, str]]
    result: FetchResult  # shared by a run's searches
    scan_from: int = FIRST_OLDER_PAGE  # where a scan of its older pages starts over
    seen: set[str] = field(default_factory=set)
    read: set[int] = field(default_factory=set)
    last_page: int | None = None
    capped: bool = False  # OLX would not serve every page of the search

    @property
    def search_key(self) -> str:
        """The search without its page number: a saved position is only
        valid for the same search."""
        return urlencode(self.params)

    def described(self) -> dict[str, Any]:
        """What the search asks for, for the dashboard."""
        asked = dict(self.params)
        prices = (asked.get(PRICE_FROM_PARAM), asked.get(PRICE_TO_PARAM))
        lowest, highest = (int(p) if p else None for p in prices)
        return {"price_min": lowest, "price_max": highest, "places": CITIES_PARAM in asked}

    def at_last_page(self, page: int) -> bool:
        return self.last_page is not None and page >= self.last_page

    def read_everything(self) -> bool:
        return not self.capped and self.last_page is not None and all(
            p in self.read for p in range(1, self.last_page + 1)
        )


def _saved_positions(plan: FetchPlan | None) -> dict[str, dict[str, Any]]:
    """The scan position of each search in ``plan.resume``."""
    saved = (plan.resume if plan is not None else None) or {}
    if "search" in saved:  # as saved before budgets could have searches of their own
        saved = {"searches": {saved["search"]: {"next_page": saved.get("next_page")}}}
    searches = saved.get("searches")
    return {
        key: dict(position)
        for key, position in (searches.items() if isinstance(searches, dict) else ())
        if isinstance(position, dict) and isinstance(position.get("next_page"), int)
    }


def _posted_at(raw: RawListing) -> datetime | None:
    text = raw.fields.get("posted_text")
    try:
        return datetime.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        return None


def _oldest_before(page: list[RawListing], moment: datetime) -> bool:
    """Whether the page's last (oldest) ad was posted before ``moment``."""
    posted = _posted_at(page[-1]) if page else None
    return posted is not None and posted < moment


def _reached_older_ads(page: list[RawListing], plan: FetchPlan) -> str | None:
    """Why the pages after this one hold nothing new, if they don't.

    ``"old"``: its oldest ad is older than every profile accepts.
    ``"known"``: its oldest ad is already stored with this same date, so
    earlier runs read the ads after it, and the scan of older pages comes
    round to them anyway. A stored ad with another date proves nothing: its
    seller renewed it, which moves it back up among ads not read yet.
    """
    if not page:
        return None
    if plan.posted_after is not None and _oldest_before(page, plan.posted_after):
        return "old"
    oldest = page[-1]
    if (
        oldest.listing_id in plan.known_ads
        and plan.known_ads[oldest.listing_id] == _posted_at(oldest)
    ):
        return "known"
    return None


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
