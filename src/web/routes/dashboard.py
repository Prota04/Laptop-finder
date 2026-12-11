"""GET / — dashboard home (system status, PRD §14 items 1 & 15)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from src.services.scheduler import LOOP_JOB_ID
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


def _monitor_status(scheduler: Any, config: Any) -> tuple[str, str | None]:
    """Whether checks run on their own, and when the next one is due."""
    if scheduler is not None and getattr(scheduler, "is_running", False):
        return "Checking now", None
    loop = getattr(scheduler, "loop", None)
    job = loop.get_job(LOOP_JOB_ID) if loop is not None else None
    if job is None:
        return "Off: checks run only on demand", None
    return f"On: every {config.check_interval_minutes} min", job.next_run_time.isoformat()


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
    monitor_status, next_check = _monitor_status(request.app.state.scheduler, config)

    return request.app.state.templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "total_active": total_active,
            "profile_count": profile_count,
            "active_profiles": [p.name for p in config.active_profiles] if config else [],
            "monitor_status": monitor_status,
            "next_check": next_check,
            "last_success": last_success,
            "last_failure": last_failure,
            "recent_notifications": recent_notifications,
            "top_deals": top_deals,
            "format_price": request.app.state.format_price,
        },
    )
