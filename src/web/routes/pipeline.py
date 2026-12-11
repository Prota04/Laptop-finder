"""Module 11 — Pipeline trigger route (/pipeline/run).

Allows running an on-demand deal check directly from the web dashboard.
"""

from __future__ import annotations

import logging
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

logger = logging.getLogger(__name__)

router = APIRouter()


def _redirect_with_msg(request: Request, msg: str, is_error: bool = False) -> RedirectResponse:
    param = "error" if is_error else "flash"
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
    query_dict[param] = msg
    query_str = urlencode(query_dict)
    target = f"{path}?{query_str}" if query_str else path
    return RedirectResponse(target, status_code=303)


@router.post("/pipeline/run")
@router.post("/run-check")
async def trigger_pipeline_run(request: Request):
    """Execute one pipeline deal-checking cycle on demand."""
    scheduler = getattr(request.app.state, "scheduler", None)

    if scheduler is None:
        cfg = getattr(request.app.state, "config", None)
        storage = getattr(request.app.state, "storage", None)
        if cfg is None or storage is None:
            return _redirect_with_msg(
                request,
                "Cannot run check: configuration or storage not initialized.",
                is_error=True,
            )
        from src.services.nanoreview_service import NanoReviewService
        from src.services.notification_service import NotificationService
        from src.services.scheduler import PipelineScheduler

        notifier = NotificationService(cfg, storage)
        nanoreview = NanoReviewService(cfg.nanoreview, storage)
        scheduler = PipelineScheduler(
            cfg, storage, nanoreview_service=nanoreview, notifier=notifier
        )
        request.app.state.scheduler = scheduler

    logger.info("Triggering manual pipeline check via web dashboard.")
    result = await scheduler.run_once()

    if result.status == "skipped":
        return _redirect_with_msg(
            request,
            "Check skipped: Another check is already in progress.",
            is_error=True,
        )

    if result.status == "failed":
        err_msg = "; ".join(result.errors) or "Unknown error"
        return _redirect_with_msg(
            request,
            f"Check failed: {err_msg}",
            is_error=True,
        )

    dur = f" in {result.duration_seconds:.1f}s" if result.duration_seconds is not None else ""
    summary = (
        f"Check completed{dur}: {result.raw_listings_fetched} fetched, "
        f"{result.parsed_listings} parsed ({result.new_listings} new, "
        f"{result.price_drops} price drops), {result.notifications_sent} notifications sent."
    )
    if result.errors or result.failed_sources:
        summary += f" Warnings: {'; '.join(result.errors or result.failed_sources)}"

    return _redirect_with_msg(request, summary, is_error=bool(result.failed_sources))


@router.get("/pipeline/status")
async def pipeline_status(request: Request):
    """Lightweight check to query whether a pipeline run is currently active."""
    scheduler = getattr(request.app.state, "scheduler", None)
    is_running = False
    active_run_id = None
    if scheduler is not None:
        is_running = getattr(scheduler, "_run_lock", None) is not None and scheduler._run_lock.locked()
        active_run_id = getattr(scheduler, "active_run_id", None)
    return JSONResponse({"is_running": is_running, "active_run_id": active_run_id})
