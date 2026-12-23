"""GET /logs — recent fetch/run logs (PRD §17 logging, §14 item 15) and where
the scans of older result pages are."""

from __future__ import annotations

import json

from fastapi import APIRouter, Request

from src.web.presenters import scans

router = APIRouter()


@router.get("/logs")
async def logs_page(request: Request, limit: int = 20):
    storage = request.app.state.storage
    try:
        runs = storage.recent_runs(limit=max(1, min(limit, 200)))
    except Exception:
        runs = []
    for r in runs:
        try:
            r["errors"] = json.loads(r.get("errors_json") or "[]")
        except ValueError:
            r["errors"] = []
    return request.app.state.templates.TemplateResponse(
        request,
        "logs.html",
        {"runs": runs, "scans": scans(storage, request.app.state.config)},
    )
