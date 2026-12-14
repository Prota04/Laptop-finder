"""Module 11 — Pipeline trigger route (/pipeline/run).

Starts an on-demand deal check from the web dashboard and reports how far
the check in progress is (/pipeline/status), for the progress bar.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from src.web.presenters import check_running, status_strip, system_status

logger = logging.getLogger(__name__)

router = APIRouter()


def _redirect_back(request: Request, msg: str | None = None, is_error: bool = False) -> RedirectResponse:
    """Back to the page the request came from, with an optional message."""
    referer = request.headers.get("referer", "")
    path = "/"
    query_dict: dict[str, str] = {}
    if referer:
        parsed = urlparse(referer)
        if parsed.path:
            path = "/" + parsed.path.lstrip("/")  # "//host" would leave the site
        if parsed.query:
            query_dict = dict(parse_qsl(parsed.query))
            query_dict.pop("flash", None)
            query_dict.pop("error", None)
    if msg:
        query_dict["error" if is_error else "flash"] = msg
    query_str = urlencode(query_dict)
    return RedirectResponse(f"{path}?{query_str}" if query_str else path, status_code=303)


def app_scheduler(request: Request) -> Any | None:
    """The app's scheduler, made on first use when the app was started without one."""
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        return scheduler
    cfg = getattr(request.app.state, "config", None)
    storage = getattr(request.app.state, "storage", None)
    if cfg is None or storage is None:
        return None
    from src.services.nanoreview_service import NanoReviewService
    from src.services.notification_service import NotificationService
    from src.services.scheduler import PipelineScheduler

    scheduler = PipelineScheduler(
        cfg,
        storage,
        nanoreview_service=NanoReviewService(cfg.nanoreview, storage),
        notifier=NotificationService(cfg, storage),
    )
    request.app.state.scheduler = scheduler
    return scheduler


async def _run_check(scheduler: Any) -> None:
    try:
        await scheduler.run_once()
    except Exception:  # run_once records its own failures; this is a last guard
        logger.exception("on-demand check crashed")


@router.post("/pipeline/run")
@router.post("/run-check")
async def trigger_pipeline_run(request: Request):
    """Start a check and go straight back: the page shows its progress."""
    scheduler = app_scheduler(request)
    if scheduler is None:
        return _redirect_back(
            request, "Cannot run check: configuration or storage not initialized.", is_error=True
        )
    if check_running(scheduler):
        return _redirect_back(request, "A check is already running.", is_error=True)

    logger.info("Triggering manual pipeline check via web dashboard.")
    # Kept on the app so the task is not garbage-collected while it runs.
    request.app.state.check_task = asyncio.create_task(_run_check(scheduler))
    await asyncio.sleep(0)  # let it take the run lock before the page loads again
    return _redirect_back(request)


@router.get("/pipeline/status")
async def pipeline_status(request: Request):
    """Whether a check is running, how far it is, how the last one ended, and
    the status strip's values (they change when a check ends)."""
    state = request.app.state
    scheduler = getattr(state, "scheduler", None)
    status = system_status(state.storage, scheduler, state.config)
    check = status["check"]
    return JSONResponse(
        {
            "is_running": check["running"],
            "active_run_id": getattr(scheduler, "active_run_id", None),
            **check,
            "strip": status_strip(status, state.templates.env.filters["local_time"]),
        },
        headers={"Cache-Control": "no-store"},
    )
