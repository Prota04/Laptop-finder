"""GET / — dashboard home (system status, PRD §14 items 1 & 15)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from src.web.deal_queries import count_held_alerts, count_notifications_recent, fetch_deals
from src.web.presenters import alert_score, full_trust, last_runs, monitor_status

router = APIRouter()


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
    last_success, last_failure = last_runs(storage)
    recent_notifications = count_notifications_recent(storage)
    held_alerts = count_held_alerts(storage)
    top_deals = fetch_deals(storage, sort_by="score", order="desc", limit=8)
    threshold = alert_score(config)
    alert_level = len(fetch_deals(storage, min_score=threshold, limit=None))
    try:
        recent_runs = storage.recent_runs(limit=5)
    except Exception:
        recent_runs = []
    monitor, next_check = monitor_status(request.app.state.scheduler, config)

    return request.app.state.templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "total_active": total_active,
            "profile_count": profile_count,
            "active_profiles": [p.name for p in config.active_profiles] if config else [],
            "monitor_status": monitor,
            "next_check": next_check,
            "last_success": last_success,
            "last_failure": last_failure,
            "recent_notifications": recent_notifications,
            "held_alerts": held_alerts,
            "top_deals": top_deals,
            "alert_level": alert_level,
            "recent_runs": recent_runs,
            "alert_score": threshold,
            "full_trust": full_trust(config),
            "format_price": request.app.state.format_price,
        },
    )
