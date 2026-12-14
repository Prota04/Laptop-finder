"""Premade profiles: the catalog, the "help me choose" survey and adding one.

GET  /profiles/choose        — a short survey; with answers, the profiles that suit them
GET  /profiles/premade       — every premade profile
POST /profiles/premade/add   — copy one (fitted to the survey's answers) into the config
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from pydantic import ValidationError

from src.services.profile_presets import (
    BUDGET_RANGE,
    PRESETS,
    PRIORITIES,
    USES,
    get_preset,
    recommend,
    tailored,
    unique_name,
)
from src.web.routes.settings_editor import (
    _extract_form_data,
    _format_validation_errors,
    _get_config,
    _rebuild_config,
    _redirect_with_flash,
    _save_and_reload,
)

router = APIRouter()

_USE_KEYS = {key for key, _, _ in USES}
_PRIORITY_KEYS = {key for key, _, _ in PRIORITIES}


def _budget(raw: Any) -> tuple[float | None, str | None]:
    """A survey budget in BAM, or why it is not one."""
    text = str(raw or "").strip().replace(" ", "").replace(",", "")
    if not text:
        return None, None
    try:
        value = float(text)
    except ValueError:
        return None, f"'{raw}' is not a number."
    lo, hi = BUDGET_RANGE
    if not lo <= value <= hi:
        return None, f"Enter a budget between {lo} and {hi} BAM."
    return value, None


def _answers(params: Any) -> dict[str, Any]:
    use = str(params.get("use") or "")
    priority = str(params.get("priority") or "balanced")
    return {
        "use": use if use in _USE_KEYS else "",
        "priority": priority if priority in _PRIORITY_KEYS else "balanced",
        "budget_text": str(params.get("budget") or "").strip(),
    }


def _taken_names(request: Request) -> set[str]:
    config = _get_config(request)
    return {p.name for p in config.profiles} if config is not None else set()


@router.get("/profiles/choose")
async def choose_page(request: Request):
    answers = _answers(request.query_params)
    budget, error = _budget(answers["budget_text"])
    asked = "use" in request.query_params
    errors: list[str] = []
    if asked and not answers["use"]:
        errors.append("Pick what you will use the laptop for.")
    if asked and error:
        errors.append(error)
    elif asked and budget is None:
        errors.append("Enter the most you would pay.")
    suggestions = []
    if asked and not errors and budget is not None:
        taken = _taken_names(request)
        for s in recommend(answers["use"], budget, answers["priority"]):
            suggestions.append(
                {
                    "preset": s.preset,
                    "profile": s.profile,
                    "why": s.why,
                    "name": unique_name(s.profile.name, taken),
                    "customize_url": "/settings/profiles/new?"
                    + urlencode(
                        {"preset": s.preset.key, "budget": f"{budget:g}", "priority": answers["priority"]}
                    ),
                }
            )
    config = _get_config(request)
    return request.app.state.templates.TemplateResponse(
        request,
        "profile_choose.html",
        {
            "answers": answers,
            "budget": budget,
            "errors": errors,
            "uses": USES,
            "priorities": PRIORITIES,
            "suggestions": suggestions,
            "active_names": [p.name for p in config.active_profiles] if config else [],
        },
        status_code=422 if errors else 200,
    )


@router.get("/profiles/premade")
async def premade_page(request: Request):
    taken = _taken_names(request)
    config = _get_config(request)
    return request.app.state.templates.TemplateResponse(
        request,
        "profile_premade.html",
        {
            "presets": [
                {"preset": p, "profile": tailored(p), "added": p.name in taken} for p in PRESETS
            ],
            "active_names": [p.name for p in config.active_profiles] if config else [],
        },
    )


@router.post("/profiles/premade/add")
async def add_premade(request: Request):
    """Add a premade profile, turned on; optionally turn the others off."""
    back = "/profiles/premade"
    config = _get_config(request)
    if config is None:
        return _redirect_with_flash(back, "No configuration loaded.")
    form = await _extract_form_data(request)
    preset = get_preset(str(form.get("preset") or ""))
    if preset is None:
        return _redirect_with_flash(back, "That premade profile does not exist.")
    budget, error = _budget(form.get("budget"))
    if error:
        return _redirect_with_flash(back, f"Not added: {error}")
    priority = str(form.get("priority") or "")
    name = str(form.get("name") or "").strip() or None
    try:
        profile = tailored(
            preset,
            budget=budget,
            priority=priority if priority in _PRIORITY_KEYS else None,
            name=name,
        )
    except ValidationError as exc:
        return _redirect_with_flash(back, f"Not added: {'; '.join(_format_validation_errors(exc))}")

    added = profile.model_dump(mode="json", exclude_none=True)
    added["name"] = unique_name(profile.name, {p.name for p in config.profiles})
    pause = form.get("pause_others") == "on"
    profiles = [
        {**p.model_dump(mode="json", exclude_none=True), **({"active": False} if pause else {})}
        for p in config.profiles
    ]
    profiles.append(added)
    updates: dict[str, Any] = {}
    if pause or not config.profiles:
        # The default profile is the one shown first; make it the one in use.
        updates["scoring"] = {"default_profile": added["name"]}
    try:
        new_cfg = _rebuild_config(config, updates=updates, profiles=profiles)
    except ValidationError as exc:
        return _redirect_with_flash(back, f"Not added: {'; '.join(_format_validation_errors(exc))}")
    _save_and_reload(request, new_cfg)
    others = " Your other profiles are turned off." if pause and config.active_profiles else ""
    return _redirect_with_flash(
        "/profiles",
        f"Added '{added['name']}' and turned it on.{others} It is used from the next check.",
    )
