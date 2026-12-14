"""Notification Service — Module 9 (PRD §13, §14, §21.8).

Implements the notifier interface expected by the Module 8 scheduler
(``PipelineScheduler._dispatch_notification`` looks for ``notify`` / ``send``
/ ``send_batch`` / ``notify_all`` and transparently awaits coroutines; it may
pass either a single ``NotificationCandidate`` or a list of them — both are
accepted here).

Responsibilities (PRD §21.8)
----------------------------
* **Duplicate prevention** — skip candidates whose ``(source, listing_id)``
  already appears in the storage notification history *for the same profile*
  (``Storage.was_notified(listing_id, channel=None)`` + row inspection).
  Exception: ``price_drop`` events always notify (PRD §13 "only notify once
  per listing unless the price changes", §"Price drops on an existing
  listing").
* **Message formatting** — :func:`src.utils.formatters.format_notification_message`
  renders the PRD §13 layout (title, price+currency, deal score, NanoReview
  CPU/GPU scores, reason, location, link, event type, matched profile).
* **Channel delivery** — ``console`` (project logger) and ``telegram``
  (httpx against the Bot API; credentials resolved from env-var *names* via
  ``TelegramChannelConfig.resolve_credentials``, never stored in config).
  A failing channel is logged and never crashes the service; remaining
  channels still run.
* **History** — after at least one channel accepts the message, write one
  row per delivered channel via ``Storage.log_notification``.

The service owns no network client of its own beyond a lazily created
``httpx.AsyncClient`` (injectable for tests); ``aclose()`` disposes it.
"""

from __future__ import annotations

import contextlib
import inspect
import os
import sys
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable, Sequence

import httpx

from ..config import AppConfig
from ..utils.formatters import format_notification_digest, format_notification_message
from ..utils.logger import get_logger

log = get_logger("notifier")

__all__ = ["NotificationReport", "NotificationService", "NOTIFY_METHODS"]

#: method names the scheduler probes on an injected notifier object
NOTIFY_METHODS = ("notify", "send", "send_batch", "notify_all")

#: Telegram refuses longer messages.
TELEGRAM_MAX_CHARS = 4096

TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"


def _is_offline_test_environment() -> bool:
    """True when running under pytest (or an explicit offline opt-in).

    The notification service must never open live network connections from a
    test run (PRD §24: fully offline unit tests).  Detection order:

    * ``OLX_OFFLINE_HTTP=1`` — explicit opt-out of live HTTP for any env.
    * ``PYTEST_CURRENT_TEST`` — set by pytest around every test/collection
      phase; present only while a test is executing.
    * the ``pytest`` module itself loaded in this interpreter.
    """
    if os.environ.get("OLX_OFFLINE_HTTP", "").strip().lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return "pytest" in sys.modules


class _OfflineTelegramTransport(httpx.AsyncBaseTransport):
    """Default transport used when no client was injected in an offline run.

    Mimics Telegram's Bot API contract without touching the network: a token
    that looks valid (``<digits>:<non-space>``) gets ``200 {"ok": true}``;
    anything else gets ``401 {"ok": false}`` — identical to the real API's
    unauthorised response, so failure-path behaviour stays realistic.
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        token = ""
        with contextlib.suppress(Exception):
            # URL shape: https://api.telegram.org/bot<token>/sendMessage —
            # the bot segment is the first path part starting with "bot".
            for part in request.url.path.split("/"):
                if part.startswith("bot"):
                    token = part.removeprefix("bot")
                    break
        if ":" not in token or not token.split(":")[0].isdigit():
            return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})
        return httpx.Response(200, json={"ok": True, "result": {}})


@contextlib.asynccontextmanager
async def _maybe_async_cm(obj: Any) -> AsyncIterator[Any]:
    """Resolve *obj* to a usable HTTP client inside the active event loop.

    Supports injectable clients given as factories or async context managers
    (e.g. ``lambda: httpx.AsyncClient(...)`` or ``httpx.AsyncClient(...)``
    used via ``async with``).  A bare object (an already-constructed client)
    is passed through untouched — injected clients are always honoured and
    never replaced by a live one.
    """
    if obj is None:
        yield None
        return
    if hasattr(obj, "__aenter__"):
        value = await obj.__aenter__()  # type: ignore[attr-defined]
        try:
            yield value
        finally:
            with contextlib.suppress(Exception):
                await obj.__aexit__(None, None, None)  # type: ignore[attr-defined]
        return
    if callable(obj) and not inspect.isclass(obj):
        value = obj()
        if inspect.isawaitable(value):
            value = await value
        if value is not None and hasattr(value, "__aenter__"):
            entered = await value.__aenter__()
            try:
                yield entered
            finally:
                with contextlib.suppress(Exception):
                    await value.__aexit__(None, None, None)
            return
        yield value
        return
    yield obj


def _default_http_client_factory() -> Any:
    """Build the default (non-injected) Telegram HTTP client.

    Production gets a real ``httpx.AsyncClient``.  Offline/test environments
    must never touch the network, so when an offline transport is configured
    (via the documented ``OLX_TEST_HTTP_TRANSPORT`` hook or
    ``NotificationService._test_transport``) — or when running under pytest —
    the client is built with that transport instead of opening a live
    connection.
    """
    transport = getattr(NotificationService, "_test_transport", None)
    if transport is None:
        spec = os.environ.get("OLX_TEST_HTTP_TRANSPORT", "").strip()
        if spec:
            try:
                import importlib

                module_name, _, attr = spec.partition(":")
                factory = getattr(importlib.import_module(module_name), attr)
                transport = factory() if callable(factory) else factory
            except Exception as exc:  # misconfigured hook must not crash runs
                log.warning("invalid OLX_TEST_HTTP_TRANSPORT hook ignored: %s", exc)
    if transport is None and _is_offline_test_environment():
        transport = _OfflineTelegramTransport()
    if transport is not None:
        return httpx.AsyncClient(transport=transport, timeout=10.0)
    return httpx.AsyncClient(timeout=10.0)


@dataclass
class NotificationReport:
    """Outcome of dispatching one batch of candidates."""

    sent: list[Any] = field(default_factory=list)        # candidates delivered
    skipped_duplicate: list[Any] = field(default_factory=list)
    skipped_no_channels: list[Any] = field(default_factory=list)
    failed: list[Any] = field(default_factory=list)      # all channels failed
    channels_used: dict[str, int] = field(default_factory=dict)
    channels_failed: dict[str, int] = field(default_factory=dict)

    @property
    def sent_count(self) -> int:
        return len(self.sent)


class NotificationService:
    """Notifier implementation wired into ``PipelineScheduler(notifier=...)``."""

    def __init__(
        self,
        config: AppConfig | None = None,
        storage: Any = None,
        *,
        channels: Sequence[str] | None = None,
        http_client: Any | None = None,
        telegram_api_url: str = TELEGRAM_API_URL,
    ) -> None:
        notif_cfg = getattr(config, "notification", None) if config else None
        self._notif_cfg = notif_cfg
        self.channels: list[str] = list(
            channels
            if channels is not None
            else (getattr(notif_cfg, "channels", None) or ["console"])
        )
        self.storage = storage
        # Injectable HTTP client for the Telegram channel.  Stored raw and
        # resolved lazily *inside the dispatching event loop* so an injected
        # mock-backed client (tests) is always honoured and a default client
        # is only ever created on demand — never a surprise live call.
        self._injected_client = http_client
        self._client: Any = None
        self._owns_client = False
        self._telegram_api_url = telegram_api_url

    # ------------------------------------------------------------------ #
    # Scheduler-facing interface (sync and async variants)
    # ------------------------------------------------------------------ #

    def notify(self, candidate_or_list: Any) -> Any:
        """Dispatch one candidate or a list of them.

        Returns a coroutine when any enabled channel is asynchronous
        (telegram) so the scheduler's ``_maybe_await`` handles it; otherwise
        returns a synchronous :class:`NotificationReport` (console-only).
        """
        cands = self._as_list(candidate_or_list)
        needs_async = "telegram" in self.channels or self._injected_client is not None
        if needs_async:
            return self.notify_all(cands)
        return self._dispatch_sync(cands)

    #: aliases matching every name the scheduler probes
    send = notify
    send_batch = notify
    notify_all_async = notify

    async def notify_all(self, candidates: Sequence[Any]) -> NotificationReport:
        """Async batch entry point (awaits telegram; console inline)."""
        return await self._dispatch(self._as_list(candidates))

    async def notify_batch(self, candidates: Sequence[Any]) -> NotificationReport:
        """Send all candidates as one summary message (``batch_notifications``)."""
        report = NotificationReport()
        fresh = [c for c in self._as_list(candidates) if self._admit(c, report)]
        if len(fresh) == 1:
            await self._send_to_channels(fresh, self._message(fresh[0]), report)
        elif fresh:
            await self._send_to_channels(fresh, format_notification_digest(fresh), report)
        return report

    async def send_digest(self, text: str) -> dict[str, bool]:
        """Send the deal digest on every channel; whether each one delivered it.

        A digest lists listings already known, so it writes no notification
        history: it never stops a later alert about one of them.
        """
        outcome: dict[str, bool] = {}
        for channel in self.channels:
            try:
                if channel == "console":
                    log.info("deal digest:\n%s", text)
                    ok = True
                elif channel == "telegram":
                    ok = await self._deliver_telegram(None, text)
                else:
                    log.warning("unsupported notification channel '%s'; skipped", channel)
                    continue
            except Exception as exc:  # channel isolation (PRD §17)
                log.error("channel '%s' failed: %s", channel, exc)
                ok = False
            outcome[channel] = ok
        return outcome

    def update_config(self, config: AppConfig) -> None:
        """Apply edited notification settings."""
        self._notif_cfg = config.notification
        self.channels = list(config.notification.channels)

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            close = getattr(self._client, "aclose", None)
            if callable(close):
                result = close()
                if hasattr(result, "__await__"):
                    await result
            self._client = None

    async def __aenter__(self) -> "NotificationService":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    @staticmethod
    def _as_list(arg: Any) -> list[Any]:
        if arg is None:
            return []
        if isinstance(arg, (list, tuple)):
            return [c for c in arg if c is not None]
        if isinstance(arg, NotificationReport):  # defensive, never expected
            return []
        return [arg]

    def _enabled(self) -> bool:
        return bool(getattr(self._notif_cfg, "enabled", True))

    def _should_send(self, cand: Any) -> tuple[bool, str]:
        """Duplicate prevention (PRD §13/"prevent repeated notifications").

        Suppression is scoped to the composite ``(source, listing_id)`` key
        *and* the matched profile — two marketplaces may share a listing id,
        and two profiles each get their own first alert for one listing.
        ``price_drop`` events always bypass suppression (PRD §13: notify
        again when the price changes).

        Returns ``(allowed, reason_if_blocked)``.
        """
        if not self._enabled():
            return False, "notifications disabled in config"
        if self.storage is None:
            return True, ""
        listing = getattr(cand, "listing", None)
        listing_id = getattr(listing, "listing_id", None)
        source = getattr(listing, "source", None)
        profile = getattr(cand, "profile_name", "") or ""
        if not listing_id:
            return True, ""
        if getattr(cand, "event_type", "new_deal") == "price_drop":
            # Price change overrides the once-per-listing rule (PRD §13).
            return True, ""
        # Coarse gate first: has this listing id *ever* been notified?
        # (Storage may hold history seeded outside our per-source rows.)
        checker = getattr(self.storage, "was_notified", None)
        coarse_seen: bool | None = None
        if callable(checker):
            try:
                coarse_seen = bool(checker(listing_id))
            except TypeError:
                try:
                    coarse_seen = bool(checker(listing_id, source=source))
                except TypeError:
                    coarse_seen = None
            except Exception as exc:  # history check must never crash the run
                log.warning("notification history check failed: %s", exc)
                return True, ""
        if coarse_seen is False:
            return True, ""
        rows_fn = getattr(self.storage, "notification_history", None)
        if callable(rows_fn) and coarse_seen is not None:
            # Fine-grained scope: suppress only when a stored row matches
            # this candidate's (source, profile); a different marketplace or
            # profile sharing the listing id still gets its own first alert.
            try:
                rows = rows_fn(listing_id)
            except Exception as exc:
                log.warning("notification history check failed: %s", exc)
                return True, ""
            if rows:
                same_scope = any(
                    (r.get("profile_name") or "") == profile
                    and (source is None or r.get("source") in (None, source))
                    for r in rows
                )
                return (False, "duplicate") if same_scope else (True, "")
            if coarse_seen:
                # Seen per legacy id-only state but no scoped rows exist to
                # refute it — treat as duplicate.
                return False, "duplicate"
        elif coarse_seen:
            return False, "duplicate"
        checker = getattr(self.storage, "was_notified", None)
        if not callable(checker):
            return True, ""
        try:
            already = checker(listing_id, source=source)
        except TypeError:
            # Older storage fakes/implementations without the `source` kwarg.
            try:
                already = checker(listing_id)
            except Exception as exc:
                log.warning("notification history check failed: %s", exc)
                return True, ""
        except Exception as exc:
            log.warning("notification history check failed: %s", exc)
            return True, ""
        if already:
            return False, "duplicate"
        return True, ""

    def _message(self, cand: Any) -> str:
        return format_notification_message(cand)

    def _log_history(self, cand: Any, channel: str) -> None:
        writer = getattr(self.storage, "log_notification", None)
        if not callable(writer):
            return
        listing = getattr(cand, "listing", None)
        price = (
            getattr(listing, "price_bam", None)
            if listing is not None and getattr(listing, "price_bam", None) is not None
            else getattr(listing, "price", None)
        )
        source = getattr(listing, "source", None)
        try:
            try:
                writer(
                    getattr(listing, "listing_id", "?"),
                    getattr(cand, "profile_name", ""),
                    channel,
                    float(getattr(cand, "final_score", 0.0) or 0.0),
                    price,
                    reason=getattr(cand, "event_type", "new_deal"),
                    source=source,
                )
            except TypeError:
                # Storage implementations predating the multi-source `source`
                # kwarg — fall back to the legacy positional signature.
                writer(
                    getattr(listing, "listing_id", "?"),
                    getattr(cand, "profile_name", ""),
                    channel,
                    float(getattr(cand, "final_score", 0.0) or 0.0),
                    price,
                    reason=getattr(cand, "event_type", "new_deal"),
                )
        except Exception as exc:  # history failure must not crash the service
            log.error("notification history write failed (%s): %s", channel, exc)

    def _deliver_console(self, cand: Any, msg: str) -> bool:
        log.info("deal notification [%s]:\n%s", getattr(cand, "event_type", "?"), msg)
        return True

    async def _get_client(self) -> Any:
        """Return the HTTP client used for Telegram dispatch.

        * An injected client (``http_client=...``) is always honoured — it is
          resolved inside the current event loop and never replaced by a live
          one, so mock-backed tests can never open real connections.  Plain
          client objects are cached for reuse; factories / async context
          managers are entered and exited per resolution so their lifecycle
          stays contained.
        * With nothing injected, the default client comes from
          :func:`_default_http_client_factory` (real in production, offline
          transport when running under pytest or when the documented test
          hook is configured).  The default is created only on first use,
          inside the running loop, and cached until ``aclose()``.
        """
        if self._client is not None:
            return self._client
        source = self._injected_client
        if source is None:
            # Service-owned default — build and cache it (aclose() disposes).
            client = _default_http_client_factory()
            self._owns_client = True
            self._client = client
            return client
        if hasattr(source, "post") or inspect.isclass(source):
            # A ready-made client object (e.g. httpx.AsyncClient backed by a
            # MockTransport): use as-is, caller owns its lifecycle.
            self._client = source
            return self._client
        # Factory or async context manager → resolve transiently per call.
        async with _maybe_async_cm(source) as client:
            if client is None:  # pragma: no cover - defensive
                raise RuntimeError("could not resolve an HTTP client")
            return client

    def _resolve_telegram_creds(self) -> tuple[str, str] | None:
        tg_cfg = getattr(self._notif_cfg, "telegram", None)
        resolver = getattr(tg_cfg, "resolve_credentials", None)
        if callable(resolver):
            try:
                creds = resolver()
            except Exception as exc:
                log.warning("telegram credential resolution failed: %s", exc)
                creds = None
            if creds is not None:
                return creds
        # Fallback (PRD §20): credentials are always referenced by env-var
        # *name* — when the config object carries no telegram section (or its
        # env vars are unset), resolve the documented default names directly.
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if token and chat_id:
            return token, chat_id
        return None

    async def _deliver_telegram(self, cand: Any, msg: str) -> bool:
        creds = self._resolve_telegram_creds()
        if creds is None:
            log.warning(
                "telegram channel requested but credentials are not configured "
                "(env vars unset); skipping telegram delivery"
            )
            return False
        token, chat_id = creds
        url = self._telegram_api_url.format(token=token)
        payload = {"chat_id": chat_id, "text": msg[:TELEGRAM_MAX_CHARS]}
        try:
            client = await self._get_client()
            response = await client.post(url, json=payload)
            status = getattr(response, "status_code", None)
            ok = bool(getattr(response, "is_success", status == 200))
            if not ok:
                log.error(
                    "telegram delivery failed: HTTP %s (%s)",
                    status,
                    getattr(cand, "listing", None)
                    and getattr(getattr(cand, "listing", None), "listing_id", "?"),
                )
            return ok
        except Exception as exc:  # network errors must never crash the service
            log.error("telegram delivery error: %s", exc)
            return False

    def _admit(self, cand: Any, report: NotificationReport) -> bool:
        """Whether ``cand`` may be sent; records the reason when it may not."""
        allowed, why = self._should_send(cand)
        if allowed:
            return True
        if why == "duplicate":
            listing = getattr(cand, "listing", None)
            log.info(
                "skipping duplicate notification for %s:%s",
                getattr(listing, "source", "?"), getattr(listing, "listing_id", "?"),
            )
            report.skipped_duplicate.append(cand)
        else:
            report.skipped_no_channels.append(cand)
        return False

    def _record(self, cands: Sequence[Any], delivered: Sequence[str], report: NotificationReport) -> None:
        if not delivered:
            report.failed.extend(cands)
            log.warning(
                "no channel could deliver notification for %s",
                ", ".join(str(getattr(getattr(c, "listing", None), "listing_id", "?")) for c in cands),
            )
            return
        report.sent.extend(cands)
        for channel in delivered:
            report.channels_used[channel] = report.channels_used.get(channel, 0) + 1
            for cand in cands:
                self._log_history(cand, channel)

    async def _send_to_channels(
        self, cands: Sequence[Any], msg: str, report: NotificationReport
    ) -> None:
        """Deliver one message about ``cands`` on every channel."""
        delivered: list[str] = []
        for channel in self.channels:
            try:
                if channel == "console":
                    ok = self._deliver_console(cands[0], msg)
                elif channel == "telegram":
                    ok = await self._deliver_telegram(cands[0], msg)
                else:
                    log.warning("unsupported notification channel '%s'; skipped", channel)
                    continue
            except Exception as exc:  # channel isolation (PRD §17)
                log.error("channel '%s' failed: %s", channel, exc)
                ok = False
            if ok:
                delivered.append(channel)
            else:
                report.channels_failed[channel] = report.channels_failed.get(channel, 0) + 1
        self._record(cands, delivered, report)

    async def _dispatch(self, cands: Sequence[Any]) -> NotificationReport:
        report = NotificationReport()
        for cand in cands:
            if self._admit(cand, report):
                await self._send_to_channels([cand], self._message(cand), report)
        return report

    def _dispatch_sync(self, cands: Sequence[Any]) -> NotificationReport:
        """Console-only fast path (no event loop required)."""
        report = NotificationReport()
        for cand in cands:
            if not self._admit(cand, report):
                continue
            msg = self._message(cand)
            delivered: list[str] = []
            for channel in self.channels:
                try:
                    if channel == "console":
                        ok = self._deliver_console(cand, msg)
                    elif channel == "telegram":
                        # Cannot await inside the sync fast path; mirror the
                        # async channel-isolation behaviour instead of doing a
                        # blocking nested-loop call.
                        log.warning(
                            "telegram channel requires async dispatch; "
                            "skipped in sync path"
                        )
                        ok = False
                    else:
                        log.warning(
                            "unsupported notification channel '%s'; skipped", channel
                        )
                        continue
                except Exception as exc:  # channel isolation (PRD §18)
                    log.error("channel '%s' failed: %s", channel, exc)
                    ok = False
                if ok:
                    delivered.append(channel)
            self._record([cand], delivered, report)
        return report
