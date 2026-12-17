"""Unit tests for src/utils/logger.py and src/utils/rate_limit.py.

These utilities are blocking dependencies for the OLX adapter: every
external request must be paced/retried via
rate_limit.py, and every module logs through get_logger().
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

import pytest

from src.utils import logger as app_logger
from src.utils import rate_limit as rl
from src.utils.logger import (
    APP_LOGGER_NAME,
    LOG_FILENAME,
    LogJsonFormatter,
    get_logger,
    setup_logging,
    shutdown_logging,
)
from src.utils.rate_limit import (
    BlockedError,
    BlockDetector,
    RateLimiter,
    RateLimitExceeded,
    RetryExhaustedError,
    compute_backoff_delays,
    exponential_backoff,
    rate_limit,
    retry_async,
)


# =========================================================================== #
# Logger
# =========================================================================== #
class FakeLoggingConfig:
    """Duck-typed stand-in for src.config.LoggingConfig."""

    def __init__(self, level="DEBUG", directory="logs", console_output=True):
        self.level = level
        self.directory = directory
        self.console_output = console_output


@pytest.fixture()
def fresh_logging(tmp_path: Path):
    """Configure the app logger into tmp_path, fully torn down afterwards."""
    shutdown_logging()
    yield tmp_path
    shutdown_logging()
    # Clean any loggers created during the test so other files stay isolated.
    for name in list(logging.Logger.manager.loggerDict):
        if name == APP_LOGGER_NAME or name.startswith(APP_LOGGER_NAME + "."):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                lg.removeHandler(h)


def _read_log_lines(log_dir: Path) -> list[dict]:
    path = log_dir / LOG_FILENAME
    assert path.exists(), f"expected rotating log file at {path}"
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


class TestLogger:
    def test_get_logger_namespacing(self, fresh_logging):
        setup_logging(FakeLoggingConfig(console_output=False),
                      log_dir_override=fresh_logging)
        lg = get_logger("parser")
        assert lg.name == f"{APP_LOGGER_NAME}.parser"
        top = get_logger(APP_LOGGER_NAME)
        assert top.name == APP_LOGGER_NAME

    def test_get_logger_rejects_empty_name(self):
        with pytest.raises(ValueError):
            get_logger("   ")

    def test_console_format_contains_timestamp_level_module(self, fresh_logging, capsys):
        setup_logging(FakeLoggingConfig(level="INFO"),
                      log_dir_override=fresh_logging)
        get_logger("scheduler").info("run started")
        err = capsys.readouterr().err
        # "ts | LEVEL | name | message" — timestamp + level + module name.
        assert "| INFO     | olx_tracker.scheduler | run started" in err
        # Timestamp looks like YYYY-MM-DD HH:MM:SS
        ts = err.split("|")[0].strip()
        assert len(ts) == len("2026-11-03 12:34:56")
        int(ts[:4])  # parses as a year

    def test_file_handler_writes_json_lines_with_extras(self, fresh_logging):
        setup_logging(FakeLoggingConfig(level="DEBUG", console_output=False),
                      log_dir_override=fresh_logging)
        lg = get_logger("scheduler")
        lg.debug("ad page read", extra={"listing": "12345", "pages_left": 29})
        try:
            raise ValueError("boom")
        except ValueError:
            lg.error("lookup failed", exc_info=True)

        records = _read_log_lines(fresh_logging)
        assert len(records) == 2
        first, second = records
        assert first["level"] == "DEBUG"
        assert first["logger"] == f"{APP_LOGGER_NAME}.scheduler"
        assert first["module"] == "test_utils"
        assert first["function"] == "test_file_handler_writes_json_lines_with_extras"
        assert first["message"] == "ad page read"
        assert first["listing"] == "12345" and first["pages_left"] == 29
        assert "timestamp" in first and first["timestamp"].endswith("+00:00")
        assert second["level"] == "ERROR"
        assert "ValueError: boom" in second["exc_info"]

    def test_level_filtering_from_config(self, fresh_logging):
        setup_logging(FakeLoggingConfig(level="WARNING", console_output=False),
                      log_dir_override=fresh_logging)
        lg = get_logger("storage")
        lg.info("ignored")
        lg.warning("kept")
        records = _read_log_lines(fresh_logging)
        assert [r["message"] for r in records] == ["kept"]

    def test_setup_is_idempotent_and_force_reconfigures(self, fresh_logging):
        cfg = FakeLoggingConfig(console_output=False)
        app1 = setup_logging(cfg, log_dir_override=fresh_logging)
        handler_count = len(app1.handlers)
        app2 = setup_logging(cfg, log_dir_override=fresh_logging)
        assert app2.handlers == app1.handlers and handler_count == 1
        app3 = setup_logging(cfg, force=True, log_dir_override=fresh_logging)
        assert len(app3.handlers) == 1  # not doubled after force

    def test_console_output_disabled(self, fresh_logging, capsys):
        setup_logging(FakeLoggingConfig(console_output=False),
                      log_dir_override=fresh_logging)
        get_logger("notifier").info("silent")
        captured = capsys.readouterr()
        assert captured.err == "" and captured.out == ""
        assert len(_read_log_lines(fresh_logging)) == 1

    def test_does_not_touch_global_root_logger(self, fresh_logging):
        root = logging.getLogger("")
        before = list(root.handlers)
        setup_logging(FakeLoggingConfig(console_output=False),
                      log_dir_override=fresh_logging)
        assert root.handlers == before
        assert logging.getLogger(APP_LOGGER_NAME).propagate is False

    def test_module_loggers_reach_the_log_file(self, fresh_logging):
        early = get_logger("early_bird")  # fetched before setup, as on import
        setup_logging(FakeLoggingConfig(console_output=False),
                      log_dir_override=fresh_logging)
        early.info("one")
        logging.getLogger("src.services.scheduler").info("two")
        assert [r["message"] for r in _read_log_lines(fresh_logging)] == ["one", "two"]

    def test_request_urls_are_not_logged(self, fresh_logging):
        """httpx logs every request URL at INFO."""
        setup_logging(FakeLoggingConfig(console_output=False),
                      log_dir_override=fresh_logging)
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)

    def test_unwritable_directory_degrades_to_console(self, tmp_path, capsys):
        blocker = tmp_path / "afile"
        blocker.write_text("not a dir")
        app = setup_logging(
            FakeLoggingConfig(console_output=True),
            force=True,
            log_dir_override=blocker / "sub",  # mkdir fails -> OSError
        )
        kinds = [type(h).__name__ for h in app.handlers]
        assert "StreamHandler" in kinds and "RotatingFileHandler" not in kinds
        shutdown_logging()

    def test_json_formatter_handles_non_serializable_extra(self):
        record = logging.LogRecord(
            "t", logging.INFO, "p", 1, "msg", None, None
        )
        record.weird = object()
        payload = json.loads(LogJsonFormatter().format(record))
        assert payload["weird"].startswith("<object")


# =========================================================================== #
# Rate limiter
# =========================================================================== #
class FakeClock:
    def __init__(self, now: float = 0.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class RecordingSleeper:
    def __init__(self, clock: FakeClock | None = None):
        self.calls: list[float] = []
        self.clock = clock

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.clock is not None:
            self.clock.advance(seconds)


class TestRateLimiterConstruction:
    def test_rejects_negative_interval(self):
        with pytest.raises(ValueError):
            RateLimiter(-1)

    def test_rejects_negative_max_calls(self):
        with pytest.raises(ValueError):
            RateLimiter(1.0, max_calls=-5)


class TestRateLimiterSync:
    def test_first_call_free_second_paced(self):
        clock = FakeClock()
        lim = RateLimiter(3.0, clock=clock)
        assert lim.acquire_sync() == 0.0
        clock.advance(1.0)
        # Immediate second call would violate the interval; use wait_time.
        assert lim.wait_time() == pytest.approx(2.0)

    def test_enforces_real_wall_clock_delay(self):
        """Without injected clocks, consecutive acquires really are spaced."""
        lim = RateLimiter(0.05)
        t0 = time.monotonic()
        lim.acquire_sync()
        lim.acquire_sync()
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.05, "sync acquire must block until interval elapses"

    def test_context_manager_blocks_until_slot(self):
        lim = RateLimiter(0.05)
        lim.acquire_sync()
        t0 = time.monotonic()
        with lim:
            pass
        assert time.monotonic() - t0 >= 0.05


class TestRateLimiterAsync:
    @pytest.mark.asyncio
    async def test_acquire_awaits_injected_sleeper_for_exact_gap(self):
        clock = FakeClock(100.0)
        sleeper = RecordingSleeper(clock)
        lim = RateLimiter(3.0, clock=clock, sleeper=sleeper)
        waited = await lim.acquire()
        assert waited == 0.0 and sleeper.calls == []
        clock.advance(1.0)  # only 1s passed -> must wait remaining 2s
        waited = await lim.acquire()
        assert waited == pytest.approx(2.0)
        assert sleeper.calls == [pytest.approx(2.0)]
        # Third immediate call waits the full interval again.
        waited = await lim.acquire()
        assert waited == pytest.approx(3.0)

    @pytest.mark.asyncio
    async def test_a_request_can_keep_its_own_gap(self):
        clock = FakeClock(100.0)
        sleeper = RecordingSleeper(clock)
        lim = RateLimiter(5.0, clock=clock, sleeper=sleeper)
        await lim.acquire()
        clock.advance(1.0)
        assert await lim.acquire(2.0) == pytest.approx(1.0)  # 2 s after the previous one
        assert await lim.acquire() == pytest.approx(5.0)  # back to the usual gap

    @pytest.mark.asyncio
    async def test_async_context_manager(self):
        clock = FakeClock()
        sleeper = RecordingSleeper(clock)
        lim = RateLimiter(2.0, clock=clock, sleeper=sleeper)
        async with lim:
            pass
        async with lim:
            pass
        assert sleeper.calls == [pytest.approx(2.0)]

    @pytest.mark.asyncio
    async def test_concurrent_tasks_are_serialised(self):
        """Two coroutines hitting the limiter must not both go at t=0."""
        clock = FakeClock()
        sleeper = RecordingSleeper(clock)
        lim = RateLimiter(1.0, clock=clock, sleeper=sleeper)

        async def worker():
            await lim.acquire()

        await asyncio.gather(worker(), worker())
        assert sleeper.calls == [pytest.approx(1.0)]  # exactly one delay total

    @pytest.mark.asyncio
    async def test_real_asyncio_sleep_enforces_spacing(self):
        lim = RateLimiter(0.05)
        t0 = time.monotonic()
        await lim.acquire()
        await lim.acquire()
        assert time.monotonic() - t0 >= 0.05


class TestRateLimiterBudget:
    def test_max_calls_cap_raises_after_budget(self):
        clock = FakeClock()
        lim = RateLimiter(0.0, max_calls=2, clock=clock)
        lim.acquire_sync()
        lim.acquire_sync()
        assert lim.remaining_calls() == 0
        with pytest.raises(RateLimitExceeded):
            lim.acquire_sync()

    @pytest.mark.asyncio
    async def test_reset_refills_budget_and_timing(self):
        clock = FakeClock()
        sleeper = RecordingSleeper(clock)
        lim = RateLimiter(5.0, max_calls=1, clock=clock, sleeper=sleeper)
        await lim.acquire()
        with pytest.raises(RateLimitExceeded):
            await lim.acquire()
        lim.reset()
        assert lim.remaining_calls() == 1
        assert await lim.acquire() == 0.0  # timing history cleared too


# =========================================================================== #
# Backoff helpers (PRD §18: retries 3, backoff 10s/30s/60s)
# =========================================================================== #
class TestBackoff:
    def test_exponential_sequence_and_cap(self):
        assert exponential_backoff(1, base=10, factor=2) == 10
        assert exponential_backoff(2, base=10, factor=2) == 20
        assert exponential_backoff(3, base=10, factor=2) == 40
        assert exponential_backoff(10, base=10, factor=2, max_delay=60) == 60

    def test_jitter_stays_within_bounds(self):
        for _ in range(50):
            d = exponential_backoff(3, base=10, factor=2, jitter=True)
            assert 0 <= d <= 40

    def test_validates_inputs(self):
        with pytest.raises(ValueError):
            exponential_backoff(0)
        with pytest.raises(ValueError):
            exponential_backoff(1, base=-1)

    def test_compute_backoff_matches_prd_schedule(self):
        assert compute_backoff_delays(3, schedule=[10, 30, 60]) == [10, 30, 60]

    def test_compute_backoff_truncates_and_pads(self):
        assert compute_backoff_delays(2, schedule=[10, 30, 60]) == [10, 30]
        assert compute_backoff_delays(5, schedule=[10, 30, 60]) == [10, 30, 60, 60, 60]

    def test_compute_backoff_defaults_are_exponential(self):
        delays = compute_backoff_delays(3)
        assert delays == [10, 20, 40]

    def test_invalid_args(self):
        with pytest.raises(ValueError):
            compute_backoff_delays(-1)
        with pytest.raises(ValueError):
            compute_backoff_delays(2, schedule=[])


# =========================================================================== #
# Block detector (PRD §6.5 stop-on-block)
# =========================================================================== #
class TestBlockDetector:
    @pytest.mark.parametrize("code", [403, 429, 503])
    def test_blocking_codes_trip_immediately(self, code):
        det = BlockDetector()
        assert det.check(code) is True
        assert det.blocked and det.blocked_reason.startswith(f"HTTP {code}")
        # stays blocked until reset
        assert det.check(200) is True

    def test_ok_codes_do_not_trip(self):
        det = BlockDetector()
        assert det.check(200) is False and det.check(404) is False
        assert not det.blocked

    def test_retry_after_header_parsed(self):
        det = BlockDetector()
        det.check(429, {"Retry-After": "120"})
        assert det.retry_after_seconds == 120.0
        assert "(Retry-After 120.0s)" in det.blocked_reason

    def test_stop_after_threshold_and_callback(self):
        seen = []
        det = BlockDetector(stop_after=2, on_block=lambda d: seen.append(d.blocked_reason))
        assert det.check(403) is False   # first hit tolerated
        assert det.check(403) is True    # second trips
        assert seen == ["HTTP 403"]
        det.reset()
        assert not det.blocked and det.check(200) is False


# =========================================================================== #
# retry_async
# =========================================================================== #
class TestRetryAsync:
    @pytest.mark.asyncio
    async def test_success_first_try_no_sleep(self):
        sleeps: list[float] = []

        async def ok(x):
            return x * 2

        assert await retry_async(ok, 21, sleep=lambda s: sleeps.append(s) or _noop()) == 42
        assert sleeps == []

    @pytest.mark.asyncio
    async def test_retries_then_succeeds_with_prd_delays(self):
        events: list[tuple[int, float]] = []
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("network blip")
            return "ok"

        async def fake_sleep(s):
            events.append((calls["n"], s))

        result = await retry_async(
            flaky, max_retries=3, delays=[10, 30, 60],
            retry_on=(TimeoutError,), sleep=fake_sleep,
        )
        assert result == "ok" and calls["n"] == 3
        assert events == [(1, 10), (2, 30)]  # PRD backoff applied between tries

    @pytest.mark.asyncio
    async def test_exhausted_raises_with_last_exception(self):
        async def always_fails():
            raise ConnectionResetError("olx unreachable")

        with pytest.raises(RetryExhaustedError) as ei:
            await retry_async(always_fails, max_retries=2, delays=[0, 0],
                              retry_on=(ConnectionResetError,),
                              sleep=_noop_coro)
        assert ei.value.attempts == 3
        assert isinstance(ei.value.last_exception, ConnectionResetError)

    @pytest.mark.asyncio
    async def test_non_matching_exception_propagates_immediately(self):
        calls = {"n": 0}

        async def boom():
            calls["n"] += 1
            raise KeyError("bug, not transient")

        with pytest.raises(KeyError):
            await retry_async(boom, max_retries=3, delays=[0, 0, 0],
                              retry_on=(TimeoutError,), sleep=_noop_coro)
        assert calls["n"] == 1

    @pytest.mark.asyncio
    async def test_blocked_error_never_retried(self):
        calls = {"n": 0}

        async def blocked():
            calls["n"] += 1
            raise BlockedError("403 from the site")

        with pytest.raises(BlockedError):
            await retry_async(blocked, max_retries=3, delays=[0, 0, 0],
                              sleep=_noop_coro)
        assert calls["n"] == 1  # stopped querying immediately (§6.5)

    @pytest.mark.asyncio
    async def test_pre_existing_block_short_circuits(self):
        det = BlockDetector()
        det.check(403)

        async def should_not_run():
            raise AssertionError("must not be called once blocked")

        with pytest.raises(BlockedError):
            await retry_async(should_not_run, block_detector=det, sleep=_noop_coro)

    @pytest.mark.asyncio
    async def test_transient_rate_limit_backs_off_then_succeeds(self):
        """429-with-Retry-After that we back off for is transient: retry."""
        det = BlockDetector(stop_after=3)  # tolerate a single polite 429
        slept: list[float] = []

        async def failing_once():
            if not slept:
                det.check(429, {"Retry-After": "45"})
                raise TimeoutError("limited")
            return "done"

        async def fake_sleep(s):
            slept.append(s)

        assert await retry_async(failing_once, max_retries=2, delays=[10, 30],
                                 block_detector=det, sleep=fake_sleep) == "done"
        assert slept == [45]  # honoured server's Retry-After over our 10s plan

    @pytest.mark.asyncio
    async def test_hard_block_never_retried_even_with_retry_after(self):
        """A tripped detector (e.g. 403) stops the run immediately (§6.5)."""
        det = BlockDetector()
        det.check(429, {"Retry-After": "45"})  # stop_after=1 -> blocked now

        async def should_not_run():
            raise AssertionError("must not be called once blocked")

        with pytest.raises(BlockedError):
            await retry_async(should_not_run, max_retries=3, delays=[0, 0, 0],
                              block_detector=det, sleep=_noop_coro)

    @pytest.mark.asyncio
    async def test_on_retry_callback_invoked(self):
        logged = []

        async def fail_once():
            if not logged:
                raise TimeoutError("blip")
            return 1

        await retry_async(fail_once, max_retries=1, delays=[10],
                          on_retry=lambda attempt, exc, delay: logged.append((attempt, delay)),
                          sleep=_noop_coro)
        assert logged == [(1, 10)]


# =========================================================================== #
# rate_limit decorator
# =========================================================================== #
class TestRateLimitDecorator:
    @pytest.mark.asyncio
    async def test_paces_calls_via_shared_limiter(self):
        clock = FakeClock()
        sleeper = RecordingSleeper(clock)
        lim = RateLimiter(3.0, clock=clock, sleeper=sleeper)

        @rate_limit(delay=3.0, limiter=lim)
        async def fetch(n):
            return n

        await fetch(1)
        await fetch(2)
        assert sleeper.calls == [pytest.approx(3.0)]
        assert lim.min_interval_seconds == 3.0

    @pytest.mark.asyncio
    async def test_own_limiter_created_when_none_passed(self):
        @rate_limit(delay=2.5)
        async def f():
            return "v"

        assert await f() == "v"
        assert f.rate_limiter.min_interval_seconds == 2.5  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_decorator_with_retries(self):
        attempts = {"n": 0}

        @rate_limit(delay=0.0, max_retries=2, backoff_schedule=[0, 0])
        async def unstable():
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise TimeoutError("retry me")
            return "recovered"

        assert await unstable() == "recovered"
        assert attempts["n"] == 2

    def test_negative_delay_rejected(self):
        with pytest.raises(ValueError):
            rate_limit(delay=-1)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
async def _noop() -> None:
    return None


async def _noop_coro(_seconds: float) -> None:
    return None
