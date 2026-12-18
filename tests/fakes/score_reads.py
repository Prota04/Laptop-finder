"""Saved scores, read back for tests. The app reads them through the
dashboard's queries (:mod:`src.web.deal_queries`)."""

from __future__ import annotations

from typing import Any

from src.storage.database import Storage


def current_scores(storage: Storage, profile_name: str, limit: int = 10) -> list[dict[str, Any]]:
    """Each active listing's current score for ``profile_name``, best first."""
    rows = storage._conn.execute(  # noqa: SLF001 - test-only read
        """SELECT s.* FROM scores s
           JOIN (
               SELECT source, listing_id, MAX(id) AS max_id FROM scores
               WHERE profile_name = ? AND is_current = 1
               GROUP BY source, listing_id
           ) latest ON latest.max_id = s.id
           JOIN listings l
             ON l.source = s.source AND l.listing_id = s.listing_id
           WHERE l.is_active = 1
           ORDER BY s.final_score DESC LIMIT ?""",
        (profile_name, limit),
    ).fetchall()
    return [dict(r) for r in rows]
