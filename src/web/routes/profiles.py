"""GET /profiles — active/inactive search profiles (PRD §14 item 1).

POST /profiles/{name}/active turns one on or off from its badge.
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from src.web.routes.settings_editor import (
    _extract_form_data,
    _format_validation_errors,
    _get_config,
    _rebuild_config,
    _save_and_reload,
)

router = APIRouter()

_PAGE = "/profiles"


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


def _back(kind: str, message: str) -> RedirectResponse:
    """Back to the page with a ``flash`` or ``error`` banner. The page's
    script puts the reader back where they were scrolled."""
    return RedirectResponse(f"{_PAGE}?{kind}={quote(message)}", status_code=303)


@router.post("/profiles/{profile_name:path}/active")
async def profile_set_active(request: Request, profile_name: str):
    """Turn a profile on (``active=true``) or off (``active=false``).

    The form names the state wanted rather than "toggle", so a double click
    or a resent form leaves it as the user saw it. Saved like the profile
    editor: validated, written to config.json, and handed to the scheduler
    for the next check.
    """
    config = _get_config(request)
    if config is None:
        return _back("error", "No configuration loaded.")
    form = await _extract_form_data(request)
    wanted = str(form.get("active") or "").strip().lower()
    if wanted not in ("true", "false"):
        return _back("error", "Say whether to turn the profile on or off.")
    active = wanted == "true"

    position = next((i for i, p in enumerate(config.profiles) if p.name == profile_name), None)
    if position is None:
        return _back("error", f"Profile '{profile_name}' not found.")
    if config.profiles[position].active == active:
        return _back("flash", f"'{profile_name}' is already {'on' if active else 'off'}.")

    profiles = [p.model_dump(mode="json", exclude_none=True) for p in config.profiles]
    profiles[position]["active"] = active
    try:
        new_cfg = _rebuild_config(config, profiles=profiles)
    except ValidationError as exc:
        return _back("error", f"Not changed: {'; '.join(_format_validation_errors(exc))}")
    _save_and_reload(request, new_cfg)

    if active:
        message = f"Turned '{profile_name}' on. It is used from the next check."
    else:
        message = f"Turned '{profile_name}' off. The next check leaves it out."
        if not new_cfg.active_profiles:
            message += " No profile is on now, so checks score nothing."
    return _back("flash", message)
