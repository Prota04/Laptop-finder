"""Presentation helpers shared by the dashboard pages.

Pure functions that turn stored data into what the templates show: the
status strip, colour-coded score notes, query-string links and the price
history chart. No I/O except the read calls ``system_status`` makes.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from urllib.parse import urlencode

from src.services.accuracy import FIGURES, what_got_worse
from src.services.laptop_models import MAKES
from src.services.profile_builder import SIZES
from src.services.scheduler import LOOP_JOB_ID, SCAN_POSITION_KEY
from src.utils.i18n import _, number, plural, sentences, stored_text
from src.utils.places import CITIES, find_place, location_tree, selection_label

__all__ = [
    "accuracy_table",
    "minimum_score",
    "check_status",
    "component_label",
    "full_trust",
    "confidence_level",
    "filter_summary",
    "hardware_score",
    "last_runs",
    "location_picker",
    "location_text",
    "monitor_status",
    "query_url",
    "price_chart",
    "run_level",
    "scans",
    "score_notes",
    "status_strip",
    "system_status",
    "weight_shares",
    "without_value",
]

#: Run statuses the scheduler writes, by how they should be shown.
_RUN_LEVELS = {
    "success": "ok", "running": "note", "partial": "warn", "skipped": "warn",
    "interrupted": "warn", "failed": "err", "blocked": "err",
}


def run_level(status: str | None) -> str:
    return _RUN_LEVELS.get(str(status or "").lower(), "warn")


def last_runs(storage: Any) -> tuple[dict | None, dict | None]:
    """(last successful run, last run with problems), newest first."""
    try:
        runs = storage.recent_runs(limit=50)
    except Exception:
        runs = []
    last_success = next((r for r in runs if str(r.get("status", "")).lower() == "success"), None)
    last_failure = next(
        (r for r in runs if str(r.get("status", "")).lower() not in ("success", "running")), None
    )
    return last_success, last_failure


def _price_range(lowest: Any, highest: Any) -> str:
    if lowest is None and highest is None:
        return _("Any price")
    if lowest is None:
        return _("Up to {price} KM", price=number(highest))
    if highest is None:
        return _("From {price} KM", price=number(lowest))
    return f"{number(lowest)}–{number(highest)} KM"


def scans(storage: Any, config: Any) -> list[dict[str, Any]]:
    """Where the scan of older pages is in each enabled source's searches
    (:attr:`src.sources.base.FetchResult.resume`), cheapest budget first."""
    out: list[dict[str, Any]] = []
    for source in config.enabled_sources if config is not None else ():
        try:
            saved = json.loads(storage.get_meta(SCAN_POSITION_KEY.format(source=source.name)) or "{}")
        except Exception:
            saved = {}
        searches = saved.get("searches") if isinstance(saved, dict) else None
        searches = searches if isinstance(searches, dict) else {}
        positions = [p for p in searches.values() if isinstance(p, dict) and p.get("next_page")]
        positions.sort(key=lambda p: p.get("price_min") or 0)
        out.append({
            "source": source.name,
            "pages_per_check": source.older_pages_per_run,
            "searches": [
                {
                    "budget": _price_range(p.get("price_min"), p.get("price_max")),
                    "places": bool(p.get("places")),
                    "next_page": p["next_page"],
                    # The last whole scan's length; ads come and go, so it is a guide.
                    "pages": max(p["pages"], p["next_page"]) if p.get("pages") else None,
                    "started_at": p.get("started_at"),
                    "scanned_at": p.get("scanned_at"),
                }
                for p in positions
            ],
        })
    return out


def check_running(scheduler: Any) -> bool:
    if scheduler is None:
        return False
    running = getattr(scheduler, "is_running", None)
    if isinstance(running, bool):
        return running
    lock = getattr(scheduler, "_run_lock", None)
    return bool(lock is not None and lock.locked())


def clock(seconds: int | float | None) -> str:
    """72 -> "1:12": the time a check has taken."""
    seconds = max(0, int(seconds or 0))
    return f"{seconds // 60}:{seconds % 60:02d}"


#: How a finished check is announced, by its status.
_CHECK_TITLES = {
    "success": "Check finished",
    "partial": "Check finished with warnings",
    "interrupted": "Check stopped before it finished",
    "failed": "Check failed",
}


def finished_check(result: Any) -> dict[str, Any]:
    """What the progress bar says once a check is over."""
    status = str(getattr(result, "status", "") or "")
    errors = list(getattr(result, "errors", None) or [])
    if status == "failed":
        summary = errors[0] if errors else _("see Logs")
    else:
        parts = [
            _("{n} fetched", n=result.raw_listings_fetched),
            _("{n} new", n=result.new_listings),
            plural(result.price_drops, "{n} price drop", "{n} price drops"),
        ]
        if getattr(result, "ad_pages_read", 0):
            parts.append(plural(result.ad_pages_read, "{n} ad page read", "{n} ad pages read"))
        parts.append(plural(result.notifications_sent, "{n} alert sent", "{n} alerts sent"))
        if errors:
            parts.append(plural(len(errors), "{n} problem, see Logs", "{n} problems, see Logs"))
        summary = " · ".join(parts)
    duration = getattr(result, "duration_seconds", None)
    return {
        "run_id": result.run_id,
        "status": status,
        "level": run_level(status),
        "title": _(_CHECK_TITLES.get(status, "Check finished")),
        "summary": summary,
        "duration": clock(duration) if duration is not None else "",
    }


def check_status(scheduler: Any) -> dict[str, Any]:
    """The check in progress (if any) and the last one that finished."""
    running = check_running(scheduler)
    snapshot = getattr(scheduler, "progress_snapshot", None)
    progress = snapshot() if running and callable(snapshot) else None
    if progress is not None:
        progress = {**progress, "elapsed": clock(progress.get("elapsed_seconds"))}
    last = getattr(scheduler, "last_result", None)
    return {
        "running": running,
        "progress": progress,
        "last": finished_check(last) if last is not None else None,
    }


def _next_check_job(scheduler: Any) -> Any | None:
    loop = getattr(scheduler, "loop", None)
    return loop.get_job(LOOP_JOB_ID) if loop is not None else None


def monitor_status(scheduler: Any, config: Any) -> tuple[str, str | None]:
    """Whether checks run on their own, and when the next one is due."""
    if check_running(scheduler):
        return _("Checking now"), None
    job = _next_check_job(scheduler)
    if job is None:
        return _("Off: checks run only on demand"), None
    return _("On: every {n} min", n=config.check_interval_minutes), job.next_run_time.isoformat()


def system_status(storage: Any, scheduler: Any, config: Any) -> dict[str, Any]:
    """What the status strip under the top bar shows on every page."""
    monitor, next_check = monitor_status(scheduler, config)
    try:
        runs = storage.recent_runs(limit=1)
    except Exception:
        runs = []
    try:
        active = storage.count_active_listings()
    except Exception:
        active = None
    last = runs[0] if runs else None
    return {
        "monitor": monitor,
        "monitor_on": check_running(scheduler) or _next_check_job(scheduler) is not None,
        "next_check": next_check,
        "last_run": last,
        "last_level": run_level(last.get("status")) if last else "off",
        "active": active,
        "check": check_status(scheduler),
    }


def status_strip(status: Mapping[str, Any], local_time: Any) -> dict[str, Any]:
    """The status strip's values as plain data, so the page can update it."""
    last = status.get("last_run")
    return {
        "monitor": status["monitor"],
        "monitor_on": status["monitor_on"],
        "next_check": local_time(status["next_check"]) if status.get("next_check") else "",
        "last_run": {
            "status": _(str(last.get("status") or "")),
            "level": status["last_level"],
            "when": local_time(last.get("started_at")),
            "new": last.get("listings_new"),
        } if last else None,
        "active": status.get("active"),
    }


def hardware_score(value: float | None, data_source: str | None) -> str:
    """A CPU/GPU score for display; "~" marks offline estimates."""
    if value is None:
        return "—"
    estimated = data_source in ("offline_table", "heuristic")
    return f"{'~' if estimated else ''}{value:.0f}"


def full_trust(config: Any) -> float:
    """Confidence from which a score is kept whole (scoring.full_trust_confidence)."""
    return float(getattr(getattr(config, "scoring", None), "full_trust_confidence", 0.6))


def accuracy_table(days: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The accuracy figures of the last day beside those of about a week
    before; None before the first check that took them."""
    if not days:
        return None
    today = days[-1]
    measured = datetime.fromisoformat(today["at"])
    older = [d for d in days[:-1] if measured - datetime.fromisoformat(d["at"]) <= timedelta(days=8)]
    before = older[0] if older else None
    worse = what_got_worse(today["figures"], [d["figures"] for d in days[-8:-1]])
    return {
        "at": today["at"],
        "before_at": before["at"] if before else None,
        "rows": [
            {
                "name": name, "now": today["figures"][key], "worse": key in worse,
                "before": before["figures"].get(key) if before else None,
            }
            for key, (name, _more_is_better) in FIGURES.items() if key in today["figures"]
        ],
    }


def minimum_score(config: Any) -> float:
    """The alert score of a profile the settings no longer have."""
    return float(getattr(getattr(config, "notification", None), "minimum_score", 75.0))


def location_text(location: Any) -> str | None:
    """'Tuzla + 30 km around' or 'Tuzla, Lukavac only'; None when no place is set."""
    places = list(getattr(location, "places", None) or ())
    if not places:
        return None
    label = selection_label(places)
    if getattr(location, "mode", "area") == "strict":
        return _("{place} only", place=label)
    return _("{place} + {km} km around", place=label, km=f"{getattr(location, 'radius_km', 50.0):g}")


def location_picker(places: Iterable[str], *, nearby: bool, radius_km: Any) -> dict[str, Any]:
    """What the location picker shows: the chosen places and their label, the
    places ticked in each region's list, and the regions chosen whole."""
    places = [str(p) for p in places if str(p).strip()]
    found = [p for p in map(find_place, places) if p is not None]
    ticked = [
        c.name for c in CITIES
        if any(p.kind in ("city", "town") and c.olx_id in p.city_ids for p in found)
    ]
    try:
        radius = f"{float(radius_km):g}"
    except (TypeError, ValueError):
        radius = str(radius_km or "")
    return {
        "places": places,
        "label": selection_label(places),
        "ticked": ticked,
        "regions": [p.name for p in found if p.kind == "region"],
        "nearby": bool(nearby),
        "radius_km": radius,
        "tree": location_tree(),
    }


def confidence_level(confidence: float | None, full_trust: float = 0.6) -> str:
    """ok at full trust, warn below it, err when little is known."""
    if confidence is None:
        return "err"
    if confidence >= full_trust:
        return "ok"
    return "warn" if confidence >= full_trust / 2 else "err"


# --------------------------------------------------------------------------- #
# Profiles
# --------------------------------------------------------------------------- #

MODE_LABELS = {
    "best_value": "Best value score",
    "cheapest_acceptable": "Cheapest acceptable",
    "performance_per_price": "Performance per price",
}


def _lower_names(values: Iterable[str]) -> str:
    """'new, used': config values named in the chosen language."""
    return ", ".join(_(v.capitalize()).lower() for v in values)


def _make_names(makes: Iterable[str]) -> str:
    return ", ".join(MAKES.get(make, make) for make in makes)


def preferred_text(profile: Any) -> str:
    """The sizes and makes a profile likes better: "Up to 14″, Lenovo"."""
    sizes = [_(label) for key, label in SIZES if key in (profile.preferred_sizes or ())]
    return ", ".join(filter(None, [*sizes, _make_names(profile.preferred_makes or ())]))


def filter_summary(filters: Any) -> list[str]:
    """A profile's mandatory filters as short phrases, in a fixed order."""
    f = filters.model_dump(exclude_none=True) if hasattr(filters, "model_dump") else dict(filters or {})
    parts: list[str] = []
    lo, hi = f.get("price_min"), f.get("price_max")
    if lo is not None and hi is not None:
        parts.append(f"{lo:g}–{hi:g} BAM")
    elif lo is not None:
        parts.append(_("From {price} BAM", price=f"{lo:g}"))
    elif hi is not None:
        parts.append(_("Up to {price} BAM", price=f"{hi:g}"))
    if f.get("ram_min_gb"):
        parts.append(_("RAM ≥ {n} GB", n=f["ram_min_gb"]))
    if f.get("storage_min_gb"):
        parts.append(_("Storage ≥ {n} GB", n=f["storage_min_gb"]))
    if f.get("storage_type_required") not in (None, "any"):
        parts.append(_("{kind} only", kind=f["storage_type_required"]))
    if f.get("dedicated_gpu_required"):
        parts.append(_("Dedicated GPU"))
    if f.get("cpu_min_score"):
        parts.append(_("CPU score ≥ {n}", n=f"{f['cpu_min_score']:g}"))
    if f.get("gpu_min_score"):
        parts.append(_("Graphics score ≥ {n}", n=f"{f['gpu_min_score']:g}"))
    if f.get("condition_allowed"):
        parts.append(_("Condition: {names}", names=_lower_names(f["condition_allowed"])))
    if f.get("exclude_damaged"):
        parts.append(_("Not damaged"))
    if f.get("max_listing_age_hours"):
        days, rest = divmod(f["max_listing_age_hours"], 24)
        parts.append(
            _("Listed ≤ {n} days ago", n=days) if days > 1 and not rest
            else _("Listed ≤ {n} h ago", n=f["max_listing_age_hours"])
        )
    if f.get("seller_type_allowed"):
        names = _lower_names(f["seller_type_allowed"])
        parts.append(_("{names} sellers", names=names[:1].upper() + names[1:]))
    sizes = dict(SIZES)
    if f.get("sizes"):
        parts.append(_("Screen: {names}", names=", ".join(_(sizes[size]) for size in f["sizes"])))
    if f.get("makes"):
        parts.append(_("Only {names}", names=_make_names(f["makes"])))
    if f.get("excluded_makes"):
        parts.append(_("Not {names}", names=_make_names(f["excluded_makes"])))
    if f.get("required_os"):
        parts.append("OS: " + ", ".join(f["required_os"]))
    if f.get("excluded_keywords"):
        parts.append(_("Without: {words}", words=", ".join(f["excluded_keywords"])))
    return parts


#: Display names of the scoring components (config.WEIGHT_COMPONENTS).
COMPONENT_LABELS = {
    "price_value": "Price value",
    "cpu_score": "CPU benchmark",
    "gpu_score": "GPU benchmark",
    "ram": "Memory",
    "storage": "Storage",
    "condition": "Condition",
    "freshness": "Freshness",
    "distance": "Distance",
    "screen": "Screen",
    "battery": "Battery",
    "size": "Size",
    "make": "Make",
}


def component_label(key: str) -> str:
    return _(COMPONENT_LABELS.get(key, key.replace("_", " ").capitalize()))


def weight_shares(weights: Mapping[str, float]) -> list[tuple[str, float]]:
    """``[(label, percent)]``, largest first, zero weights left out."""
    total = sum(v for v in weights.values() if v > 0)
    if total <= 0:
        return []
    shares = [(component_label(k), v * 100 / total) for k, v in weights.items() if v > 0]
    return sorted(shares, key=lambda kv: -kv[1])


# --------------------------------------------------------------------------- #
# Score notes: the engine's reasons, each tagged Note / Good / Warning / Error
# --------------------------------------------------------------------------- #

_WARN_WORDS = (
    "unknown", "missing", "weak", "old ", "reduced", "lowered", "no numeric price",
    "not scored", "neutral", "high price", "faults the ad", "ticked as new", "several laptops",
    "one memory stick",
)
_GOOD_WORDS = ("strong", "meets", "improves", "recent", "fast ", "at your location", "two memory channels")


def score_notes(explanation: str | None, confidence: float | None = None) -> list[tuple[str, str]]:
    """``[(level, sentence)]`` from a stored explanation.

    The level comes from the English words the engine stores; the sentence is
    in the chosen language. A score cut by low confidence is an error when
    little is known at all.
    """
    notes: list[tuple[str, str]] = []
    for sentence in sentences(explanation):
        low = sentence.lower()
        if low.startswith("score lowered"):
            level = "err" if confidence_level(confidence) == "err" else "warn"
        elif any(w in low for w in _WARN_WORDS):
            level = "warn"
        elif any(w in low for w in _GOOD_WORDS):
            level = "ok"
        else:
            level = "note"
        notes.append((level, stored_text(sentence)))
    return notes


# --------------------------------------------------------------------------- #
# Links that keep the current filters
# --------------------------------------------------------------------------- #


def query_url(path: str, params: Iterable[tuple[str, str]], **changes: Any) -> str:
    """``path`` with ``params``, each key in ``changes`` replaced (None drops it).

    A list value repeats the key; empty values are left out.
    """
    kept = [(k, v) for k, v in params if k not in changes and v not in ("", None)]
    for key, value in changes.items():
        values = value if isinstance(value, (list, tuple, set)) else [value]
        kept.extend((key, str(v)) for v in values if v not in ("", None))
    return f"{path}?{urlencode(kept)}" if kept else path


def without_value(path: str, params: Iterable[tuple[str, str]], key: str, value: str) -> str:
    """``path`` with one ``key=value`` pair removed (for filter chips)."""
    return query_url(path, [(k, v) for k, v in params if not (k == key and v == value)])


# --------------------------------------------------------------------------- #
# Price history chart
# --------------------------------------------------------------------------- #


def _nice_ticks(lo: float, hi: float, count: int = 4) -> list[float]:
    """Round tick values (1, 2, 2.5 or 5 x 10^n apart) covering lo..hi."""
    span = max(hi - lo, 1.0)
    raw = span / max(count - 1, 1)
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    first = math.floor(lo / step) * step
    ticks = [first]
    while ticks[-1] < hi:
        ticks.append(ticks[-1] + step)
    return ticks


def price_chart(points: Iterable[Mapping[str, Any]], *, now: datetime | None = None) -> dict | None:
    """Geometry for a stepped price line, or None with nothing to draw.

    Each point is ``{"observed_at": iso, "price_bam": float}``. A price holds
    until the next one is seen, so the line steps and runs on to ``now``.
    """
    series: list[tuple[datetime, float]] = []
    for p in points:
        try:
            at = datetime.fromisoformat(str(p["observed_at"]))
            price = float(p["price_bam"])
        except (KeyError, TypeError, ValueError):
            continue
        series.append((at if at.tzinfo else at.replace(tzinfo=timezone.utc), price))
    if not series:
        return None
    series.sort()
    end = max(now or datetime.now(timezone.utc), series[-1][0])

    width, height = 720, 220
    left, right, top, bottom = 56, 118, 14, 28
    lo, hi = min(p for _, p in series), max(p for _, p in series)
    ticks = _nice_ticks(lo * 0.97, hi * 1.02 if hi > lo else hi * 1.03)
    y_lo, y_hi = ticks[0], ticks[-1]
    t0, t1 = series[0][0].timestamp(), end.timestamp()
    t_span = max(t1 - t0, 3600.0)

    def x(ts: float) -> float:
        return round(left + (ts - t0) / t_span * (width - left - right), 1)

    def y(price: float) -> float:
        return round(top + (y_hi - price) / max(y_hi - y_lo, 1e-9) * (height - top - bottom), 1)

    marks = [
        {"x": x(at.timestamp()), "y": y(price), "price": price, "at": at.isoformat(timespec="minutes")}
        for at, price in series
    ]
    line = f"M{marks[0]['x']} {marks[0]['y']}"
    for m in marks[1:]:
        line += f" H{m['x']} V{m['y']}"
    line += f" H{x(t1)}"
    base = height - bottom
    low = min(marks, key=lambda m: (m["price"], m["x"]))
    return {
        "width": width, "height": height, "left": left, "right": right, "top": top, "base": base,
        "end_x": x(t1),
        "line": line,
        "area": f"{line} V{base} H{marks[0]['x']} Z",
        "marks": marks,
        "current": marks[-1],
        "low": low if lo < hi and low is not marks[-1] else None,
        "ticks": [{"y": y(v), "price": v} for v in ticks],
        "start": series[0][0].isoformat(timespec="minutes"),
        "end": end.isoformat(timespec="minutes"),
        "changes": sum(1 for a, b in zip(series, series[1:]) if a[1] != b[1]),
    }
