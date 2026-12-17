"""Base source adapter interface for the multi-source pipeline (PRD §6).

Every marketplace (OLX, eKupi, Laptopi, eBay …) implements
:class:`BaseSourceAdapter` and returns standardized :class:`RawListing`
records wrapped in a :class:`FetchResult`. The base class provides the
politeness machinery shared by all adapters:

* per-target :class:`~src.utils.rate_limit.RateLimiter` pacing (sync + async),
* :class:`~src.utils.rate_limit.BlockDetector` block/429 tracking — once a
  target blocks us we stop querying it (never bypass protections, PRD §3.1),
* ``guarded_get`` / ``retry_get`` HTTP helpers that integrate both.

Adapters never talk to storage; they hand raw records to the Parser, which
stamps ``Listing.source`` from :meth:`get_source_name`.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

import httpx

from src.config import DEFAULT_USER_AGENT, SourceConfig

if TYPE_CHECKING:
    from src.models.domain import AdDetails
from src.utils.rate_limit import (
    BlockedError,
    BlockDetector,
    RateLimitExceeded,
    RateLimiter,
    RetryExhaustedError,
    compute_backoff_delays,
    retry_async,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BaseSourceAdapter",
    "RawListing",
    "FetchPlan",
    "FetchResult",
]


class PermanentHTTPError(RuntimeError):
    """An HTTP error that a retry cannot fix (404, 410 …)."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# --------------------------------------------------------------------------- #
# Standardized adapter output
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RawListing:
    """One listing exactly as scraped from a marketplace page/API.

    Deliberately untyped-ish: ``fields`` carries whatever the site exposes
    (title, price text, params…) keyed by stable names the Parser expects.
    ``source`` is filled by the adapter that produced it so records from
    different marketplaces can be merged into one batch safely.
    """

    listing_id: str
    source: str                                   # configured source id, e.g. "olx_ba"
    url: str | None = None
    title: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    currency_hint: str | None = None              # native ISO code if visible ("BAM"/"EUR")
    fetched_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    def to_domain(self) -> "RawListingDomain":  # pragma: no cover - convenience bridge
        """Convert to the pydantic domain model consumed by the Parser."""
        return RawListingDomain(
            listing_id=self.listing_id,
            title=self.title or "",
            price_text=self.fields.get("price_text"),
            currency_hint=self.currency_hint,
            location=self.fields.get("location"),
            posted_text=self.fields.get("posted_text"),
            url=self.url,
            description=self.fields.get("description"),
            structured_params={
                k: str(v) for k, v in self.fields.items()
                if isinstance(v, (str, int, float))
            },
            is_sponsored=bool(self.fields.get("is_sponsored", False)),
            seller_name=self.fields.get("seller_name"),
            seller_type=self.fields.get("seller_type", "unknown"),
            images=list(self.fields.get("images", [])),
            fetched_at=self.fetched_at,
            marketplace=self.source,
        )


# Lazy import bridge to the pydantic domain model (avoids a hard cycle with
# src.models.domain while keeping to_domain() dependency-light for tests).
def _domain_raw_listing() -> type:
    from src.models.domain import RawListing as DomainRawListing

    return DomainRawListing


RawListingDomain = None  # populated on first use via module __getattr__


def __getattr__(name: str) -> Any:  # PEP 562 lazy attribute
    global RawListingDomain
    if name == "RawListingDomain":
        if RawListingDomain is None:
            RawListingDomain = _domain_raw_listing()
        return RawListingDomain
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class FetchPlan:
    """What the scheduler knows that helps an adapter fetch only what matters.

    Adapters use what applies to them and ignore the rest.

    * ``price_min_bam`` / ``price_max_bam`` — the active profiles' combined
      budget in KM; a search can leave out ads outside it.
    * ``posted_after`` — ads posted earlier fit no active profile's age limit.
    * ``known_ids`` — listing ids stored before this run.
    * ``resume`` — what the adapter returned as :attr:`FetchResult.resume` on
      the previous run, in its own format (e.g. how far a scan got).
    * ``on_page`` — called after each result page requested, for the
      progress bar.
    """

    price_min_bam: float | None = None
    price_max_bam: float | None = None
    posted_after: datetime | None = None
    known_ids: frozenset[str] = frozenset()
    resume: Mapping[str, Any] | None = None
    on_page: Callable[[], None] | None = None

    def page_read(self) -> None:
        """Tell the scheduler a result page was requested."""
        if self.on_page is not None:
            self.on_page()


@dataclass
class FetchResult:
    """Outcome of one adapter fetch cycle.

    * ``listings`` — successfully scraped raw records (possibly partial: a run
      that got blocked mid-pagination still returns what it collected).
    * ``blocked`` — True when the target tripped our block detector; the
      scheduler must back off this source for the rest of the run (PRD §18).
    * ``errors`` — non-fatal per-page/per-item messages for run logs.
    * ``pages_fetched`` / ``skipped_pages`` — politeness telemetry.
    """

    source: str
    listings: list[RawListing] = field(default_factory=list)
    blocked: bool = False
    errors: list[str] = field(default_factory=list)
    pages_fetched: int = 0
    skipped_pages: int = 0
    completed: bool = True          # False => a page was lost (block/error/cap)
    exhausted: bool = False         # True => the source's whole catalogue was read
    #: State to hand back as ``FetchPlan.resume`` next run; None keeps the old one.
    resume: dict[str, Any] | None = None
    fetched_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    def __len__(self) -> int:
        return len(self.listings)


# --------------------------------------------------------------------------- #
# Base adapter
# --------------------------------------------------------------------------- #
class BaseSourceAdapter(ABC):
    """Abstract contract every marketplace adapter implements.

    Concrete subclasses provide:

    * :meth:`fetch_raw_listings` — scrape one search/category cycle.
    * :meth:`get_source_name` — the configured unique source id.

    Shared HTTP politeness (rate limiting + block detection + retries with
    backoff) lives here so each adapter stays about *parsing the site*, not
    about being a good web citizen.
    """

    #: override in subclasses: default minimum seconds between requests
    DEFAULT_MIN_INTERVAL_SECONDS: float = 3.0
    #: default retry schedule (PRD §18: 3 retries, ~10s/30s/60s backoff)
    DEFAULT_BACKOFF_DELAYS: tuple[float, ...] = (10.0, 30.0, 60.0)

    def __init__(
        self,
        source_config: SourceConfig | None = None,
        *,
        client: httpx.Client | None = None,
        async_client: httpx.AsyncClient | None = None,
        headers: Mapping[str, str] | None = None,
        min_interval_seconds: float | None = None,
        max_calls: int | None = None,
        backoff_delays: Sequence[float] | None = None,
        sleeper: Callable[[float], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.source_config = source_config
        self._external_client = client
        self._external_async_client = async_client
        self._owns_client = client is None
        self._headers = {
            "User-Agent": source_config.user_agent if source_config else DEFAULT_USER_AGENT,
            "Accept-Language": "en-US,en;q=0.8,bs;q=0.6",
            **(dict(headers or {})),
        }
        self._timeout = httpx.Timeout(
            source_config.request_timeout_seconds if source_config else 15.0, connect=10.0
        )
        interval = (
            min_interval_seconds
            if min_interval_seconds is not None
            else self.DEFAULT_MIN_INTERVAL_SECONDS
        )
        limiter_kwargs: dict[str, Any] = {"min_interval_seconds": interval}
        if max_calls is not None:
            limiter_kwargs["max_calls"] = max_calls
        if sleeper is not None:
            limiter_kwargs["sleeper"] = sleeper
        if clock is not None:
            limiter_kwargs["clock"] = clock
        self.rate_limiter = RateLimiter(**limiter_kwargs)
        self.block_detector = BlockDetector(stop_after=1)
        self.backoff_delays = tuple(
            backoff_delays
            if backoff_delays is not None
            else self.DEFAULT_BACKOFF_DELAYS
        )

    # -- identity ---------------------------------------------------------- #

    @abstractmethod
    def get_source_name(self) -> str:
        """Return the configured unique source id (e.g. ``"olx_ba"``).

        This value becomes ``Listing.source`` and part of the composite
        ``(source, listing_id)`` storage key — it must match the config entry.
        """

    @abstractmethod
    async def fetch_raw_listings(self, *, query: str | None = None, **kwargs: Any) -> FetchResult:
        """Scrape one fetch cycle and return standardized raw records.

        Implementations MUST route every HTTP call through :meth:`guarded_get`
        or :meth:`retry_get` so rate limiting and block detection apply, and
        SHOULD stop politely (set ``blocked=True`` on the result) instead of
        bypassing protections when the detector trips.
        """

    #: Whether :meth:`fetch_ad_details` can read an ad's own page.
    reads_ad_pages: bool = False

    async def fetch_ad_details(self, listing_id: str, url: str) -> AdDetails:
        """The description and characteristics on the ad's own page.

        Adapters that set :attr:`reads_ad_pages` implement this; one request per call.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot read ad pages")

    # -- lifecycle ---------------------------------------------------------- #

    @property
    def client(self) -> httpx.Client:
        if self._external_client is not None:
            return self._external_client
        if not hasattr(self, "_own_client") or self._own_client is None:
            self._own_client = httpx.Client(
                headers=self._headers,
                timeout=self._timeout,
                follow_redirects=True,
            )
        return self._own_client

    @property
    def async_client(self) -> httpx.AsyncClient:
        if self._external_async_client is not None:
            return self._external_async_client
        if not hasattr(self, "_own_async_client") or self._own_async_client is None:
            self._own_async_client = httpx.AsyncClient(
                headers=self._headers,
                timeout=self._timeout,
                follow_redirects=True,
            )
        return self._own_async_client

    def close(self) -> None:
        if self._owns_client and getattr(self, "_own_client", None) is not None:
            self._own_client.close()
            self._own_client = None

    async def aclose(self) -> None:
        if getattr(self, "_own_async_client", None) is not None:
            await self._own_async_client.aclose()
            self._own_async_client = None
        self.close()

    def reset_run_state(self) -> None:
        """Call at the start of each scheduler run: clears block latch + budget."""
        self.block_detector.reset()
        self.rate_limiter.reset()

    # -- polite HTTP helpers -------------------------------------------------#

    def guarded_get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Synchronous GET honoring rate limit + block detection.

        Raises:
            BlockedError: the target is already flagged blocked (callers must
                stop querying this source for the remainder of the run).
            RateLimitExceeded: per-run call budget exhausted.
        """
        if self.block_detector.blocked:
            raise BlockedError(
                f"{self.get_source_name()}: target blocked "
                f"({self.block_detector.blocked_reason})",
            )
        waited = self.rate_limiter.acquire_sync()
        if waited:
            logger.debug("%s: paced %.2fs before %s", self.get_source_name(), waited, url)
        resp = self.client.get(
            url, params=params, headers=dict(extra_headers or {}) or None
        )
        if self.block_detector.check(resp.status_code, dict(resp.headers)):
            logger.warning(
                "%s: block signal HTTP %s on %s — stopping this source",
                self.get_source_name(), resp.status_code, url,
            )
        return resp

    async def retry_get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        max_retries: int = 3,
        acceptable_status: Iterable[int] = (200,),
        min_interval: float | None = None,
    ) -> httpx.Response:
        """Async GET with pacing, block awareness and exponential backoff.

        Retries transient failures (network errors, 5xx) up to
        ``max_retries`` times using :data:`DEFAULT_BACKOFF_DELAYS`. A block
        verdict from :class:`BlockDetector` short-circuits immediately —
        retrying a blocking endpoint would be impolite (PRD §3.1).
        ``min_interval`` paces this request differently from the limiter's
        own interval (see :meth:`RateLimiter.acquire`).
        """
        ok = set(acceptable_status)

        async def _no_sleep(seconds: float) -> None:
            # Backoff is exercised via the injected sleeper in tests; real
            # runs use asyncio.sleep. RateLimiter already paces requests, so
            # we forward to the limiter's own sleeper when one was injected.
            if self.rate_limiter._sleeper is not None:  # noqa: SLF001 - shared cfg
                result = self.rate_limiter._sleeper(seconds)  # type: ignore[func-returns-value]
                import asyncio as _a

                if _a.iscoroutine(result):
                    await result  # type: ignore[misc]
            else:
                import asyncio as _a

                await _a.sleep(seconds)

        async def _attempt() -> httpx.Response:
            if self.block_detector.blocked:
                raise BlockedError(
                    f"{self.get_source_name()}: target blocked "
                    f"({self.block_detector.blocked_reason})",
                )
            await self.rate_limiter.acquire(min_interval)
            resp = await self.async_client.get(
                url, params=params, headers=dict(extra_headers or {}) or None
            )
            if self.block_detector.check(resp.status_code, dict(resp.headers)):
                raise BlockedError(
                    f"{self.get_source_name()}: HTTP {resp.status_code} on {url}",
                    status_code=resp.status_code,
                )
            if resp.status_code not in ok:
                if 400 <= resp.status_code < 500 and resp.status_code != 408:
                    raise PermanentHTTPError(f"HTTP {resp.status_code} on {url}", resp.status_code)
                raise httpx.HTTPStatusError(
                    f"unexpected HTTP {resp.status_code}", request=resp.request, response=resp
                )
            return resp

        try:
            # NOTE: retry_async forwards **kwargs to fn, so it must not be
            # passed here; reraise_last behaviour is already its semantics —
            # exhaustion raises RetryExhaustedError carrying the last failure.
            return await retry_async(
                _attempt,
                max_retries=max_retries,
                delays=self.backoff_delays,
                retry_on=(httpx.TransportError, httpx.HTTPStatusError),
                sleep=_no_sleep,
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
