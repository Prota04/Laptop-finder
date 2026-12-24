"""Read-only dashboard queries (Module 10A).

These helpers compose *existing* public :class:`Storage` read methods
(``get_listing``, ``recent_runs``, ...) with plain SQL reads
executed on the already-open connection. They contain all dashboard-specific
presentation logic (sorting, joining scores to listings, formatting ages) so
that ``src/storage/database.py`` stays free of any web concerns — no schema or
storage changes were required for the dashboard.

Every function tolerates an empty database and returns empty results rather
than raising; templates then render explicit "no data" messages.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from src.services.condition import judge_condition
from src.utils.i18n import _, stored_text

__all__ = [
    "fetch_deals",
    "fetch_profile_names",
    "count_notifications_recent",
    "count_held_alerts",
    "parse_specs",
    "humanize_age",
    "storage_size",
]

#: Columns exposed by every deal row (PRD §14 dashboard table + detail page).
#: The ``+`` keeps SQLite off ``idx_scores_profile_score``: it would pick that
#: index to save a sort, then walk the profile's whole score history per listing.
#: CROSS JOIN makes SQLite go through the ads and look up each one's score. With
#: a profile and a least score it would start from the scores instead and go
#: through every ad for each: over a minute for the dashboard with 5,400 ads.
_DEAL_SELECT = """
SELECT
    l.listing_id,
    l.source,
    l.fingerprint,
    l.title,
    l.url,
    l.location,
    l.posted_at,
    l.first_seen_at,
    l.last_seen_at,
    l.status,
    l.price_bam,
    l.currency,
    l.total_price_normalized,
    l.condition,
    CAST(json_extract(l.listing_json, '$.raw_attributes.sponsored_level') AS INTEGER) AS promoted,
    s.confidence,
    s.score_low,
    s.score_high,
    l.parsed_specs_json,
    s.profile_name,
    s.final_score,
    s.cpu_score,
    s.gpu_score,
    s.performance_score,
    s.hardware_data_source,
    s.explanation,
    s.components_json,
    s.scored_at,
    (SELECT MAX(p.price_bam) FROM price_history p
      WHERE p.source = l.source AND p.listing_id = l.listing_id) AS highest_price
FROM listings l
CROSS JOIN scores s ON s.id = (
    SELECT s2.id
    FROM scores s2
    WHERE s2.source = l.source
      AND s2.listing_id = l.listing_id
      AND s2.is_current = 1
      {profile_filter}
    ORDER BY +s2.final_score DESC, s2.id DESC
    LIMIT 1
)
{where}
ORDER BY {order} {direction} NULLS LAST, l.last_seen_at DESC
LIMIT ?
"""

# Whitelisted ORDER BY expressions — never interpolate raw user input into SQL.
_SORT_COLUMNS: dict[str, str] = {
    "score": "s.final_score",
    "price": "l.price_bam",
    "age": "-julianday(COALESCE(l.posted_at, l.first_seen_at))",
    "cpu_score": "s.cpu_score",
    "gpu_score": "s.gpu_score",
    "performance": "s.performance_score",
    "ram": "json_extract(l.parsed_specs_json, '$.ram_gb')",
    "confidence": "s.confidence",
}


def _connect(storage: Any) -> sqlite3.Connection:
    """Return the storage's open connection without mutating its state."""
    conn = storage._require_conn()  # noqa: SLF001 — read-only reuse by design
    conn.row_factory = sqlite3.Row
    return conn


def fetch_profile_names(storage: Any) -> list[str]:
    """Distinct profile names that currently have scored deals."""
    try:
        conn = _connect(storage)
        rows = conn.execute(
            "SELECT DISTINCT profile_name FROM scores WHERE is_current = 1 ORDER BY profile_name"
        ).fetchall()
        return [r["profile_name"] for r in rows]
    except sqlite3.Error:
        return []


def count_notifications_recent(storage: Any, *, days: int = 7) -> int | None:
    """Notifications sent within the last ``days`` days, or ``None`` when the
    storage does not expose a notifications table (feature-detection)."""
    try:
        conn = _connect(storage)
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notifications'"
        ).fetchone()
        if not has_table:
            return None
        since = datetime.now(timezone.utc).timestamp() - days * 86400
        since_iso = datetime.fromtimestamp(since, timezone.utc).isoformat(
            timespec="seconds"
        )
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE sent_at >= ?",
            (since_iso,),
        ).fetchone()
        return int(row["n"]) if row else 0
    except sqlite3.Error:
        return None


def count_held_alerts(storage: Any) -> int:
    """Alerts held for a later check (over the per-run cap, or undelivered)."""
    try:
        conn = _connect(storage)
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='held_alerts'"
        ).fetchone()
        if not has_table:
            return 0
        row = conn.execute("SELECT COUNT(*) AS n FROM held_alerts").fetchone()
        return int(row["n"]) if row else 0
    except sqlite3.Error:
        return 0


def fetch_deals(
    storage: Any,
    *,
    sort_by: str = "score",
    order: str = "desc",
    profile_name: str | None = None,
    min_score: float | None = None,
    include_inactive: bool = False,
    limit: int | None = 100,
) -> list[dict[str, Any]]:
    """Each listing with its current score, sorted server-side.

    Without ``profile_name``, a listing scored by several profiles is shown
    with its best score. Copies of one ad (the same title, price and place,
    as shops post it again) are one row, the first in the sort order, whose
    ``copies`` says how many more there are. ``limit=None`` returns every match.

    Returns fully-materialised dicts (specs parsed, age humanized) ready for
    template rendering. Empty DB → empty list.
    """
    sort_col = _SORT_COLUMNS.get(sort_by, _SORT_COLUMNS["score"])
    direction = "ASC" if str(order).lower() == "asc" else "DESC"

    # Scopes the score sub-select to one profile. Without it another profile's
    # score may be picked, and the outer WHERE would then wrongly drop the
    # listing (combined profile_name + min_score filter, PRD §14).
    profile_filter = ""
    where_parts: list[str] = []
    # Bind order must follow SQL placeholder order: the correlated sub-select
    # (JOIN ... ON) appears before the outer WHERE clause, so the profile
    # param for the sub-select is appended first, then the outer params.
    params: list[Any] = []
    if profile_name:
        profile_filter = "AND s2.profile_name = ?"
        params.append(profile_name)          # sub-select binding
        where_parts.append("s.profile_name = ?")
        params.append(profile_name)          # outer WHERE binding
    if min_score is not None:
        where_parts.append("s.final_score >= ?")
        params.append(float(min_score))
    if not include_inactive:
        where_parts.append("l.is_active = 1")
    where = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    params.append(-1)  # copies are grouped below, so the limit applies there
    cap = None if limit is None else max(1, min(int(limit), 500))

    sql = _DEAL_SELECT.format(
        profile_filter=profile_filter, where=where, order=sort_col, direction=direction
    )
    try:
        conn = _connect(storage)
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []

    now = datetime.now(timezone.utc)
    deals: list[dict[str, Any]] = []
    kept: dict[str, dict[str, Any]] = {}  # fingerprint -> the row shown for it
    for row in rows:
        fingerprint = row["fingerprint"]
        if fingerprint in kept:
            kept[fingerprint]["copies"] += 1
            continue
        if cap is not None and len(deals) >= cap:
            continue  # past the limit: only the copies of rows kept still count
        d = dict(row)
        d["copies"] = 0
        if fingerprint:
            kept[fingerprint] = d
        specs = parse_specs(d.get("parsed_specs_json"))
        d["specs"] = specs
        cpu = specs.get("cpu") or {}
        gpu = specs.get("gpu") or {}
        d["cpu_name"] = cpu.get("normalized_name") or cpu.get("raw") or None
        d["gpu_name"] = gpu.get("normalized_name") or gpu.get("raw") or None
        d["condition"] = shown_condition(d.get("condition"), specs)
        d["cpu_note"] = borrowed_note(cpu)
        d["gpu_note"] = borrowed_note(gpu)
        d["cpu_assumed"] = bool(cpu.get("inferred_from")) and not cpu.get("inferred_exact")
        d["ram_gb"] = specs.get("ram_gb")
        d["ram_display"] = _ram_display(specs)
        d["storage_display"] = _storage_display(specs)
        d["age_display"] = humanize_age(d.get("posted_at") or d.get("first_seen_at"), now)
        d["is_new"] = str(d["first_seen_at"]) >= (now - timedelta(days=1)).isoformat()
        d["price_drop"] = _price_drop(d.get("price_bam"), d.get("highest_price"))
        deals.append(d)
    return deals


def _price_drop(price: float | None, highest: float | None) -> dict[str, float] | None:
    """How far the price is below the highest one seen, or None."""
    if price is None or highest is None or price >= highest or highest <= 0:
        return None
    return {"was": highest, "amount": highest - price, "percent": (highest - price) / highest * 100}


def borrowed_note(part: dict[str, Any]) -> str | None:
    """Where a CPU or GPU the ad does not name was taken from, or None."""
    source = part.get("inferred_from")
    if not source:
        return None
    if part.get("inferred_exact", True):
        return _("Not named in the ad: taken from {origin}", origin=stored_text(source))
    return _("Not named in the ad: assumed from {origin}", origin=stored_text(source))


def shown_condition(ticked: str | None, specs: dict[str, Any]) -> str:
    """The condition the ad is judged by, which may differ from the one ticked."""
    cpu = specs.get("cpu") or {}
    assumed = cpu.get("inferred_from") and not cpu.get("inferred_exact")
    return judge_condition(
        ticked or "unknown", None if assumed else cpu.get("normalized_name"), specs.get("faults") or {}
    )


def _ram_display(specs: dict[str, Any]) -> str | None:
    gb = specs.get("ram_gb")
    if gb is None:
        return None
    return f"{gb} GB {specs.get('ram_type') or ''}".strip()


def _storage_display(specs: dict[str, Any]) -> str | None:
    gb = specs.get("storage_gb")
    if gb is None:
        return None
    kind = specs.get("storage_type") or ""
    if kind == "unknown":
        kind = ""
    return f"{storage_size(gb)} {kind}".strip()


def storage_size(gb: int | float) -> str:
    """'512 GB', '1 TB', '1.5 TB': ads give 1 TB as 1000 or 1024 GB."""
    if gb < 1000:
        return f"{gb:g} GB"
    tb = gb / 1024 if gb % 256 == 0 else gb / 1000
    return f"{round(tb, 1):g} TB"


def parse_specs(raw: Any) -> dict[str, Any]:
    """Best-effort decode of ``listings.parsed_specs_json`` into a dict."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def humanize_age(iso: str | None, now: datetime | None = None) -> str | None:
    """'12m', '3h', '5d' style age from an ISO-8601 timestamp string."""
    if not iso:
        return None
    try:
        ts = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    delta = (now or datetime.now(timezone.utc)) - ts
    minutes = int(delta.total_seconds() // 60)
    if minutes < 0:
        minutes = 0
    if minutes < 60:
        return _("{n}m", n=minutes)
    hours = minutes // 60
    if hours < 48:
        return _("{n}h", n=hours)
    return _("{n}d", n=hours // 24)
