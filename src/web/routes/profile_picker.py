"""Profiles without the full form: from a few answers, or ready-made.

GET  /profiles/choose        — a few questions; with answers, the profile they make
POST /profiles/choose/add    — save that profile
GET  /profiles/premade       — every premade profile
POST /profiles/premade/add   — copy one into the config
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import ValidationError

from src.config import SearchProfile
from src.services.profile_builder import NEEDS, STEPS, USES, build, read_answers, starting_step
from src.services.profile_presets import PRESETS, get_preset, make_profile, unique_name
from src.utils.i18n import _
from src.web.routes.settings_editor import (
    _extract_form_data,
    _format_validation_errors,
    _get_config,
    _rebuild_config,
    _redirect_with_flash,
    _save_and_reload,
)

router = APIRouter()


def _taken_names(request: Request) -> set[str]:
    config = _get_config(request)
    return {p.name for p in config.profiles} if config is not None else set()


@router.get("/profiles/choose")
async def choose_page(request: Request):
    params = request.query_params
    asked = "use" in params or "budget" in params
    answers, errors = read_answers(params)
    if not asked:
        errors = []
    profile = build(answers) if asked and not errors else None
    config = _get_config(request)
    located = config is not None and bool(config.location.places)
    return request.app.state.templates.TemplateResponse(
        request,
        "profile_choose.html",
        {
            "answers": answers,
            "typed": params,
            "errors": errors,
            "uses": USES,
            "steps_from_uses": {
                use.key: {need: starting_step(need, [use.key]) for need, _label in NEEDS} for use in USES
            },
            "needs": NEEDS,
            "steps": STEPS,
            "profile": profile,
            "name": unique_name(profile.name, _taken_names(request)) if profile else "",
            # The distance counts only while a location is set.
            "weights": {
                need: w for need, w in profile.weights.items() if located or need != "distance"
            } if profile else {},
            "active_names": [p.name for p in config.active_profiles] if config else [],
        },
        status_code=422 if errors else 200,
    )


@router.post("/profiles/choose/add")
async def add_chosen(request: Request):
    """Add the profile the answers make."""
    form = await _extract_form_data(request)
    answers, errors = read_answers(form)
    if errors:
        return _redirect_with_flash("/profiles/choose", _("Not added: {problem}", problem=" ".join(errors)))
    name = str(form.get("name") or "").strip() or None
    return _add(request, form, build(answers, name=name), back="/profiles/choose")


@router.get("/profiles/premade")
async def premade_page(request: Request):
    taken = _taken_names(request)
    config = _get_config(request)
    return request.app.state.templates.TemplateResponse(
        request,
        "profile_premade.html",
        {
            "presets": [
                {
                    "preset": p,
                    "profile": make_profile(p),
                    # Under either language's name: it may have been added in the other one.
                    "added": next((name for name in (_(p.name), p.name) if name in taken), None),
                }
                for p in PRESETS
            ],
            "active_names": [p.name for p in config.active_profiles] if config else [],
        },
    )


@router.post("/profiles/premade/add")
async def add_premade(request: Request):
    """Add a premade profile."""
    form = await _extract_form_data(request)
    preset = get_preset(str(form.get("preset") or ""))
    if preset is None:
        return _redirect_with_flash("/profiles/premade", _("That premade profile does not exist."))
    return _add(request, form, make_profile(preset), back="/profiles/premade")


def _add(request: Request, form: Any, profile: SearchProfile, *, back: str):
    """Save ``profile``, turned on; with ``pause_others``, turn the others off."""
    config = _get_config(request)
    if config is None:
        return _redirect_with_flash(back, _("No configuration loaded."))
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
        problem = "; ".join(_format_validation_errors(exc))
        return _redirect_with_flash(back, _("Not added: {problem}", problem=problem))
    _save_and_reload(request, new_cfg)
    message = [_("Added '{name}' and turned it on.", name=added["name"])]
    if pause and config.active_profiles:
        message.append(_("Your other profiles are turned off."))
    message.append(_("It is used from the next check."))
    return _redirect_with_flash("/profiles", " ".join(message))
