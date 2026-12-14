"""Human-readable message formatters (PRD §13 example notification, §21.8).

Used by the Notification Service (Module 9) to turn a scheduler
``NotificationCandidate`` into the text delivered on every channel. Pure
string building — no I/O, no dependencies on the scheduler module (the
candidate is consumed duck-typed so importing here never creates a cycle).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Sequence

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
        return "N/A"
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
        return "price N/A"
    try:
        rendered = _fmt_price_number(price)
    except (TypeError, ValueError):
        rendered = str(price)
    cur = (currency or "").strip()
    return f"{rendered} {cur}".strip()


def format_age(posted_at: datetime | None, now: datetime | None = None) -> str:
    """``'18 minutes ago'`` / ``'3 hours ago'`` / ``'2 days ago'``."""
    if posted_at is None:
        return "N/A"
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    elapsed = (now or datetime.now(timezone.utc)) - posted_at
    minutes = max(int(elapsed.total_seconds() // 60), 0)
    if minutes < 1:
        return "just now"
    for unit, size in (("day", 2 * 1440), ("hour", 60), ("minute", 1)):
        if minutes >= size:
            count = minutes // (1440 if unit == "day" else size)
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def _hardware_scores(candidate: Any) -> tuple[float | None, float | None]:
    """Best-known NanoReview CPU/GPU scores for a candidate.

    Priority: scoring-engine component scores -> ScoredListing attributes ->
    listing.nanoreview_comparison -> parsed spec nanoreview_score fields.
    """
    sl = getattr(candidate, "scored_listing", None)
    comps = getattr(sl, "component_scores", None)
    if isinstance(comps, dict):
        cpu = comps.get("nanoreview_cpu_score")
        gpu = comps.get("nanoreview_gpu_score")
        if cpu is not None or gpu is not None:
            return cpu, gpu
    if sl is not None:
        cpu = getattr(sl, "nanoreview_cpu_score", None)
        gpu = getattr(sl, "nanoreview_gpu_score", None)
        if cpu is not None or gpu is not None:
            return cpu, gpu
    listing = getattr(candidate, "listing", None)
    if listing is not None:
        cmp_ = getattr(listing, "nanoreview_comparison", None)
        if cmp_ is not None:
            cpu = getattr(cmp_, "cpu_score", None)
            gpu = getattr(cmp_, "gpu_score", None)
            if cpu is not None or gpu is not None:
                return cpu, gpu
        specs = getattr(listing, "parsed_specs", None)
        if specs is not None:
            cpu = getattr(getattr(specs, "cpu", None), "nanoreview_score", None)
            gpu = getattr(getattr(specs, "gpu", None), "nanoreview_score", None)
            return cpu, gpu
    return None, None


def format_notification_message(candidate: Any) -> str:
    """Format one :class:`NotificationCandidate`-like object per PRD §13.

    Includes: event type, title, price + currency, deal score, NanoReview
    CPU/GPU scores (when available), reason, location, link and the matched
    profile name.
    """
    listing = getattr(candidate, "listing", None)
    event = str(getattr(candidate, "event_type", "new_deal"))
    header = "Price Drop Found" if event == "price_drop" else "New OLX Deal Found"

    title = getattr(listing, "title", None) or "(untitled listing)"
    price_txt = format_price(
        getattr(listing, "price", None), getattr(listing, "currency", None)
    )
    score_txt = _fmt_num(getattr(candidate, "final_score", None))
    cpu, gpu = _hardware_scores(candidate)
    location = getattr(listing, "location", None) or "N/A"
    km = getattr(getattr(candidate, "scored_listing", None), "distance_km", None)
    if isinstance(km, (int, float)) and location != "N/A":
        location += " (at your location)" if km < 1 else f" ({km:.0f} km away)"
    url = getattr(listing, "url", None) or "N/A"
    reason = getattr(candidate, "reason_summary", "") or "matched profile criteria"
    profile = getattr(candidate, "profile_name", "?")

    lines = [
        header,
        "",
        f"Title: {title}",
        f"Price: {price_txt}",
        f"Deal Score: {score_txt}/100",
        f"NanoReview CPU Score: {_fmt_num(cpu)}",
        f"NanoReview GPU Score: {_fmt_num(gpu)}",
        f"Reason: {reason}",
        f"Location: {location}",
        f"Posted: {format_age(getattr(listing, 'posted_at', None))}",
        f"Link: {url}",
        f"Event: {event}",
        "",
        f"Matched profile: {profile}",
    ]
    return "\n".join(lines)


def format_notification_digest(candidates: Sequence[Any]) -> str:
    """One message for a whole run's deals (PRD §13 "periodic summary")."""
    lines = [f"{len(candidates)} OLX deals found"]
    for cand in candidates:
        listing = getattr(cand, "listing", None)
        price = format_price(getattr(listing, "price", None), getattr(listing, "currency", None))
        drop = "price drop, " if getattr(cand, "event_type", "") == "price_drop" else ""
        lines += [
            "",
            f"{_fmt_num(getattr(cand, 'final_score', None))}/100 | {price} | "
            f"{getattr(listing, 'title', None) or '(untitled listing)'}",
            f"({drop}{getattr(cand, 'profile_name', '?')}) {getattr(listing, 'url', None) or ''}".strip(),
        ]
    return "\n".join(lines)


#: Telegram's limit is 4096 characters; keep a margin.
DIGEST_MAX_CHARS = 4000


def _place(listing: Any, scored: Any) -> str | None:
    """'Tuzla, 12 km away', 'Tuzla' or None."""
    place = getattr(listing, "location", None)
    if not place:
        return None
    km = getattr(scored, "distance_km", None)
    if isinstance(km, (int, float)):
        return f"{place}, at your location" if km < 1 else f"{place}, {km:.0f} km away"
    return place


def _digest_entry(rank: int, scored: Any, now: datetime | None) -> str:
    listing = getattr(scored, "listing", None)
    price = format_price(getattr(listing, "price", None), getattr(listing, "currency", None))
    title = getattr(listing, "title", None) or "(untitled listing)"
    lines = [f"{rank}. {_fmt_num(getattr(scored, 'final_score', None))}/100 · {price} · {title}"]
    facts = [_place(listing, scored)]
    posted = getattr(listing, "posted_at", None)
    if posted is not None:
        facts.append(f"posted {format_age(posted, now)}")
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
    max_chars: int = DIGEST_MAX_CHARS,
) -> str:
    """The daily or weekly digest: each profile's best deals still listed.

    ``sections`` hold ``profile_name`` and ``deals`` (scored listings, best
    first). ``when`` is the local time it is sent. Deals that would make the
    message longer than ``max_chars`` are left out and counted at the end.
    """
    kind = "Weekly" if frequency == "weekly" else "Daily"
    head = f"{kind} digest: best laptop deals still listed\n{when:%A} {when.day} {when:%B %Y}"
    if not sections:
        return head + "\n\nNo active search profiles."
    parts = [head]
    length = len(head)
    left_out = 0
    room = max_chars - 60  # space for the "left out" line
    for section in sections:
        deals = list(getattr(section, "deals", []))
        name = getattr(section, "profile_name", "?")
        block = name if deals else f"{name}\nNothing listed fits this profile right now."
        if left_out or length + len(block) + 2 > room:
            left_out += len(deals)
            continue
        parts.append(block)
        length += len(block) + 2
        for rank, scored in enumerate(deals, 1):
            entry = _digest_entry(rank, scored, when)
            if left_out or length + len(entry) + 2 > room:
                left_out += 1
                continue
            parts.append(entry)
            length += len(entry) + 2
    if left_out:
        parts.append(f"…and {left_out} more; the dashboard lists them all.")
    return "\n\n".join(parts)
