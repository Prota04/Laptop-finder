"""GET / — dashboard home (system status, PRD §14 items 1 & 15)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from src.services.alert_threshold import alert_scores
from src.web.deal_queries import count_held_alerts, count_notifications_recent, fetch_deals
from src.web.presenters import full_trust, last_runs, minimum_score, monitor_status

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
    thresholds = alert_scores(config, storage)
    at_alert_level = {
        (d["source"], d["listing_id"])
        for name, score in thresholds.items()
        for d in fetch_deals(storage, profile_name=name, min_score=score, limit=None)
    }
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
            "alert_level": len(at_alert_level),
            "recent_runs": recent_runs,
            "best_percent": config.notification.alert_best_percent if config is not None else 0,
            "alert_scores": thresholds,
            "minimum_score": minimum_score(config),
            "full_trust": full_trust(config),
            "format_price": request.app.state.format_price,
        },
    )
