"""Notification Service — Module 9 (PRD §13, §14, §21.8).

The scheduler hands it the deals worth an alert: ``notify`` sends one
message per candidate (one ``NotificationCandidate`` or a list of them),
``notify_batch`` one summary message for them all, and ``send_digest`` the
daily or weekly digest.

Responsibilities (PRD §21.8)
----------------------------
* **Duplicates** are the scheduler's job: it leaves out an ad already
  announced, under any profile, or a look-alike of one, and a price drop
  announced within the cooldown. The service sends what it is handed.
* **Message formatting** — :func:`src.utils.formatters.format_notification_message`
  renders the PRD §13 layout (title, price+currency, deal score, CPU/GPU
  benchmark scores, reason, location, link, event type, matched profile).
* **Channel delivery** — ``console``: the project logger, so alerts show in
  the terminal and in the log file, whatever its level. A failing channel is logged and never
  crashes the service; remaining channels still run.
* **History** — after at least one channel accepts the message, write one
  row per delivered channel via ``Storage.log_notification``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Sequence

from ..config import AppConfig
from ..utils.formatters import format_notification_digest, format_notification_message
from ..utils.logger import get_logger

log = get_logger("notifier")

__all__ = ["NotificationReport", "NotificationService"]


def _say(text: str, *args: Any) -> None:
    """Log a message meant for the user, also where only warnings are logged."""
    log.log(max(logging.INFO, log.getEffectiveLevel()), text, *args)


@dataclass
class NotificationReport:
    """Outcome of dispatching one batch of candidates."""

    sent: list[Any] = field(default_factory=list)        # candidates delivered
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
                    _say("deal digest:\n%s", text)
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
        _say("deal notification [%s]:\n%s", getattr(cand, "event_type", "?"), msg)
        return True

    def _admit(self, cand: Any, report: NotificationReport) -> bool:
        """Whether ``cand`` may be sent: alerts are switched on."""
        if self._enabled():
            return True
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
