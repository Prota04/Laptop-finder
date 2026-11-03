"""FastAPI web dashboard application factory (Module 10A).

PRD §14: a simple server-rendered dashboard showing active search profiles,
latest scored deals (with NanoReview CPU/GPU scores, age, confidence and
source links), run logs and a read-only settings summary.

Design rules enforced here:
* ``create_app(storage, config=None)`` accepts an injected storage instance;
  nothing touches the filesystem at import time and no real DB file is
  required to construct the app.
* Templates live next to this module (``src/web/templates``) and static CSS
  in ``src/web/static`` — resolved via absolute paths so the app works from
  any working directory.
* Read-only pages only; no mutation endpoints (those belong to Module 11).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from src.utils.formatters import format_price
from src.web.deal_queries import humanize_age
from src.web.routes import dashboard, deals, logs, profiles, settings

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

__all__ = ["create_app"]


def create_app(storage: Any, config: Any | None = None) -> FastAPI:
    """Build the dashboard ASGI app.

    Args:
        storage: an opened :class:`src.storage.database.Storage` (or any object
            exposing the same read methods — the app never writes).
        config: optional validated :class:`src.config.AppConfig`; when omitted,
            profile/settings pages render their empty states.
    """
    app = FastAPI(
        title="OLX Laptop Deal Tracker — Dashboard",
        version=getattr(config, "version", "0.1.0"),
        docs_url=None,
        redoc_url=None,
    )

    app.state.storage = storage
    app.state.config = config
    app.state.format_price = format_price

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    # Make helpers available inside templates without per-route plumbing.
    env = app.state.templates.env
    env.globals["humanize_age"] = humanize_age
    env.globals["format_price"] = format_price

    app.include_router(dashboard.router)
    app.include_router(deals.router)
    app.include_router(profiles.router)
    app.include_router(logs.router)
    app.include_router(settings.router)

    return app
