"""FastAPI web dashboard application factory (Module 10A + 11).

PRD §14: a simple server-rendered dashboard showing active search profiles,
latest scored deals (with CPU/GPU benchmark scores, age, confidence and
source links), run logs and a settings summary.

Module 11 adds mutation endpoints for the config editor (profile CRUD,
general settings) and hot-reload after save.

Design rules enforced here:
* ``create_app(storage, config=None)`` accepts an injected storage instance;
  nothing touches the filesystem at import time and no real DB file is
  required to construct the app.
* Templates live next to this module (``src/web/templates``) and static CSS
  in ``src/web/static`` — resolved via absolute paths so the app works from
  any working directory.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from src.utils import i18n
from src.utils.formatters import format_price
from src.web.deal_queries import humanize_age, storage_size
from src.web.kept_market import KeptMarket
from src.web.presenters import (
    MODE_LABELS,
    component_label,
    confidence_level,
    filter_summary,
    hardware_score,
    run_level,
    system_status,
    weight_shares,
)
from src.web.routes import dashboard, deals, logs, pipeline, profiles, settings
from src.web.routes import profile_picker, settings_editor
from src.web.routes.settings_editor import config_written_at, reload_config

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

__all__ = ["create_app", "reload_config"]

#: What the scripts in ``static`` write on the page; base.html hands them over.
SCRIPT_TEXTS = (
    "Run Check",
    "Checking…",
    "Checking: {step}",
    "· next {time}",
    "in {time}",
    "All of Bosnia and Herzegovina",
    "{first}, {second} and {n} more",
)


def _local_time(app: FastAPI, iso: str | None) -> str:
    """Stored UTC timestamp as local time in the configured timezone."""
    try:
        moment = datetime.fromisoformat(str(iso))
        zone = ZoneInfo(app.state.config.timezone) if app.state.config else timezone.utc
    except (ValueError, ZoneInfoNotFoundError):
        return str(iso or "—")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M")


async def _reject_cross_site_posts(request: Request, call_next: Any) -> Any:
    """Other websites must not be able to submit the dashboard's forms.

    The dashboard has no login, so any page open in the same browser could
    otherwise change the settings. Browsers state where a POST comes from.
    """
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        foreign = origin is not None and urlparse(origin).netloc != request.headers.get("host")
        if foreign or request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            return PlainTextResponse("Cross-site request refused.", status_code=403)
    return await call_next(request)


def create_app(
    storage: Any,
    config: Any | None = None,
    config_path: Any | None = None,
    scheduler: Any | None = None,
) -> FastAPI:
    """Build the dashboard ASGI app.

    Args:
        storage: an opened :class:`src.storage.database.Storage` (or any object
            exposing the same read methods — the app never writes).
        config: optional validated :class:`src.config.AppConfig`; when omitted,
            profile/settings pages render their empty states.
        config_path: optional path to config.json for hot-reloading when settings
            are edited and saved.
        scheduler: optional :class:`src.services.scheduler.PipelineScheduler`
            instance to run on-demand deal checks.
    """
    app = FastAPI(
        title="OLX Laptop Deal Tracker — Dashboard",
        version=getattr(config, "version", "0.1.0"),
        docs_url=None,
        redoc_url=None,
    )

    i18n.use(getattr(config, "language", None))
    app.state.storage = storage
    app.state.config = config
    app.state.config_path = config_path
    app.state.config_written_at = config_written_at(app)
    app.state.scheduler = scheduler
    app.state.format_price = format_price
    app.state.market = KeptMarket()

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    # Make helpers available inside templates without per-route plumbing.
    env = app.state.templates.env
    env.globals["_"] = i18n._
    env.globals["plural"] = i18n.plural
    env.globals["number"] = i18n.number
    env.globals["stored_text"] = i18n.stored_text
    env.globals["html_lang"] = i18n.html_lang
    env.globals["script_texts"] = lambda: {text: i18n._(text) for text in SCRIPT_TEXTS}
    env.globals["humanize_age"] = humanize_age
    env.globals["format_price"] = format_price
    env.globals["hardware_score"] = hardware_score
    env.globals["confidence_level"] = confidence_level
    # Changes with the stylesheet, so browsers never keep a stale copy.
    env.globals["static_version"] = lambda name="style.css": int((STATIC_DIR / name).stat().st_mtime)
    env.globals["run_level"] = run_level
    env.globals["filter_summary"] = filter_summary
    env.globals["component_label"] = component_label
    env.globals["weight_shares"] = weight_shares
    env.globals["mode_labels"] = MODE_LABELS
    env.globals["storage_size"] = storage_size
    env.globals["system_status"] = lambda: system_status(
        app.state.storage, app.state.scheduler, app.state.config
    )
    env.filters["local_time"] = lambda iso: _local_time(app, iso)

    app.middleware("http")(_reject_cross_site_posts)

    app.include_router(dashboard.router)
    app.include_router(deals.router)
    app.include_router(profiles.router)
    app.include_router(profile_picker.router)
    app.include_router(logs.router)
    app.include_router(settings.router)
    app.include_router(settings_editor.router)
    app.include_router(pipeline.router)

    return app
