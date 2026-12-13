"""GET /profiles — active/inactive search profiles (PRD §14 item 1)."""

from __future__ import annotations

from fastapi import APIRouter, Request

router = APIRouter()


@router.get("/profiles")
async def profiles_page(request: Request):
    config = request.app.state.config
    profiles = []
    if config is not None:
        for p in config.profiles:
            filters = p.filters.model_dump(exclude_none=True)
            profiles.append(
                {
                    "name": p.name,
                    "active": p.active,
                    "description": p.description,
                    "notify_min_score": p.notify_min_score,
                    "mode": p.mode,
                    "weights": {k: round(v, 1) for k, v in p.weights.items()},
                    "filters": filters,
                }
            )
    return request.app.state.templates.TemplateResponse(
        request,
        "profiles.html",
        {"profiles": profiles},
    )
