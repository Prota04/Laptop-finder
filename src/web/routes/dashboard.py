"""GET / — dashboard home (system status, PRD §14 items 1 & 15)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from src.web.deal_queries import (
    count_notifications_recent,
    fetch_deals,
)

router = APIRouter()


def _last_runs(storage: Any) -> tuple[dict | None, dict | None]:
    """Return (last successful run, last failed run) from existing read API."""
    try:
        runs = storage.recent_runs(limit=50)
    except Exception:
        runs = []
    # Run statuses come from the scheduler: success | partial | failed |
    # blocked | skipped | running. Anything that is not a clean success or an
    # in-flight run counts as a failure for status purposes.
    _GOOD = {"success", "running"}
    last_success = next(
        (r for r in runs if str(r.get("status", "")).lower() == "success"), None
    )
    last_failure = next(
        (r for r in runs if str(r.get("status", "")).lower() not in _GOOD), None
    )
    return last_success, last_failure


@router.get("/")
async def dashboard_home(request: Request):
    storage = request.app.state.storage
    config = request.app.state.config

    total_active = None
    try:
        total_active = storage.count_active_listings()
    except Exception:
        pass

    profile_count = len(config.profiles) if config is not None else None
    last_success, last_failure = _last_runs(storage)
    recent_notifications = count_notifications_recent(storage)
    top_deals = fetch_deals(storage, sort_by="score", order="desc", limit=5)

    return request.app.state.templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "active": True,
            "total_active": total_active,
            "profile_count": profile_count,
            "last_success": last_success,
            "last_failure": last_failure,
            "recent_notifications": recent_notifications,
            "top_deals": top_deals,
            "format_price": request.app.state.format_price,
        },
    )
