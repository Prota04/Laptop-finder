"""GET /settings — read-only config summary."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

from src.services import digest
from src.web.presenters import location_text

router = APIRouter()

def _digest_text(config) -> str:
    """'Weekly, Monday 08:00, 5 deals per profile' or 'Off'."""
    d = config.notification.digest
    if d.frequency == "off":
        return "Off"
    day = f"{d.weekday.capitalize()} " if d.frequency == "weekly" else ""
    return f"{d.frequency.capitalize()}, {day}{d.hour:02d}:00, {d.deals_per_profile} deals per profile"


@router.get("/settings")
async def settings_page(request: Request):
    config = request.app.state.config
    summary: dict = {}
    if config is not None:
        n = config.notification
        summary = {
            "app_name": config.app_name,
            "version": config.version,
            "check_interval_minutes": config.check_interval_minutes,
            "currency": config.currency,
            "timezone": config.timezone,
            "database_path": config.database.path,
            "enabled_sources": [
                {"name": s.name, "adapter": s.adapter_type, "category": s.category}
                for s in config.enabled_sources
            ],
            "default_profile": config.scoring.default_profile,
            "location": location_text(config.location) or "All of Bosnia and Herzegovina (location ignored)",
            "notification": {
                "enabled": n.enabled,
                "minimum_score": n.minimum_score,
                "minimum_cpu_score": n.minimum_cpu_score,
                "minimum_gpu_score": n.minimum_gpu_score,
                "notify_only_new_listings": n.notify_only_new_listings,
                "notify_price_drops": n.notify_price_drops,
                "min_price_drop_percent": n.min_price_drop_percent,
                "max_notifications_per_run": n.max_notifications_per_run,
                "cooldown_hours": n.cooldown_hours,
                "channels": list(n.channels),
                "digest": _digest_text(config),
                "digest_schedule": digest.schedule(
                    config,
                    getattr(request.app.state, "storage", None),
                    datetime.now(timezone.utc),
                ),
            },
        }
    return request.app.state.templates.TemplateResponse(
        request,
        "settings.html",
        {"summary": summary},
    )
