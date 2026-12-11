"""NanoReview Comparison Service (PRD §21.5, §6.2–§6.6).

Resolves normalized hardware names (:class:`~src.models.domain.CpuSpecs` /
:class:`~src.models.domain.GpuSpecs`) to benchmark scores on our internal
0–100 performance scale, using NanoReview as the *primary* source with a
strict politeness contract and a graceful fallback chain.

Resolution order for every lookup (PRD §6.6):

    1. Storage-layer cache (fresh per ``nanoreview.*_cache_ttl_days``) —
       **no network call**.
    2. Live NanoReview HTTP fetch — ONLY when the name is uncached AND the
       per-run budget (``max_new_lookups_per_run``) still has room.
       Governed by :class:`RateLimiter` (``request_delay_seconds``),
       ``retry_async`` + ``BlockDetector`` (timeouts, backoff, stop-on-block).
    3. An expired cache entry, else the internal offline benchmark table
       (``nanoreview_fallbacks``).
    4. Nothing: score stays ``None``, confidence ``unavailable`` — never a
       crash, never a scheduler abort.

Hard rules enforced here:

    * If the :class:`BlockDetector` trips (HTTP 403/429/503…) the service
      stops querying for the rest of the run (PRD §6.5 "stop querying if
      rate-limited or blocked") and answers from cache/fallbacks only.
    * Every request goes through the shared rate limiter — one pacing gap and
      one budget counter per host, no exceptions.
    * A host that cannot be reached is not tried again in the same run, and a
      model NanoReview does not list is remembered instead of asked for again.
    * All failures are logged via ``get_logger("nanoreview")``; nothing
      escapes to callers except programming errors.

This module does NOT compute deal scores (Scoring Engine, Module 7) and does
NOT touch OLX (Adapter, Module 5). It strictly retrieves/caches hardware
comparison data.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Mapping
from unicodedata import normalize as _unicode_normalize

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.config import AppConfig, NanoReviewConfig, RetryConfig
from src.models.domain import CpuSpecs, GpuSpecs
from src.services.nanoreview_fallbacks import HardwareKind, lookup_internal_score
from src.utils.logger import get_logger
from src.utils.rate_limit import (
    BlockedError,
    RateLimitExceeded,
    RateLimiter,
    RetryExhaustedError,
    retry_async,
)

__all__ = [
    "HardwareScore",
    "NanoReviewService",
    "normalize_nanoreview_score",
]

log = get_logger("nanoreview")

#: Honest, low-frequency UA (PRD §6.5 / §20). Overridable via ctor so the
#: Scheduler can pass ``AppConfig.source.user_agent`` for a single identity.
_DEFAULT_USER_AGENT = "OLX-Laptop-Deal-Tracker/0.1 (personal use; low frequency)"

ScoreSource = Literal["nanoreview_live", "cache", "internal_benchmark"]
Confidence = Literal["high", "medium", "low", "unavailable"]

#: Canonical URL pattern for a hardware page on nanoreview.net. Used both to
#: build lookups and to stamp ``source_url`` on results.
_URL_TEMPLATES: dict[HardwareKind, str] = {
    "cpu": "{base}/en/cpu/{slug}",
    "gpu": "{base}/en/gpu/{slug}",
    "laptop": "{base}/en/laptop/{slug}",
}


# --------------------------------------------------------------------------- #
# Score normalization (pure function, PRD §6.4 "normalize to internal scale")
# --------------------------------------------------------------------------- #

def normalize_nanoreview_score(
    value: float | int, scale_min: float = 0.0, scale_max: float = 100.0
) -> float:
    """Map a NanoReview score onto our internal 0–100 scale.

    ``scale_min``/``scale_max`` describe the range NanoReview publishes
    (``nanoreview.score_normalization``; its "NanoReview Score" runs 0–100).
    Out-of-range values are clamped.
    """
    fraction = (float(value) - scale_min) / (scale_max - scale_min)
    return round(max(0.0, min(fraction, 1.0)) * 100.0, 1)


# --------------------------------------------------------------------------- #
# Result model
# --------------------------------------------------------------------------- #

class HardwareScore(BaseModel):
    """Outcome of resolving one hardware name. Immutable, serializable.

    The dict persisted in the storage cache uses exactly these field names
    (``model_dump(mode="json")``) so cache round-trips reconstruct without
    loss.
    """

    model_config = ConfigDict(frozen=True)

    kind: HardwareKind
    query_name: str                       # normalized name we looked up
    resolved_name: str | None = None      # canonical name reported by source
    score: float | None = None            # internal 0–100 scale, None = unknown
    raw_rating: float | None = None       # original NanoReview figure (audit)
    source: ScoreSource = "internal_benchmark"
    confidence: Confidence = "unavailable"
    source_url: str | None = None
    fetched_at: datetime | None = None    # UTC; set for live/cache hits
    ttl_days: int | None = None           # freshness window applied on read

    @property
    def is_available(self) -> bool:
        return self.score is not None


# --------------------------------------------------------------------------- #
# Response extraction (pure, testable; tolerant of layout changes — PRD §18)
# --------------------------------------------------------------------------- #

_TAG_RE = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.IGNORECASE | re.DOTALL)
_NUMBER = r"([0-9]{1,3}(?:[.,][0-9]{1,2})?)(?![0-9])"
#: Most specific first: a page also lists single-core, gaming … scores.
_RATING_RES = (
    re.compile(r"NanoReview\s+(?:Final\s+)?Score\W{0,10}" + _NUMBER, re.IGNORECASE),
    re.compile(r"Final\s+Score\W{0,10}" + _NUMBER, re.IGNORECASE),
    re.compile(r"\bRating\s*:\s*" + _NUMBER, re.IGNORECASE),
)
_NAME_RE = re.compile(r"<h1[^>]*>(?P<name>[^<]+)</h1>", re.IGNORECASE)


def _extract_html_fields(html: str, url: str) -> dict[str, Any]:
    """Pull ``{raw_rating, resolved_name, source_url}`` out of a page body.

    Intentionally defensive: returns whatever it finds; the caller treats a
    missing rating as a parse failure and descends the fallback chain (§18
    "handle layout changes gracefully"). Comma decimals ("8,4") are tolerated
    (EU formatting).
    """
    out: dict[str, Any] = {"source_url": url}
    m = _NAME_RE.search(html)
    if m:
        out["resolved_name"] = m.group("name").strip()
    text = re.sub(r"\s+", " ", _TAG_RE.sub(" ", html))
    for rx in _RATING_RES:
        r = rx.search(text)
        if r:
            out["raw_rating"] = float(r.group(1).replace(",", "."))
            break
    return out


def _extract_json_fields(document: Mapping[str, Any], url: str) -> dict[str, Any] | None:
    """Extract a rating from a JSON payload (structured endpoints / JSON-LD).

    Accepts ``{"name": ..., "rating": ...}`` or nested
    ``{"aggregateRating": {"ratingValue": ...}}`` shapes. Returns ``None``
    when no numeric rating is present.
    """
    rating: Any = document.get("rating")
    if rating is None:
        agg = document.get("aggregateRating") or {}
        rating = agg.get("ratingValue") if isinstance(agg, Mapping) else None
    if isinstance(rating, bool) or rating is None:
        return None
    try:
        raw = float(str(rating).replace(",", "."))
    except (TypeError, ValueError):
        return None
    out: dict[str, Any] = {"raw_rating": raw, "source_url": url}
    name = document.get("name")
    if isinstance(name, str) and name.strip():
        out["resolved_name"] = name.strip()
    return out


#: A bare family name has no page of its own on NanoReview.
_FAMILY_ONLY_RE = re.compile(
    r"^(?:intel core (?:i\d|ultra \d)(?: \d{1,2}(?:st|nd|rd|th) gen)?|amd ryzen(?: \d)?"
    r"|intel (?:celeron|pentium|xeon|atom)|amd (?:athlon|epyc))$",
    re.IGNORECASE,
)

#: How long "NanoReview has no such page" and "page not understood" are remembered.
_MISSING_TTL_DAYS = 30
_UNREADABLE_TTL_DAYS = 1


class _UnusableResponse(Exception):
    """NanoReview answered, but not with a score."""

    def __init__(self, remember_days: int | None) -> None:
        super().__init__("no score in response")
        self.remember_days = remember_days


# --------------------------------------------------------------------------- #
# The service
# --------------------------------------------------------------------------- #

class NanoReviewService:
    """Cache-first, budget-aware, block-safe hardware benchmark lookup.

    Parameters
    ----------
    config:
        Validated :class:`NanoReviewConfig` (Module 1). TTLs, delay, budget,
        ``stop_on_block`` and ``enabled`` are all read from it.
    store:
        Anything providing ``cache_get(key) -> (payload, fetched_at_iso)|None``
        and ``cache_put(key, kind, query, payload)`` — satisfied by the
        Module 2 SQLite facade; tests inject fakes.
    client:
        Optional pre-configured ``httpx.AsyncClient`` (dependency injection
        for tests / shared connections). When omitted, a private client with
        the configured timeout and a descriptive User-Agent is created lazily
        and closed via :meth:`aclose`.
    retry_config:
        Module 1 :class:`RetryConfig` (max_retries / backoff schedule).
    limiter / block_detector:
        Injectable for tests; defaults enforce ``request_delay_seconds`` and
        ``max_new_lookups_per_run`` exactly as configured.
    now_fn:
        Clock override for deterministic TTL tests.
    """

    def __init__(
        self,
        config: NanoReviewConfig,
        store: Any,
        *,
        client: httpx.AsyncClient | None = None,
        retry_config: RetryConfig | None = None,
        user_agent: str = _DEFAULT_USER_AGENT,
        limiter: RateLimiter | None = None,
        block_detector: Any | None = None,
        now_fn: Any | None = None,
    ) -> None:
        self._store = store
        self._user_agent = user_agent
        self._external_client = client is not None
        self._client = client
        rc = retry_config or RetryConfig()
        self._max_retries = rc.max_retries
        self._delays = list(rc.backoff_seconds)
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._block_detector = block_detector
        self._budget_exhausted = False   # sticky once this run's budget ran out
        self._unreachable = False        # sticky once this run's retries ran out
        self._apply_config(config)
        if limiter is not None:
            self._limiter = limiter

    def _apply_config(self, config: NanoReviewConfig) -> None:
        self._cfg = config
        self._limiter = RateLimiter(
            min_interval_seconds=config.request_delay_seconds,
            max_calls=config.max_new_lookups_per_run,
        )
        self._disabled_reason: str | None = None
        if not config.enabled:
            self._disabled_reason = "nanoreview.enabled=false"
            log.info("NanoReview disabled by config; cache+fallbacks only")

    def update_config(self, config: AppConfig) -> None:
        """Apply edited NanoReview settings."""
        self._apply_config(config.nanoreview)

    # -- lifecycle ----------------------------------------------------------- #

    async def aclose(self) -> None:
        """Close the internally-created HTTP client (no-op for injected ones)."""
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "NanoReviewService":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    @property
    def is_stopped(self) -> bool:
        """True when live querying is halted (blocked, budget spent, disabled)."""
        if self._disabled_reason or self._budget_exhausted or self._unreachable:
            return True
        det = self._block_detector
        return bool(det is not None and getattr(det, "blocked", False))

    @property
    def new_lookups_this_session(self) -> int:
        """Count of live fetches attempted (budget consumption audit)."""
        remaining = self._limiter.remaining_calls()
        if remaining is None:
            return -1
        return max(0, self._cfg.max_new_lookups_per_run - remaining)

    def reset_run_budget(self) -> None:
        """Called by the Scheduler at the start of each run (§21.1 step 1)."""
        self._limiter.reset()
        self._budget_exhausted = False
        self._unreachable = False
        if self._block_detector is not None:
            self._block_detector.reset()

    # -- public API ------------------------------------------------------------ #

    async def resolve_cpu(self, cpu: CpuSpecs) -> HardwareScore:
        """Resolve a CPU spec to a benchmark score. Never raises for misses."""
        name = (cpu.normalized_name or cpu.raw or "").strip()
        if not name:
            return HardwareScore(kind="cpu", query_name="", score=None,
                                 confidence="unavailable")
        return await self._resolve("cpu", name)

    async def resolve_gpu(self, gpu: GpuSpecs) -> HardwareScore:
        """Resolve a GPU spec to a benchmark score. Never raises for misses."""
        name = (gpu.normalized_name or gpu.raw or "").strip()
        if not name:
            return HardwareScore(kind="gpu", query_name="", score=None,
                                 confidence="unavailable")
        return await self._resolve("gpu", name)

    async def enrich_cpu(self, cpu: CpuSpecs) -> CpuSpecs:
        """Return a copy of ``cpu`` populated with NanoReview fields.

        Domain models stay pure data containers; this is the sanctioned place
        where external comparison data is written into them (frozen models →
        ``model_copy(update=...)``). Unresolved names keep ``None`` fields.
        """
        score = await self.resolve_cpu(cpu)
        return cpu.model_copy(
            update={"nanoreview_score": score.score,
                    "nanoreview_source_url": score.source_url}
        )

    async def enrich_gpu(self, gpu: GpuSpecs) -> GpuSpecs:
        """GPU counterpart of :meth:`enrich_cpu`."""
        score = await self.resolve_gpu(gpu)
        return gpu.model_copy(
            update={"nanoreview_score": score.score,
                    "nanoreview_source_url": score.source_url}
        )

    # -- resolution pipeline ---------------------------------------------------- #

    async def _resolve(self, kind: HardwareKind, name: str) -> HardwareScore:
        key = self.cache_key(kind, name)

        # 1) Cache first — fresh entries never hit the network (PRD §6.6 tier 1).
        cached: HardwareScore | None = None
        fresh = False
        if self._cfg.use_cache:
            cached, fresh = self._cache_lookup(kind, key)
            if cached is not None and fresh and cached.is_available:
                log.debug("cache hit", extra={"kind": kind, "hardware": name,
                                              "score": cached.score})
                return cached

        # 2) Live fetch, gated by enablement + block state + run budget.
        if cached is not None and fresh:
            gate: str | None = "nanoreview does not list it"
        elif _FAMILY_ONLY_RE.match(name):
            gate = "no model number"
        else:
            gate = self._live_gate()
        if gate is not None:
            log.debug("live lookup skipped",
                      extra={"kind": kind, "hardware": name, "reason": gate})
        else:
            live = await self._fetch_live(kind, name, key)
            if live is not None:
                return live

        # An expired NanoReview figure still beats an estimate.
        if cached is not None and cached.is_available:
            return cached.model_copy(update={"confidence": "medium"})

        # 3) Internal offline benchmark table (PRD §6.6 tier 3).
        if self._cfg.fallback_to_internal_benchmarks:
            fb = lookup_internal_score(kind, name)
            if fb is not None:
                log.debug("fallback benchmark hit",
                          extra={"kind": kind, "hardware": name, "tier": fb.tier,
                                 "score": fb.score})
                return HardwareScore(
                    kind=kind, query_name=name, resolved_name=name,
                    score=fb.score,
                    source="internal_benchmark",
                    confidence="medium" if fb.tier == "exact" else "low",
                )

        # 4) Unknown — null score, unavailable confidence, no crash (§6.6 tier 4).
        log.warning("no benchmark data available", extra={"kind": kind, "hardware": name})
        return HardwareScore(kind=kind, query_name=name, score=None,
                             confidence="unavailable")

    def _live_gate(self) -> str | None:
        """Return a reason string when live querying must not happen."""
        if self._disabled_reason:
            return self._disabled_reason
        det = self._ensure_block_detector()
        if getattr(det, "blocked", False):
            return f"blocked:{getattr(det, 'blocked_reason', 'unknown')}"
        if self._budget_exhausted:
            return "run_budget_exhausted"
        if self._unreachable:
            return "unreachable_this_run"
        return None

    def _ensure_block_detector(self) -> Any:
        if self._block_detector is None:
            self._block_detector = _make_default_detector(self._cfg.stop_on_block)
        return self._block_detector

    # -- cache -------------------------------------------------------------------- #

    @staticmethod
    def cache_key(kind: HardwareKind, name: str) -> str:
        """Deterministic cache key, e.g. ``cpu::intel core i5-8250u``."""
        return f"{kind}::{name.strip().lower()}"

    def _ttl_days(self, kind: HardwareKind) -> int:
        return self._cfg.cpu_cache_ttl_days if kind == "cpu" else self._cfg.gpu_cache_ttl_days

    def _cache_lookup(self, kind: HardwareKind, key: str) -> tuple[HardwareScore | None, bool]:
        """Return (cached entry, whether it is still fresh)."""
        try:
            row = self._store.cache_get(key)
        except Exception as exc:  # storage hiccup must not kill the run
            log.error("cache_get failed", extra={"key": key}, exc_info=exc)
            return None, False
        if row is None:
            return None, False
        payload, fetched_at_iso = row
        try:
            score = HardwareScore.model_validate(payload)
        except ValidationError:
            log.warning("cache payload unreadable; ignoring", extra={"key": key})
            return None, False
        ttl = self._ttl_days(kind)
        if not score.is_available:  # a remembered miss carries its own, shorter term
            ttl = score.ttl_days or _UNREADABLE_TTL_DAYS
        try:
            fetched = datetime.fromisoformat(fetched_at_iso)
            if fetched.tzinfo is None:
                fetched = fetched.replace(tzinfo=timezone.utc)
            fresh = (self._now() - fetched) <= timedelta(days=ttl)
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            log.debug("cache entry stale; will refresh",
                      extra={"key": key, "ttl_days": ttl})
        # Provenance re-stamp: the *delivery* was from cache even though the
        # payload records how it was originally obtained.
        return score.model_copy(update={"source": "cache", "ttl_days": ttl}), fresh

    def _cache_store(self, key: str, score: HardwareScore) -> None:
        if not self._cfg.use_cache:
            return
        try:
            self._store.cache_put(key, score.kind, score.query_name,
                                  score.model_dump(mode="json"))
        except Exception as exc:
            log.error("cache_put failed", extra={"key": key}, exc_info=exc)

    # -- live fetching --------------------------------------------------------------- #

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._cfg.timeout_seconds),
                headers={
                    "User-Agent": self._user_agent,
                    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
                },
                follow_redirects=False,   # never chase redirects off-site (§20)
            )
        return self._client

    async def _fetch_live(self, kind: HardwareKind, name: str, key: str) -> HardwareScore | None:
        """One budgeted, paced, retried, block-guarded HTTP lookup.

        Returns ``None`` on any failure so the caller descends the fallback
        chain. Never raises.
        """
        detector = self._ensure_block_detector()
        url = self._build_url(kind, name)
        try:
            async with self._limiter:          # pacing + per-run budget
                response = await retry_async(
                    self._http_get, url,
                    max_retries=self._max_retries,
                    delays=self._delays,
                    block_detector=detector,
                    on_retry=lambda attempt, exc, delay: log.warning(
                        "retrying nanoreview request",
                        extra={"attempt": attempt, "url": url,
                               "delay_s": round(delay, 1)},
                    ),
                )
        except RateLimitExceeded:
            self._budget_exhausted = True
            log.warning("lookup budget exhausted; using fallbacks for rest of run",
                        extra={"max_new_lookups_per_run":
                               self._cfg.max_new_lookups_per_run})
            return None
        except BlockedError:
            log.error("NanoReview blocked us — stopping all queries this run (PRD §6.5)",
                      extra={"url": url,
                             "reason": getattr(detector, "blocked_reason", "unknown")})
            return None
        except (httpx.HTTPError, RetryExhaustedError) as exc:
            # Every attempt failed; more models would only wait out the same
            # backoff again, so leave NanoReview alone until the next run.
            self._unreachable = True
            log.warning("NanoReview unreachable; using fallbacks for rest of run",
                        extra={"url": url, "error": str(exc)})
            return None
        except Exception as exc:  # absolute last resort: degrade, never crash
            log.error("unexpected nanoreview failure", extra={"url": url},
                      exc_info=exc)
            return None

        now = self._now()
        try:
            parsed = self._parse_response(response, url)
        except _UnusableResponse as exc:
            log.info("no NanoReview score; using fallbacks",
                     extra={"url": url, "status": response.status_code})
            if exc.remember_days is not None:
                self._cache_store(key, HardwareScore(
                    kind=kind, query_name=name, source="nanoreview_live",
                    confidence="unavailable", fetched_at=now, ttl_days=exc.remember_days,
                ))
            return None

        scale = self._cfg.score_normalization
        score = HardwareScore(
            kind=kind,
            query_name=name,
            resolved_name=parsed.get("resolved_name"),
            score=normalize_nanoreview_score(parsed["raw_rating"], scale.scale_min, scale.scale_max),
            raw_rating=parsed["raw_rating"],
            source="nanoreview_live",
            confidence="high",
            source_url=parsed.get("source_url", url),
            fetched_at=now,
            ttl_days=self._ttl_days(kind),
        )
        self._cache_store(key, score)
        log.info("nanoreview lookup ok", extra={"kind": kind, "hardware": name,
                                                 "score": score.score})
        return score

    async def _http_get(self, url: str) -> httpx.Response:
        client = await self._get_client()
        response = await client.get(url)
        if response.has_redirect_location:
            # Renamed pages redirect; follow once, and only on the same site (§20).
            target = response.url.join(response.headers["location"])
            if target.host == response.url.host:
                response = await client.get(target)
        # Feed the detector BEFORE interpreting anything (PRD §6.5).
        detector = self._ensure_block_detector()
        tripped = detector.check(response.status_code, dict(response.headers))
        if tripped and getattr(detector, "blocked", False):
            raise BlockedError(
                f"NanoReview responded {response.status_code}; "
                "blocking further queries",
                status_code=response.status_code,
            )
        if response.status_code >= 500:
            # Transient server error → let retry_async back off and try again.
            raise httpx.ConnectError(f"server error {response.status_code}")
        return response

    def _build_url(self, kind: HardwareKind, name: str) -> str:
        base = self._cfg.base_url.rstrip("/")
        slug = self.slugify(name)
        if kind == "gpu":
            # NanoReview names GPU pages without the vendor, and laptop parts
            # "-mobile": /en/gpu/geforce-rtx-3050-mobile
            slug = re.sub(r"^nvidia-", "", slug)
            slug = re.sub(r"-laptop$", "-mobile", slug)
        return _URL_TEMPLATES[kind].format(base=base, slug=slug)

    @staticmethod
    def slugify(name: str) -> str:
        """'Intel Core i5-8250U' -> 'intel-core-i5-8250u' (NanoReview URL style)."""
        s = _unicode_normalize("NFKC", name.lower())
        s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
        return s or "unknown"

    # -- response parsing ------------------------------------------------------------- #

    def _parse_response(self, response: httpx.Response, url: str) -> dict[str, Any]:
        """Extract the score from a JSON or HTML response.

        Raises :class:`_UnusableResponse` when there is none, stating how long
        that is worth remembering.
        """
        if response.status_code in (404, 410):
            raise _UnusableResponse(remember_days=_MISSING_TTL_DAYS)
        if not (200 <= response.status_code < 300):
            raise _UnusableResponse(remember_days=None)
        body = response.text
        fields: dict[str, Any] | None = None
        if "json" in response.headers.get("content-type", ""):
            try:
                document = json.loads(body)
            except json.JSONDecodeError:
                document = None
            if isinstance(document, Mapping):
                fields = _extract_json_fields(document, url)
        else:
            fields = _extract_html_fields(body, url)
        if not fields or "raw_rating" not in fields:
            raise _UnusableResponse(remember_days=_UNREADABLE_TTL_DAYS)
        return fields


# --------------------------------------------------------------------------- #
# Module-private helper
# --------------------------------------------------------------------------- #

def _make_default_detector(stop_after: bool) -> Any:
    """Build the default BlockDetector honoring ``nanoreview.stop_on_block``.

    ``stop_on_block=true`` (the default) → the very first 403/429/503 halts
    all querying for the run (strictest reading of PRD §6.5 / §20). When
    disabled, use an unreachable threshold so isolated 429s don't hard-stop
    (retries may still succeed).
    """
    from src.utils.rate_limit import BlockDetector

    return BlockDetector(stop_after=1 if stop_after else 1_000_000_000)
