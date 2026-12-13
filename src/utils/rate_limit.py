"""Async-friendly rate limiting and retry/backoff utilities.

PRD basis:
  * §6.5 NanoReview rate limiting — delays between external requests, stop
    when blocked, never aggressive.
  * §18 Performance — timeouts on all requests, retries: 3, backoff 10s/30s/60s.
  * §21.2 OLX adapter — polite pacing between page fetches.

Public API (what Modules 4-10 should use):

  RateLimiter(min_interval_seconds=..., clock=..., sleeper=...)
      Minimum-interval pacer shared per target site. Both sync and async:
          with limiter:                      # blocks until slot is free
              requests.get(...)
          async with limiter:                # awaits asyncio.sleep
              await client.get(...)
      Also: ``await limiter.acquire()`` / ``limiter.acquire_sync()``,
      ``limiter.wait_time()``, ``limiter.reset()``.
      Optional per-run cap: ``RateLimiter(..., max_calls=N)`` raises
      ``RateLimitExceeded`` after N calls (NanoReview "max_new_lookups_per_run").

  BlockDetector(on_block=...)               # PRD §6.5 "stop if blocked"
      detector.check(response.status_code) -> bool
      detector.is_blocked / detector.blocked_reason
      HTTP 403/409/429/503 => blocked; 429 Retry-After honoured via
      ``detector.retry_after_seconds``.

  exponential_backoff(attempt, base=..., factor=2, max_delay=..., jitter=False)
      -> delay seconds (pure function, testable).

  compute_backoff_delays(max_retries, schedule=None) -> list[float]
      Maps PRD RetryConfig.backoff_seconds ([10,30,60]) onto attempts.

  async def retry_async(fn, *, max_retries, delays, retry_on=(...),
                        block_detector=None, on_retry=None, sleep=None)
      Runs an async callable with the PRD retry loop; honours block detection
      (stops immediately, raising BlockedError) and logs via callback.

  @rate_limit(delay=3.0, limiter=None, max_retries=3, ...)
      Decorator combining pacing + retries for async functions.

Design notes:
  * No third-party deps (stdlib only) to keep the MVP lean.
  * Clock/sleeper are injectable so tests run without real waiting.
  * One RateLimiter instance per remote host (OLX vs NanoReview) — enforced by
    convention in the adapters, not here.
"""

from __future__ import annotations

import asyncio
import functools
import random
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

__all__ = [
    "RateLimiter",
    "RateLimitExceeded",
    "BlockedError",
    "RetryExhaustedError",
    "BlockDetector",
    "exponential_backoff",
    "compute_backoff_delays",
    "retry_async",
    "rate_limit",
]

T = TypeVar("T")


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class RateLimitExceeded(RuntimeError):
    """Raised when a per-run call budget (max_calls) is exhausted (§6.5)."""


class BlockedError(RuntimeError):
    """Raised when the remote host blocks us; callers must stop querying."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RetryExhaustedError(RuntimeError):
    """All retries failed; carries the last underlying exception."""

    def __init__(self, attempts: int, last_exception: BaseException | None) -> None:
        super().__init__(f"retry exhausted after {attempts} attempt(s): {last_exception!r}")
        self.attempts = attempts
        self.last_exception = last_exception


# --------------------------------------------------------------------------- #
# RateLimiter — minimum-interval pacer (leaky-bucket style)
# --------------------------------------------------------------------------- #
Clock = Callable[[], float]
Sleeper = Callable[[float], Any]  # returns float (sync) or Awaitable (async)


class RateLimiter:
    """Enforce a minimum interval between outbound requests to one target.

    Thread-safe for synchronous use; coroutine-safe for async use (an
    ``asyncio.Lock`` guards the async path, a ``threading.Lock`` the sync one).

    Args:
        min_interval_seconds: Required gap between consecutive request slots.
            Wire it to config values, e.g. ``source.delay_between_requests_seconds``
            or ``nanoreview.request_delay_seconds`` (PRD §6.5 example: 3s).
        max_calls: Optional hard cap of acquisitions per "run". After the cap,
            :class:`RateLimitExceeded` is raised (NanoReview
            ``max_new_lookups_per_run``). Call :meth:`reset` at run start.
        clock / sleeper: Injectable for deterministic tests.
    """

    def __init__(
        self,
        min_interval_seconds: float = 1.0,
        *,
        max_calls: int | None = None,
        clock: Clock = time.monotonic,
        sleeper: Sleeper | None = None,
    ) -> None:
        if min_interval_seconds < 0:
            raise ValueError("min_interval_seconds must be >= 0")
        if max_calls is not None and max_calls < 0:
            raise ValueError("max_calls must be >= 0 (or None for unlimited)")
        self.min_interval_seconds = float(min_interval_seconds)
        self.max_calls = max_calls
        self._clock = clock
        self._sleeper = sleeper
        self._last_slot: float | None = None
        self._calls_used = 0
        self._sync_lock = threading.Lock()
        self._async_lock: asyncio.Lock | None = None  # created lazily per loop

    # -- introspection -------------------------------------------------------
    @property
    def calls_used(self) -> int:
        return self._calls_used

    def remaining_calls(self) -> float | int:
        """Calls left before the cap trips (float('inf') when uncapped)."""
        if self.max_calls is None:
            return float("inf")
        return max(0, self.max_calls - self._calls_used)

    def wait_time(self) -> float:
        """Seconds that must elapse before the next slot is allowed (>=0)."""
        with self._sync_lock:
            return self._wait_time_locked()

    def _wait_time_locked(self) -> float:
        if self._last_slot is None:
            return 0.0
        due = self._last_slot + self.min_interval_seconds
        return max(0.0, due - self._clock())

    def hold(self) -> None:
        """Count now as the last request: the next one waits a full interval.

        For a new limiter on a target that another one has just paced.
        """
        with self._sync_lock:
            self._last_slot = self._clock()

    def reset(self) -> None:
        """Clear timing history and the call budget (start of each run)."""
        with self._sync_lock:
            self._last_slot = None
            self._calls_used = 0

    # -- budget --------------------------------------------------------------
    def _consume_budget_locked(self) -> None:
        if self.max_calls is not None and self._calls_used >= self.max_calls:
            raise RateLimitExceeded(
                f"per-run request cap reached ({self.max_calls}); "
                "stop querying this target (PRD §6.5)"
            )
        self._calls_used += 1

    # -- sync path -----------------------------------------------------------
    def acquire_sync(self) -> float:
        """Block until a slot is free; returns seconds actually waited."""
        with self._sync_lock:
            self._consume_budget_locked()
            waited = self._wait_time_locked()
            if waited > 0:
                time.sleep(waited)
            self._last_slot = self._clock()
            return waited

    # -- async path ----------------------------------------------------------
    def _get_async_lock(self) -> asyncio.Lock:
        # Lazily bind an asyncio.Lock to the running loop (Python 3.10+ safe).
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    async def acquire(self) -> float:
        """Await until a slot is free; returns seconds actually waited."""
        lock = self._get_async_lock()
        async with lock:
            with self._sync_lock:
                self._consume_budget_locked()
                waited = self._wait_time_locked()
            if waited > 0:
                await self._sleep_async(waited)
            with self._sync_lock:
                self._last_slot = self._clock()
            return waited

    async def _sleep_async(self, seconds: float) -> None:
        if self._sleeper is not None:
            result = self._sleeper(seconds)
            if asyncio.iscoroutine(result):
                await result
        else:
            await asyncio.sleep(seconds)

    # -- context managers ----------------------------------------------------
    def __enter__(self) -> "RateLimiter":
        self.acquire_sync()
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    async def __aenter__(self) -> "RateLimiter":
        await self.acquire()
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


# --------------------------------------------------------------------------- #
# Block detection (PRD §6.5 "stop querying if rate-limited or blocked")
# --------------------------------------------------------------------------- #
#: Status codes that mean "back off / stop" across OLX and NanoReview.
BLOCKING_STATUS_CODES = frozenset({403, 407, 409, 429, 503})
RATE_LIMITED_STATUS_CODES = frozenset({429, 503})


@dataclass
class BlockDetector:
    """Track block/rate-limit signals from HTTP responses.

    Usage in an adapter::

        detector = BlockDetector(stop_after=1)
        resp = await client.get(url)
        if detector.check(resp.status_code, getattr(resp, "headers", None)):
            break   # polite stop (never bypass protections, PRD §3.1)

    ``check`` accepts a status code plus optional mapping with ``Retry-After``.
    Once tripped, subsequent checks short-circuit to ``True`` until
    :meth:`reset`.
    """

    stop_after: int = 1
    on_block: Callable[["BlockDetector"], None] | None = None
    blocked: bool = False
    blocked_reason: str | None = None
    retry_after_seconds: float | None = None
    _hits: int = field(default=0, repr=False)

    def check(self, status_code: int, headers: dict[str, Any] | None = None) -> bool:
        """Return True if we must stop querying this target right now."""
        if self.blocked:
            return True
        if status_code in BLOCKING_STATUS_CODES:
            self._hits += 1
            self.retry_after_seconds = _parse_retry_after(headers)
            if self._hits >= self.stop_after:
                self.blocked = True
                self.blocked_reason = f"HTTP {status_code}" + (
                    f" (Retry-After {self.retry_after_seconds}s)"
                    if self.retry_after_seconds
                    else ""
                )
                if self.on_block is not None:
                    self.on_block(self)
            return self.blocked
        return False

    def reset(self) -> None:
        self.blocked = False
        self.blocked_reason = None
        self.retry_after_seconds = None
        self._hits = 0


def _parse_retry_after(headers: dict[str, Any] | None) -> float | None:
    if not headers:
        return None
    value = None
    for key, val in headers.items():
        if key.lower() == "retry-after":
            value = val
            break
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None  # HTTP-date form: treat as "unknown", caller uses backoff
    return max(0.0, seconds)


# --------------------------------------------------------------------------- #
# Backoff helpers (PRD §18: retries 3, backoff 10s/30s/60s)
# --------------------------------------------------------------------------- #
def exponential_backoff(
    attempt: int,
    *,
    base: float = 1.0,
    factor: float = 2.0,
    max_delay: float | None = 60.0,
    jitter: bool = False,
) -> float:
    """Delay before/after ``attempt`` (1-based). Pure and deterministic unless
    ``jitter=True`` (full jitter: uniform [0, delay])."""
    if attempt < 1:
        raise ValueError("attempt is 1-based and must be >= 1")
    if base < 0 or factor <= 0:
        raise ValueError("base must be >= 0 and factor > 0")
    delay = base * (factor ** (attempt - 1))
    if max_delay is not None:
        delay = min(delay, max_delay)
    if jitter and delay > 0:
        delay = random.uniform(0, delay)
    return delay


def compute_backoff_delays(
    max_retries: int,
    schedule: Sequence[float] | None = None,
) -> list[float]:
    """Delays for each *retry* (not the first attempt).

    If ``schedule`` is given (config ``retry.backoff_seconds``, e.g.
    [10, 30, 60]), it is truncated/padded to ``max_retries`` entries — the
    last entry repeats if more retries than scheduled delays. Otherwise falls
    back to :func:`exponential_backoff` with base 10, factor 3-ish default.
    """
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    if schedule is None:
        return [
            exponential_backoff(i + 1, base=10.0, factor=2.0, max_delay=60.0)
            for i in range(max_retries)
        ]
    sched = list(schedule)
    if not sched:
        raise ValueError("backoff schedule must contain at least one value")
    delays: list[float] = []
    for i in range(max_retries):
        delays.append(sched[i] if i < len(sched) else sched[-1])
    return delays


# --------------------------------------------------------------------------- #
# Retry loop
# --------------------------------------------------------------------------- #
AsyncFn = Callable[..., Awaitable[T]]


async def retry_async(
    fn: AsyncFn[T],
    *args: Any,
    max_retries: int = 3,
    delays: Sequence[float] | None = None,
    retry_on: tuple[type[BaseException], ...] = (Exception,),
    block_detector: BlockDetector | None = None,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> T:
    """Call ``fn`` up to ``1 + max_retries`` times with fixed backoff delays.

    * Retries only exceptions matching ``retry_on``; anything else propagates.
    * If a :class:`BlockDetector` reports blocked (via a raised
      :class:`BlockedError` or its flag set inside ``fn``), we stop
      immediately — no hammering a host that said no (PRD §6.5/§3.1).
    * ``on_retry(attempt, exc, delay)`` lets callers log each retry (§17).
    * ``sleep`` is injectable for fast tests.
    """
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    schedule = list(delays) if delays is not None else compute_backoff_delays(max_retries)
    _sleep = sleep or asyncio.sleep

    attempt = 0
    last_exc: BaseException | None = None
    while attempt <= max_retries:
        if block_detector is not None and block_detector.blocked:
            raise BlockedError(
                f"target blocked ({block_detector.blocked_reason}); stopping run"
            )
        try:
            return await fn(*args, **kwargs)
        except BlockedError:
            raise  # never retry against a host that blocked us
        except retry_on as exc:  # noqa: PERF203 - control flow by design
            last_exc = exc
            if attempt >= max_retries:
                break
            delay = schedule[attempt] if attempt < len(schedule) else schedule[-1]
            if block_detector is not None and block_detector.retry_after_seconds:
                delay = max(delay, block_detector.retry_after_seconds)
            if on_retry is not None:
                on_retry(attempt + 1, exc, delay)
            await _sleep(delay)
            attempt += 1
    raise RetryExhaustedError(attempt + 1, last_exc)


# --------------------------------------------------------------------------- #
# Decorator
# --------------------------------------------------------------------------- #
def rate_limit(
    delay: float = 0.0,
    *,
    limiter: RateLimiter | None = None,
    max_retries: int = 0,
    retry_on: tuple[type[BaseException], ...] = (Exception,),
    backoff_schedule: Sequence[float] | None = None,
) -> Callable[[AsyncFn[T]], AsyncFn[T]]:
    """Decorator: pace an async function, optionally with PRD retries.

    ``@rate_limit(delay=3)`` creates its own private pacer; pass a shared
    ``limiter`` when several functions hit the same host (OLX pages, NanoReview
    lookups) so they respect one global interval.
    """
    if delay < 0:
        raise ValueError("delay must be >= 0")

    def decorator(fn: AsyncFn[T]) -> AsyncFn[T]:
        shared = limiter if limiter is not None else RateLimiter(delay)

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            await shared.acquire()
            if max_retries == 0:
                return await fn(*args, **kwargs)
            return await retry_async(
                fn,
                *args,
                max_retries=max_retries,
                delays=backoff_schedule
                if backoff_schedule is not None
                else compute_backoff_delays(max_retries),
                retry_on=retry_on,
                **kwargs,
            )

        wrapper.rate_limiter = shared  # type: ignore[attr-defined]
        return wrapper

    return decorator
