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
from typing import Any, Mapping

from src.services.condition import judge_condition
from src.utils.i18n import _, stored_text

__all__ = [
    "fetch_deals",
    "fetch_profile_names",
    "count_alert_level",
    "count_held_alerts",
    "recent_alerts",
    "parse_specs",
    "humanize_age",
    "storage_size",
]

#: Columns exposed by every deal row (PRD §14 dashboard table + detail page).
#: CROSS JOIN makes SQLite start from the current scores, a few thousand rows in
#: an index of their own, and look up each one's ad.
_DEAL_SELECT = """
WITH best AS (
    SELECT id, source, listing_id, ROW_NUMBER() OVER (
        PARTITION BY source, listing_id ORDER BY final_score DESC, id DESC
    ) AS place
    FROM scores
    WHERE is_current = 1 {profile_filter}
)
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
FROM best
CROSS JOIN scores s ON s.id = best.id
CROSS JOIN listings l ON l.source = best.source AND l.listing_id = best.listing_id
WHERE {where}
ORDER BY {order} {direction} NULLS LAST, l.last_seen_at DESC, l.rowid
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


def recent_alerts(storage: Any, *, days: int = 7) -> list[dict[str, Any]]:
    """The alerts sent in the last ``days`` days, newest first: the ad with its
    score and price then, and ``price_now``. One sent on two channels is one."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    try:
        rows = _connect(storage).execute(
            """SELECT n.source, n.listing_id, n.reason, n.profile_name, n.score, n.price_bam,
                      MAX(n.sent_at) AS sent_at, l.title, l.is_active, l.price_bam AS price_now
               FROM notifications n JOIN listings l ON l.source = n.source AND l.listing_id = n.listing_id
               WHERE n.sent_at >= ?
               GROUP BY n.source, n.listing_id, n.reason, n.price_bam
               ORDER BY sent_at DESC, n.score DESC""",
            (since,),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def count_alert_level(storage: Any, alert_scores: Mapping[str, float]) -> int:
    """How many ads for sale score enough for an alert with some profile
    (``alert_scores``: name -> its least score); copies of one ad count once."""
    if not alert_scores:
        return 0
    enough = " OR ".join("(s.profile_name = ? AND s.final_score >= ?)" for _ in alert_scores)
    try:
        return _connect(storage).execute(
            f"""SELECT COUNT(DISTINCT COALESCE(NULLIF(l.fingerprint, ''), l.source || ':' || l.listing_id))
                FROM scores s CROSS JOIN listings l ON l.source = s.source AND l.listing_id = s.listing_id
                WHERE s.is_current = 1 AND l.is_active = 1 AND ({enough})""",
            [value for pair in alert_scores.items() for value in pair],
        ).fetchone()[0]
    except sqlite3.Error:
        return 0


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

    # The profile limits which scores the best is picked from: another
    # profile's could be better, and the ad's own for this one be missed.
    profile_filter = ""
    where = ["best.place = 1"]
    params: list[Any] = []
    if profile_name:
        profile_filter = "AND profile_name = ?"
        params.append(profile_name)
    if min_score is not None:
        where.append("s.final_score >= ?")
        params.append(float(min_score))
    if not include_inactive:
        where.append("l.is_active = 1")
    cap = None if limit is None else max(1, min(int(limit), 500))  # on the rows without their copies

    sql = _DEAL_SELECT.format(
        profile_filter=profile_filter, where=" AND ".join(where), order=sort_col, direction=direction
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
