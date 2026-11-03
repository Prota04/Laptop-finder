"""Human-readable message formatters (PRD §13 example notification, §21.8).

Used by the Notification Service (Module 9) to turn a scheduler
``NotificationCandidate`` into the text delivered on every channel. Pure
string building — no I/O, no dependencies on the scheduler module (the
candidate is consumed duck-typed so importing here never creates a cycle).
"""

from __future__ import annotations

from typing import Any

__all__ = ["format_notification_message", "format_price"]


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
        f"Link: {url}",
        f"Event: {event}",
        "",
        f"Matched profile: {profile}",
    ]
    return "\n".join(lines)
