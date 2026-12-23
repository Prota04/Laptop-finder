"""Human-readable message formatters (PRD §13 example notification, §21.8).

Used by the Notification Service (Module 9) to turn a scheduler
``NotificationCandidate`` into the text delivered on every channel. Pure
string building, in the chosen language — no I/O, no dependencies on the
scheduler module (the candidate is consumed duck-typed so importing here never
creates a cycle).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence

from .i18n import _, date_text, plural, stored_text

__all__ = [
    "format_age",
    "format_deal_digest",
    "format_notification_digest",
    "format_notification_message",
    "format_price",
]


def _fmt_num(value: float | int | None) -> str:
    """Compact number rendering: 750.0 -> '750', 91.4 -> '91.4'."""
    if value is None:
        return _("N/A")
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(f)) if f == int(f) else f"{f:.1f}"


def _fmt_price_number(value: float | int) -> str:
    """Price-aware number rendering: whole values stay compact ('750'),
    sub-unit amounts keep full cent precision ('499.99', never '500.0')."""
    f = float(value)
    if f == int(f):
        return str(int(f))
    # repr() round-trips the exact decimal value (e.g. 499.99), which a
    # fixed .1f format would silently round away.
    return repr(f)


def format_price(price: float | None, currency: str | None) -> str:
    """Render a native price with its currency, e.g. ``'750 BAM'``."""
    if price is None:
        return _("price N/A")
    try:
        rendered = _fmt_price_number(price)
    except (TypeError, ValueError):
        rendered = str(price)
    cur = (currency or "").strip()
    return f"{rendered} {cur}".strip()


def format_age(posted_at: datetime | None, now: datetime | None = None) -> str:
    """``'18 minutes ago'`` / ``'3 hours ago'`` / ``'2 days ago'``."""
    if posted_at is None:
        return _("N/A")
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    elapsed = (now or datetime.now(timezone.utc)) - posted_at
    minutes = max(int(elapsed.total_seconds() // 60), 0)
    if minutes < 1:
        return _("just now")
    if minutes < 60:
        return plural(minutes, "{n} minute ago", "{n} minutes ago")
    if minutes < 2 * 1440:
        return plural(minutes // 60, "{n} hour ago", "{n} hours ago")
    return plural(minutes // 1440, "{n} day ago", "{n} days ago")


def _hardware_scores(candidate: Any) -> tuple[float | None, float | None]:
    """The candidate's CPU and GPU benchmark scores (0-100), when known.

    Read from the scoring engine's component scores, else from same-named
    attributes of the scored listing.
    """
    sl = getattr(candidate, "scored_listing", None)
    comps = getattr(sl, "component_scores", None)
    if isinstance(comps, dict):
        cpu, gpu = comps.get("cpu_score"), comps.get("gpu_score")
        if cpu is not None or gpu is not None:
            return cpu, gpu
    return getattr(sl, "cpu_score", None), getattr(sl, "gpu_score", None)


def format_notification_message(candidate: Any) -> str:
    """Format one :class:`NotificationCandidate`-like object per PRD §13.

    Includes: event type, title, price + currency, deal score, CPU/GPU
    benchmark scores (when available), reason, location, link and the matched
    profile name.
    """
    listing = getattr(candidate, "listing", None)
    event = str(getattr(candidate, "event_type", "new_deal"))
    header = _("Price Drop Found") if event == "price_drop" else _("New OLX Deal Found")

    title = getattr(listing, "title", None) or _("(untitled listing)")
    price_txt = format_price(
        getattr(listing, "price", None), getattr(listing, "currency", None)
    )
    score_txt = _fmt_num(getattr(candidate, "final_score", None))
    cpu, gpu = _hardware_scores(candidate)
    location = getattr(listing, "location", None)
    km = getattr(getattr(candidate, "scored_listing", None), "distance_km", None)
    if isinstance(km, (int, float)) and location:
        location = (
            _("{place} (at your location)", place=location) if km < 1
            else _("{place} ({km} km away)", place=location, km=f"{km:.0f}")
        )
    url = getattr(listing, "url", None) or _("N/A")
    reason = stored_text(getattr(candidate, "reason_summary", "")) or _("matched profile criteria")
    profile = getattr(candidate, "profile_name", "?")

    lines = [
        header,
        "",
        _("Title: {title}", title=title),
        _("Price: {price}", price=price_txt),
        _("Deal Score: {score}/100", score=score_txt),
        _("CPU Score: {score}", score=_fmt_num(cpu)),
        _("GPU Score: {score}", score=_fmt_num(gpu)),
        _("Reason: {reason}", reason=reason),
        _("Location: {place}", place=location or _("N/A")),
        _("Posted: {age}", age=format_age(getattr(listing, "posted_at", None))),
        _("Link: {url}", url=url),
        _("Event: {event}", event=_(event)),
        "",
        _("Matched profile: {profile}", profile=profile),
    ]
    return "\n".join(lines)


def format_notification_digest(candidates: Sequence[Any]) -> str:
    """One message for a whole run's deals (PRD §13 "periodic summary")."""
    lines = [plural(len(candidates), "{n} OLX deal found", "{n} OLX deals found")]
    for cand in candidates:
        listing = getattr(cand, "listing", None)
        price = format_price(getattr(listing, "price", None), getattr(listing, "currency", None))
        profile = getattr(cand, "profile_name", "?")
        if getattr(cand, "event_type", "") == "price_drop":
            profile = _("price drop, {profile}", profile=profile)
        lines += [
            "",
            f"{_fmt_num(getattr(cand, 'final_score', None))}/100 | {price} | "
            f"{getattr(listing, 'title', None) or _('(untitled listing)')}",
            f"({profile}) {getattr(listing, 'url', None) or ''}".strip(),
        ]
    return "\n".join(lines)


def _place(listing: Any, scored: Any) -> str | None:
    """'Tuzla, 12 km away', 'Tuzla' or None."""
    place = getattr(listing, "location", None)
    if not place:
        return None
    km = getattr(scored, "distance_km", None)
    if isinstance(km, (int, float)):
        if km < 1:
            return _("{place}, at your location", place=place)
        return _("{place}, {km} km away", place=place, km=f"{km:.0f}")
    return place


def _digest_entry(rank: int, scored: Any, now: datetime | None) -> str:
    listing = getattr(scored, "listing", None)
    price = format_price(getattr(listing, "price", None), getattr(listing, "currency", None))
    title = getattr(listing, "title", None) or _("(untitled listing)")
    lines = [f"{rank}. {_fmt_num(getattr(scored, 'final_score', None))}/100 · {price} · {title}"]
    facts = [_place(listing, scored)]
    posted = getattr(listing, "posted_at", None)
    if posted is not None:
        facts.append(_("posted {age}", age=format_age(posted, now)))
    facts = [f for f in facts if f]
    if facts:
        lines.append("   " + " · ".join(facts))
    url = getattr(listing, "url", None)
    if url:
        lines.append(f"   {url}")
    return "\n".join(lines)


def format_deal_digest(
    sections: Sequence[Any],
    *,
    frequency: str,
    when: datetime,
) -> str:
    """The daily or weekly digest: each profile's best deals still listed.

    ``sections`` hold ``profile_name`` and ``deals`` (scored listings, best
    first). ``when`` is the local time it is sent.
    """
    title = (
        _("Weekly digest: best laptop deals still listed") if frequency == "weekly"
        else _("Daily digest: best laptop deals still listed")
    )
    date = _("{date} {year}", date=date_text(when), year=when.year)
    head = f"{title}\n{date[:1].upper()}{date[1:]}"
    if not sections:
        return f"{head}\n\n{_('No active search profiles.')}"
    parts = [head]
    for section in sections:
        deals = list(getattr(section, "deals", []))
        name = getattr(section, "profile_name", "?")
        parts.append(name if deals else f"{name}\n{_('Nothing listed fits this profile right now.')}")
        parts += [_digest_entry(rank, scored, when) for rank, scored in enumerate(deals, 1)]
    return "\n\n".join(parts)
