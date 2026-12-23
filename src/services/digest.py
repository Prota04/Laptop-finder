"""The deal digest: a daily or weekly message with the best deals still listed.

A check sends it when a scheduled time has passed since the last one, so it
goes out with the first check at or after that time. Times are wall-clock
times in the configured timezone. Missed times (the app was off) give one
digest, not one each.

Each active profile gets its best listings. As with alerts, accessory and
parts ads, and laptops under the alert CPU/GPU minimums, are left out.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import WEEKDAYS, AppConfig, DigestConfig
from ..utils.i18n import _, date_text

__all__ = [
    "DUE_AFTER_KEY",
    "SENT_AT_KEY",
    "DigestSection",
    "is_due",
    "latest_time",
    "next_time",
    "pick_deals",
    "schedule",
    "when_text",
    "zone",
]

#: Meta key: a digest is owed once a scheduled time passes after this moment.
DUE_AFTER_KEY = "digest_due_after"
#: Meta key: when the last digest was sent.
SENT_AT_KEY = "digest_sent_at"


def zone(name: str | None) -> tzinfo:
    """The named timezone, or UTC when it is unknown."""
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _period(cfg: DigestConfig) -> timedelta:
    return timedelta(days=7 if cfg.frequency == "weekly" else 1)


def latest_time(cfg: DigestConfig, now: datetime, tz: tzinfo) -> datetime | None:
    """The last scheduled digest time at or before ``now``; ``None`` when off."""
    if cfg.frequency == "off":
        return None
    local = now.astimezone(tz)
    days_back = 0
    if cfg.frequency == "weekly":
        days_back = (local.weekday() - WEEKDAYS.index(cfg.weekday)) % 7
    slot = local.replace(hour=cfg.hour, minute=0, second=0, microsecond=0)
    slot -= timedelta(days=days_back)
    if slot > local:
        slot -= _period(cfg)
    return slot


def next_time(cfg: DigestConfig, now: datetime, tz: tzinfo) -> datetime | None:
    """The first scheduled digest time after ``now``; ``None`` when off."""
    latest = latest_time(cfg, now, tz)
    return None if latest is None else latest + _period(cfg)


def is_due(cfg: DigestConfig, now: datetime, tz: tzinfo, due_after: datetime | None) -> bool:
    """Whether a scheduled time has passed since ``due_after``."""
    latest = latest_time(cfg, now, tz)
    return latest is not None and due_after is not None and latest > due_after


@dataclass(frozen=True)
class DigestSection:
    """One profile's part of a digest."""

    profile_name: str
    deals: list[Any] = field(default_factory=list)  # ScoredListing, best first


def pick_deals(
    profile_results: Iterable[Any],
    per_profile: int,
    admit: Callable[[Any], bool] = lambda sl: True,
) -> list[DigestSection]:
    """Each profile's best ``per_profile`` listings, in profile order.

    ``profile_results`` holds objects with ``profile_name`` and ``scored`` (a
    check's per-profile scores). A listing that suits several profiles is
    listed under each of them.
    """
    return [
        DigestSection(
            pr.profile_name,
            sorted(
                (sl for sl in pr.scored if admit(sl)),
                key=lambda sl: sl.final_score,
                reverse=True,
            )[:per_profile],
        )
        for pr in profile_results
    ]


def when_text(moment: datetime) -> str:
    """'Monday 15 December, 08:00' in the chosen language."""
    return _("{date}, {time}", date=date_text(moment), time=f"{moment:%H:%M}")


def _stored_time(storage: Any, key: str) -> datetime | None:
    get = getattr(storage, "get_meta", None)
    if not callable(get):
        return None
    try:
        raw = get(key)
        return datetime.fromisoformat(raw) if raw else None
    except Exception:  # unreadable state: show nothing rather than fail the page
        return None


def schedule(config: AppConfig, storage: Any, now: datetime) -> dict[str, str | None]:
    """For the settings pages: when the next digest goes and when the last one went.

    ``next`` is ``None`` while no digest is sent (off, or alerts switched off).
    """
    cfg = config.notification.digest
    tz = zone(config.timezone)
    sent = _stored_time(storage, SENT_AT_KEY)
    upcoming: str | None = None
    if cfg.frequency != "off" and config.notification.enabled:
        if is_due(cfg, now, tz, _stored_time(storage, DUE_AFTER_KEY)):
            upcoming = _("with the next check")
        else:
            upcoming = when_text(next_time(cfg, now, tz))  # type: ignore[arg-type]
    return {"next": upcoming, "last": when_text(sent.astimezone(tz)) if sent else None}
