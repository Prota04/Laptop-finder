"""GET /settings — read-only config summary."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

from src.services import digest
from src.utils.i18n import LANGUAGES, _, plural
from src.web.presenters import location_text
from src.web.routes.settings_editor import _get_config

router = APIRouter()

def _digest_text(config) -> str:
    """'Weekly, Monday 08:00, 5 deals per profile' or 'Off'."""
    d = config.notification.digest
    if d.frequency == "off":
        return _("Off")
    day = f"{_(d.weekday.capitalize())} " if d.frequency == "weekly" else ""
    deals = plural(d.deals_per_profile, "{n} deal per profile", "{n} deals per profile")
    return f"{_(d.frequency.capitalize())}, {day}{d.hour:02d}:00, {deals}"


@router.get("/settings")
async def settings_page(request: Request):
    config = _get_config(request)
    summary: dict = {}
    if config is not None:
        n = config.notification
        summary = {
            "app_name": config.app_name,
            "version": config.version,
            "language": LANGUAGES[config.language],
            "check_interval_minutes": config.check_interval_minutes,
            "currency": config.currency,
            "timezone": config.timezone,
            "database_path": config.database.path,
            "enabled_sources": config.enabled_sources,
            "default_profile": config.scoring.default_profile,
            "location": location_text(config.location) or _("All of Bosnia and Herzegovina (location ignored)"),
            "notification": {
                "enabled": n.enabled,
                "alert_best_percent": n.alert_best_percent,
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
