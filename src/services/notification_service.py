"""Notification Service — Module 9 (PRD §13, §14, §21.8).

The scheduler hands it the deals worth an alert: ``notify`` sends one
message per candidate (one ``NotificationCandidate`` or a list of them),
``notify_batch`` one summary message for them all, and ``send_digest`` the
daily or weekly digest.

Responsibilities (PRD §21.8)
----------------------------
* **Duplicate prevention** — skip candidates whose ``(source, listing_id)``
  already appears in the storage notification history *for the same profile*
  (``Storage.was_notified(listing_id, channel=None)`` + row inspection).
  Exception: ``price_drop`` events always notify (PRD §13 "only notify once
  per listing unless the price changes", §"Price drops on an existing
  listing").
* **Message formatting** — :func:`src.utils.formatters.format_notification_message`
  renders the PRD §13 layout (title, price+currency, deal score, CPU/GPU
  benchmark scores, reason, location, link, event type, matched profile).
* **Channel delivery** — ``console``: the project logger, so alerts show in
  the terminal and in the log file. A failing channel is logged and never
  crashes the service; remaining channels still run.
* **History** — after at least one channel accepts the message, write one
  row per delivered channel via ``Storage.log_notification``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from ..config import AppConfig
from ..utils.formatters import format_notification_digest, format_notification_message
from ..utils.logger import get_logger

log = get_logger("notifier")

__all__ = ["NotificationReport", "NotificationService"]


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
    ) -> None:
        notif_cfg = getattr(config, "notification", None) if config else None
        self._notif_cfg = notif_cfg
        self.channels: list[str] = list(
            channels
            if channels is not None
            else (getattr(notif_cfg, "channels", None) or ["console"])
        )
        self.storage = storage

    # ------------------------------------------------------------------ #
    # Scheduler-facing interface
    # ------------------------------------------------------------------ #

    def notify(self, candidate_or_list: Any) -> NotificationReport:
        """Send one message per candidate: one candidate or a list of them."""
        report = NotificationReport()
        for cand in self._as_list(candidate_or_list):
            if self._admit(cand, report):
                self._send_to_channels([cand], self._message(cand), report)
        return report

    def notify_batch(self, candidates: Sequence[Any]) -> NotificationReport:
        """Send all candidates as one summary message (``batch_notifications``)."""
        report = NotificationReport()
        fresh = [c for c in self._as_list(candidates) if self._admit(c, report)]
        if len(fresh) == 1:
            self._send_to_channels(fresh, self._message(fresh[0]), report)
        elif fresh:
            self._send_to_channels(fresh, format_notification_digest(fresh), report)
        return report

    def send_digest(self, text: str) -> dict[str, bool]:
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

    def _send_to_channels(
        self, cands: Sequence[Any], msg: str, report: NotificationReport
    ) -> None:
        """Deliver one message about ``cands`` on every channel."""
        delivered: list[str] = []
        for channel in self.channels:
            try:
                if channel == "console":
                    ok = self._deliver_console(cands[0], msg)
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
