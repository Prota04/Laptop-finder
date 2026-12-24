"""GET /logs — recent fetch/run logs (PRD §17 logging, §14 item 15) and where
the scans of older result pages are."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request

from src.services.scheduler import ACCURACY_KEY, FURTHEST_KEY
from src.web.presenters import accuracy_table, scans

router = APIRouter()


def _kept(storage: Any, key: str) -> list[dict[str, Any]]:
    """A list a check left for this page; empty when there is none to read."""
    try:
        kept = json.loads(storage.get_meta(key) or "[]")
    except Exception:
        return []
    return kept if isinstance(kept, list) else []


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
        {
            "runs": runs, "scans": scans(storage, request.app.state.config),
            "accuracy": accuracy_table(_kept(storage, ACCURACY_KEY)),
            "furthest": _kept(storage, FURTHEST_KEY),
        },
    )
