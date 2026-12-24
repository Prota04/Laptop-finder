"""Profiles without the full form: from a few answers, or ready-made.

GET  /profiles/choose        — a few questions; with answers, the profile they
                               make and what it finds among the stored ads
GET  /profiles/choose/result — that last part alone, renewed after every answer
GET  /profiles/choose/like/… — on to the answers that ask for laptops like an ad's
POST /profiles/choose/add    — save that profile
GET  /profiles/premade       — every premade profile
POST /profiles/premade/add   — copy one into the config
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.datastructures import QueryParams

from src.config import AppConfig, SearchProfile
from src.models.domain import Listing
from src.services.condition import judged_condition
from src.services.laptop_models import MAKES
from src.services.profile_builder import (
    NEEDS,
    SIZES,
    STEPS,
    USES,
    Answers,
    build,
    differences,
    excluded_makes,
    limit_text,
    minimums,
    read_answers,
    starting_step,
)
from src.services.profile_presets import PRESETS, get_preset, make_profile, unique_name
from src.services.profile_preview import FEW_ADS, Preview, Usual, like_steps, preview_steps
from src.utils.i18n import _, number
from src.utils.pacing import in_slices
from src.web.deal_queries import storage_size
from src.web.presenters import location_text
from src.web.routes.settings_editor import (
    _extract_form_data,
    _format_validation_errors,
    _get_config,
    _rebuild_config,
    _redirect_with_flash,
    _save_and_reload,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_PAGE = "/profiles/choose"
#: "Like this one, but…": what each change is called.
CHANGES = {
    "cheaper": "cheaper", "faster": "faster", "graphics": "better graphics", "smaller": "smaller",
    "screen": "a better screen",
}


def _taken_names(request: Request) -> set[str]:
    config = _get_config(request)
    return {p.name for p in config.profiles} if config is not None else set()


def _to(answers: Answers, before: Answers | None = None) -> str:
    """The page with ``answers``, saying what changed since ``before``."""
    was = f"&{urlencode({'was': before.query()})}" if before is not None else ""
    return f"{_PAGE}?{answers.query()}{was}#your-profile"


def _ad_facts(listing: Listing, answers: Answers) -> list[str]:
    """An example ad in a few words."""
    specs = listing.parsed_specs
    drive = storage_size(specs.storage_gb) if specs.storage_gb else ""
    kind = specs.storage_type if specs.storage_type not in (None, "unknown") else ""
    size = f"{specs.screen_size_inches:g}″" if specs.screen_size_inches else ""
    condition = judged_condition(listing)
    return [fact for fact in (
        specs.cpu.normalized_name,
        specs.gpu.normalized_name if answers.step("gpu_score") == "lot" else None,
        f"{specs.ram_gb} GB" if specs.ram_gb else None,
        f"{drive} {kind}".strip(),
        size or (_("size not stated") if answers.sizes else None),
        _(condition.capitalize()) if condition != "unknown" else None,
        listing.location,
    ) if fact]


def _usual_text(usual: Usual | None) -> str:
    """What the budget usually buys, as a sentence."""
    if usual is None:
        return ""
    facts = [fact for fact in (
        _("{part} or similar", part=usual.cpu) if usual.cpu else None,
        _("{n} GB of memory", n=usual.ram_gb) if usual.ram_gb else None,
        _("from about {year}", year=usual.year) if usual.year else None,
        {"new": _("mostly new"), "used": _("mostly used")}.get(usual.condition or "", _("new and used")),
    ) if fact]
    return _("For {low} to {high} BAM you usually get: {facts}.",
             low=number(usual.low), high=number(usual.high), facts=", ".join(facts))


def _minimum_rows(answers: Answers) -> list[dict[str, Any]]:
    """Each minimum, where it comes from, and what else it can be."""
    as_answered = minimums(replace(answers, limits={}))
    rows = []
    for now, usual in zip(minimums(answers), as_answered):
        key = now.limit.key
        choices = [value for value, _text in now.limit.choices]
        if now.own and now.value is not None and now.value not in choices:
            choices = sorted([*choices, now.value])
        rows.append({
            "name": f"limit_{key}",
            "label": now.limit.label,
            "why": now.why,
            "options": [("", _("{value}, by your answers", value=usual.text) if now.own else now.text, not now.own)]
            + [
                ("any" if value is None else f"{value:g}", limit_text(key, value), now.own and now.value == value)
                for value in (None, *choices) if now.own or value != now.value
            ],
        })
    return rows


async def _preview(request: Request, answers: Answers, config: AppConfig) -> Preview | None:
    """What ``answers`` find now; None when the ads could not be read."""
    try:
        market = await request.app.state.market.get(request.app.state.storage)
        return await in_slices(preview_steps(answers, market, config, now=datetime.now(timezone.utc)))
    except Exception:  # the profile can be made without it
        logger.exception("no preview for the profile")
        return None


async def _result(request: Request, answers: Answers) -> dict[str, Any]:
    """What the results part of the page shows for ``answers``."""
    config = _get_config(request)
    profile = build(answers)
    located = config is not None and bool(config.location.places)
    # The one being changed, while it still exists.
    editing = config.get_profile(answers.profile) if config is not None and answers.profile else None
    preview = await _preview(request, answers, config) if config is not None else None
    before = None
    if was := request.query_params.get("was"):
        before, wrong = read_answers(QueryParams(was))
        before = None if wrong else before
    return {
        "answers": answers,
        "profile": profile,
        "preview": preview,
        "few_ads": FEW_ADS,
        "best": [
            {
                "listing": example.ad.listing,
                "score": example.ad.final_score,
                "facts": _ad_facts(example.ad.listing, answers),
                "changes": [(_(CHANGES[c.key]), c.finds, _to(c.answers, answers)) for c in example.changes],
            }
            for example in preview.best
        ] if preview else [],
        "loosened": [(x.text, x.more, _to(x.answers, answers)) for x in preview.loosened] if preview else [],
        "usual": _usual_text(preview.usual) if preview else "",
        "minimums": _minimum_rows(answers),
        "left_out_makes": ", ".join(MAKES[make] for make in excluded_makes(answers)),
        "place": location_text(config.location) if config is not None else None,
        "changed": ", ".join(differences(before, answers)) if before is not None else "",
        "undo_url": _to(before) if before is not None else None,
        "editing": editing.name if editing is not None else None,
        "name": editing.name if editing is not None else unique_name(profile.name, _taken_names(request)),
        # The distance counts only while a location is set.
        "weights": {need: w for need, w in profile.weights.items() if located or need != "distance"},
        "active_names": [p.name for p in config.active_profiles if p is not editing] if config else [],
        "format_price": request.app.state.format_price,
    }


async def _warm(request: Request) -> None:
    """Read the ads while the visitor is still answering."""
    try:
        await request.app.state.market.get(request.app.state.storage)
    except Exception:  # the page says so once there are answers
        logger.exception("the ads could not be read ahead")


@router.get("/profiles/choose")
async def choose_page(request: Request):
    params = request.query_params
    asked = "use" in params or "budget" in params
    answers, errors = read_answers(params)
    if not asked:
        errors = []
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
            "sizes": SIZES,
            "makes": MAKES,
            **(await _result(request, answers) if asked and not errors else {}),
        },
        status_code=422 if errors else 200,
        background=BackgroundTask(_warm, request),
    )


@router.get("/profiles/choose/result")
async def choose_result(request: Request):
    """The results part alone, for the page's script."""
    answers, errors = read_answers(request.query_params)
    return request.app.state.templates.TemplateResponse(
        request,
        "_profile_result.html",
        {"errors": errors, "answers": answers} if errors else await _result(request, answers),
        status_code=422 if errors else 200,
    )


@router.get("/profiles/choose/like/{source}/{listing_id}")
async def choose_like(request: Request, source: str, listing_id: str):
    """On to the page with answers that ask for laptops like an ad's, or for
    ones that are ``?but=`` cheaper, faster, smaller or have a better screen."""
    config = _get_config(request)
    storage = request.app.state.storage
    row = storage.get_listing(listing_id, source=source)
    if config is None or not row or not row.get("listing_json"):
        return _redirect_with_flash(_PAGE, _("That ad is not stored."))
    listing = Listing.model_validate_json(row["listing_json"])
    market = await request.app.state.market.get(storage)
    like = await in_slices(
        like_steps(listing, request.query_params.get("but"), market, config, now=datetime.now(timezone.utc))
    )
    if like is None:
        return _redirect_with_flash(_PAGE, _("That ad has no price to go by."))
    answers, changed = like
    return RedirectResponse(_to(changed, answers) if changed is not None else _to(answers), status_code=303)


@router.post("/profiles/choose/add")
async def add_chosen(request: Request):
    """Add the profile the answers make, or save it as the one being changed."""
    form = await _extract_form_data(request)
    answers, errors = read_answers(form)
    if errors:
        return _redirect_with_flash(_PAGE, _("Not added: {problem}", problem=" ".join(errors)))
    name = str(form.get("name") or "").strip() or None
    config = _get_config(request)
    profile = build(answers, name=name)
    if answers.profile and not form.get("as_new") and config is not None and config.get_profile(answers.profile):
        return _change(request, config, answers.profile, profile)
    return _add(request, form, profile, back=_PAGE)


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


def _change(request: Request, config: AppConfig, old_name: str, profile: SearchProfile):
    """Save ``profile`` in the place of ``old_name``, which keeps whether it is
    on and the score it alerts from."""
    new = profile.model_dump(mode="json", exclude_none=True)
    others = {p.name for p in config.profiles if p.name != old_name}
    new["name"] = unique_name(profile.name, others)
    profiles = []
    for p in config.profiles:
        data = p.model_dump(mode="json", exclude_none=True)
        if p.name == old_name:
            kept = {key: data[key] for key in ("active", "notify_min_score") if key in data}
            data = {**new, **kept}
        profiles.append(data)
    updates = {"scoring": {"default_profile": new["name"]}} if config.scoring.default_profile == old_name else {}
    try:
        new_cfg = _rebuild_config(config, updates=updates, profiles=profiles)
    except ValidationError as exc:
        problem = "; ".join(_format_validation_errors(exc))
        return _redirect_with_flash(_PAGE, _("Not saved: {problem}", problem=problem))
    _save_and_reload(request, new_cfg)
    saved = _("Profile '{name}' saved successfully.", name=new["name"])
    return _redirect_with_flash("/profiles", f"{saved} {_('It is used from the next check.')}")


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
