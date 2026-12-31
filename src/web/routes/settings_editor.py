"""Module 11 — Config & profile editor routes (CRUD + general settings).

Mutation endpoints that validate through the existing Pydantic models,
write via ``save_config()``'s atomic temp-file strategy, then hot-reload
``app.state.config`` and the scheduler so changes apply immediately.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from starlette.datastructures import FormData, QueryParams

from src.config import (
    LOCAL_OVERRIDE_FILENAME,
    WEEKDAYS,
    WEIGHT_COMPONENTS,
    AppConfig,
    SearchProfile,
    load_config,
    save_config,
)
from src.services import digest
from src.services.alert_threshold import MIN_ADS
from src.services.laptop_models import MAKES
from src.services.profile_builder import SIZES, build, read_answers
from src.services.profile_presets import get_preset, make_profile, unique_name
from src.utils import i18n
from src.utils.i18n import _
from src.web.presenters import location_picker

logger = logging.getLogger(__name__)

router = APIRouter()

# ---- helpers --------------------------------------------------------------- #


def config_written_at(app: Any) -> list[int]:
    """When config.json and its local override were last written."""
    path = app.state.config_path
    files = [Path(path), Path(path).with_name(LOCAL_OVERRIDE_FILENAME)] if path else []
    return [f.stat().st_mtime_ns for f in files if f.is_file()]


def reload_config(app: Any) -> None:
    """Reload config.json and hand it to the dashboard and the scheduler.

    Called after ``save_config()`` so edits apply without a restart, and when
    the file was changed by hand.
    """
    config_path = getattr(app.state, "config_path", None)
    try:
        kwargs: dict[str, Any] = {}
        if config_path:
            kwargs["path"] = config_path
        written = config_written_at(app)  # first, so a change made meanwhile is seen next time
        app.state.config = load_config(**kwargs)
        app.state.config_written_at = written
        i18n.use(app.state.config.language)
        update = getattr(app.state.scheduler, "update_config", None)
        if callable(update):
            update(app.state.config)
        logger.info("Configuration hot-reloaded successfully.")
    except Exception:
        logger.exception("Failed to reload config — keeping previous state.")


# Fields that the general-settings form manages.
_NOTIFICATION_FLOAT_FIELDS = ("minimum_score", "min_price_drop_percent", "cooldown_hours")
_NOTIFICATION_INT_FIELDS = ("max_notifications_per_run",)

#: Each enabled source's fields on that form, named "<field>:<source>".
_SOURCE_FIELDS: dict[str, type[int] | type[float]] = {
    "max_pages": int,
    "older_pages_per_run": int,
    "delay_between_requests_seconds": float,
}
#: The shortest delay between search requests the form accepts (PRD §3.1, §6.5).
MIN_DELAY_SECONDS = 3.0


def _redirect_with_flash(url: str, msg: str) -> RedirectResponse:
    """Redirect (303 → GET) with a flash message in the query string."""
    sep = "&" if "?" in url else "?"
    return RedirectResponse(f"{url}{sep}flash={quote(msg)}", status_code=303)


async def _extract_form_data(request: Request) -> FormData:
    """Extract FormData from request, falling back to urllib.parse.parse_qsl
    if python-multipart is not installed.
    """
    try:
        return await request.form()
    except (AssertionError, Exception):
        body = await request.body()
        pairs = parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        return FormData(pairs)


def _parse_number(
    form: FormData, key: str, cast: type[int] | type[float], errors: list[str]
) -> Any:
    """Number in a form field; ``None`` when empty or, with an error, invalid."""
    raw = str(form.get(key) or "").strip()
    if not raw:
        return None
    try:
        return cast(raw)
    except ValueError:
        wrong = (
            _("{field}: '{value}' is not a whole number") if cast is int
            else _("{field}: '{value}' is not a number")
        )
        errors.append(wrong.format(field=key, value=raw))
        return None


def _parse_words(form: FormData, key: str) -> list[str]:
    """Comma-separated text field as a list."""
    return [word.strip() for word in str(form.get(key) or "").split(",") if word.strip()]


def _parse_makes(form: FormData, key: str, errors: list[str]) -> list[str] | None:
    """Makers' names separated by commas, as :data:`MAKES` keys them."""
    makes = [word.lower() for word in _parse_words(form, key)]
    if unknown := [make for make in makes if make not in MAKES]:
        errors.append(_("Make: '{names}' is not one of {known}", names=", ".join(unknown),
                        known=", ".join(MAKES.values())))
    return makes or None


def _parse_profile_form(form: FormData, errors: list[str]) -> dict[str, Any]:
    """Convert flat HTML form data into a nested SearchProfile dict.

    HTML forms submit everything as strings.  This helper converts numeric
    fields, collects multi-select checkboxes, and structures the weights
    sub-dict expected by the ``SearchProfile`` Pydantic model. Fields that
    are not numbers are reported in ``errors``.
    """
    filters: dict[str, Any] = {
        "price_min": _parse_number(form, "price_min", float, errors),
        "price_max": _parse_number(form, "price_max", float, errors),
        "ram_min_gb": _parse_number(form, "ram_min_gb", int, errors),
        "storage_min_gb": _parse_number(form, "storage_min_gb", int, errors),
        "max_listing_age_hours": _parse_number(form, "max_listing_age_hours", int, errors),
        "dedicated_gpu_required": form.get("dedicated_gpu_required") == "on" or None,
        "cpu_min_score": _parse_number(form, "cpu_min_score", float, errors),
        "gpu_min_score": _parse_number(form, "gpu_min_score", float, errors),
        "exclude_damaged": form.get("exclude_damaged") == "on" or None,
        "condition_allowed": [str(c) for c in form.getlist("condition_allowed")] or None,
        "seller_type_allowed": [str(c) for c in form.getlist("seller_type_allowed")] or None,
        "excluded_keywords": _parse_words(form, "excluded_keywords") or None,
        "required_os": _parse_words(form, "required_os") or None,
        "sizes": [str(size) for size in form.getlist("sizes")] or None,
        "makes": _parse_makes(form, "makes", errors),
        "excluded_makes": _parse_makes(form, "excluded_makes", errors),
    }
    storage_type = str(form.get("storage_type_required") or "any").strip()
    if storage_type != "any":
        filters["storage_type_required"] = storage_type

    weights = {
        key: _parse_number(form, f"weight_{key}", float, errors) for key in sorted(WEIGHT_COMPONENTS)
    }
    profile: dict[str, Any] = {
        "name": str(form.get("name") or "").strip(),
        "active": form.get("active") == "on",
        "description": str(form.get("description") or "").strip() or None,
        "mode": str(form.get("mode") or "").strip() or None,
        "notify_min_score": _parse_number(form, "notify_min_score", float, errors),
        "filters": {k: v for k, v in filters.items() if v is not None},
        "weights": {k: v for k, v in weights.items() if v is not None},
        "preferred_sizes": [str(size) for size in form.getlist("preferred_sizes")] or None,
        "preferred_makes": _parse_makes(form, "preferred_makes", errors),
    }
    return {k: v for k, v in profile.items() if v is not None}


def _form_values(form: FormData) -> dict[str, Any]:
    """What the user typed, in the shape the profile form is pre-filled from."""
    values: dict[str, Any] = {k: v for k, v in form.items() if not k.startswith("weight_")}
    for key in ("condition_allowed", "seller_type_allowed", "sizes", "preferred_sizes"):
        values[key] = form.getlist(key)
    values["weights"] = {
        k.removeprefix("weight_"): v for k, v in form.items() if k.startswith("weight_")
    }
    return values


def _get_config(request: Request) -> AppConfig | None:
    """The current config, with what was changed in its file by hand since the
    app read it: saving the config would undo that."""
    app = request.app
    if config_written_at(app) != app.state.config_written_at:
        reload_config(app)
    return getattr(app.state, "config", None)


def _get_config_path(request: Request) -> str | None:
    """Retrieve the config file path from app state."""
    return getattr(request.app.state, "config_path", None)


def _save_and_reload(
    request: Request,
    new_cfg: AppConfig,
) -> None:
    """Persist validated config to disk and hot-reload app state."""
    if config_written_at(request.app) != request.app.state.config_written_at:
        raise HTTPException(409, _(
            "config.json was changed by hand and has a mistake, so nothing was saved. "
            "Correct the file and try again; the log says what is wrong."
        ))
    config_path = _get_config_path(request)
    kwargs: dict[str, Any] = {}
    if config_path:
        kwargs["path"] = config_path
    save_config(new_cfg, **kwargs)
    reload_config(request.app)


def _rebuild_config(
    current_cfg: AppConfig,
    *,
    updates: dict[str, Any] | None = None,
    profiles: list[dict[str, Any]] | None = None,
) -> AppConfig:
    """Dump the current config, apply selective updates, and re-validate.

    Sections NOT managed by the GUI (sources, exchange_rates, customs, etc.)
    are preserved verbatim.
    """
    data = current_cfg.model_dump(mode="json", exclude_none=True)
    if updates:
        for key, value in updates.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key].update(value)
            else:
                data[key] = value
    if profiles is not None:
        data["profiles"] = profiles
    return AppConfig.model_validate(data)


def _source_form(config: AppConfig) -> dict[str, Any]:
    """The enabled sources' fetch limits, as the form names them."""
    return {
        f"{field}:{source.name}": f"{getattr(source, field):g}"
        for source in config.enabled_sources
        for field in _SOURCE_FIELDS
    }


def _sources_update(form: FormData, config: AppConfig, errors: list[str]) -> list[dict[str, Any]]:
    """Every source, with the fetch limits in ``form``; a field left empty or
    out keeps its value. A delay below :data:`MIN_DELAY_SECONDS` can only be
    kept, not chosen."""
    out = []
    for source in config.sources:
        data = source.model_dump(mode="json", exclude_none=True)
        for field, cast in _SOURCE_FIELDS.items():
            value = _parse_number(form, f"{field}:{source.name}", cast, errors)
            if value is None:
                continue
            if field == "delay_between_requests_seconds" and value < MIN_DELAY_SECONDS and value != data[field]:
                errors.append(_(
                    "{source}: requests must be at least {seconds} seconds apart",
                    source=source.name, seconds=f"{MIN_DELAY_SECONDS:g}",
                ))
            data[field] = value
        out.append(data)
    return out


def location_update(form: FormData, errors: list[str]) -> dict[str, Any]:
    """The location section from the location picker's fields: the chosen
    places (none turns location off), "also ads within" and its distance.
    With no place chosen, the mode and distance are kept as they were."""
    places = [str(v).strip() for v in form.getlist("location_places") if str(v).strip()]
    location: dict[str, Any] = {"places": places}
    if places:
        location["mode"] = "area" if form.get("location_nearby") else "strict"
    radius = _parse_number(form, "location_radius_km", float, errors)
    if radius is not None:
        location["radius_km"] = radius
    return location


def location_form(form: FormData | dict[str, Any], config: AppConfig | None) -> dict[str, Any]:
    """The location picker as ``form`` left it, or as saved when it holds no location."""
    saved = config.location if config is not None else None
    if "location" not in form:
        return location_picker(
            saved.places if saved else (),
            nearby=saved.mode == "area" if saved else True,
            radius_km=saved.radius_km if saved else 50,
        )
    getlist = getattr(form, "getlist", None)
    places = getlist("location_places") if callable(getlist) else form.get("location_places", [])
    return location_picker(
        places,
        nearby=bool(form.get("location_nearby")),
        radius_km=form.get("location_radius_km") or (saved.radius_km if saved else 50),
    )


def save_location(request: Request, form: FormData) -> list[str]:
    """Save the location in ``form`` and reload: what is wrong with it, or
    nothing once it is saved. Every other setting is kept."""
    config = _get_config(request)
    if config is None:
        return [_("No configuration loaded.")]
    errors: list[str] = []
    location = location_update(form, errors)
    if errors:
        return [_("Distance: enter a number of kilometres.")]
    try:
        new_cfg = _rebuild_config(config, updates={"location": location})
    except ValidationError as exc:
        names = {"radius_km": "Distance: ", "mode": "Mode: "}
        errors = []
        for err in exc.errors(include_url=False):
            msg = err["msg"].removeprefix("Value error, ")
            errors.append(names.get(str(err["loc"][-1]), "") + msg[:1].upper() + msg[1:])
        return errors
    _save_and_reload(request, new_cfg)
    return []


def _profile_to_form_dict(profile: SearchProfile) -> dict[str, Any]:
    """Flatten a SearchProfile into a dict suitable for pre-filling forms."""
    d = profile.model_dump(mode="json", exclude_none=True)
    # Flatten filters to top level for easy form access.
    filters = d.pop("filters", {})
    d.update(filters)
    for key in ("excluded_keywords", "required_os"):
        d[key] = ", ".join(d.get(key, []))
    for key in ("makes", "excluded_makes", "preferred_makes"):
        d[key] = ", ".join(MAKES.get(make, make) for make in d.get(key, []))
    d["weights"] = {k: round(v, 2) for k, v in d["weights"].items()}
    return d


def _still_answers(answers: str, made: SearchProfile | None, saved: SearchProfile) -> bool:
    """Whether ``answers`` still say what ``saved`` does: the form can change
    more than the questions ask. ``made`` is the profile the form was opened
    on; a new one is what the answers make."""
    if made is None:
        read, errors = read_answers(QueryParams(answers))
        if errors:
            return False
        made = build(read)

    def asks(p: SearchProfile) -> Any:
        return p.mode, p.filters, p.preferred_sizes, p.preferred_makes, {
            key: round(weight, 1) for key, weight in p.weights.items() if weight
        }

    return asks(made) == asks(saved)


def _format_validation_errors(exc: ValidationError) -> list[str]:
    """Extract human-readable error strings from a Pydantic ValidationError."""
    errors = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        errors.append(f"{loc}: {err['msg']}")
    return errors


# ---- profile list ---------------------------------------------------------- #


@router.get("/settings/profiles")
async def profiles_list(request: Request):
    config = _get_config(request)
    profile_list = list(config.profiles) if config else []
    flash = request.query_params.get("flash", "")
    return request.app.state.templates.TemplateResponse(
        request,
        "settings_profiles.html",
        {"profiles": profile_list, "flash": flash},
    )


# ---- new profile ----------------------------------------------------------- #


@router.get("/settings/profiles/new")
async def profile_new_form(request: Request):
    """An empty form, or one filled in from a premade profile (``?preset=``) or
    from the answers of the "Help me choose" page (``?use=...``)."""
    form_data: dict[str, Any] = {}
    profile = None
    preset = get_preset(request.query_params.get("preset", ""))
    if preset is not None:
        profile = make_profile(preset)
    elif "use" in request.query_params:
        answers, errors = read_answers(request.query_params)
        profile = build(answers) if not errors else None
    if profile is not None:
        form_data = _profile_to_form_dict(profile)
        config = _get_config(request)
        taken = {p.name for p in config.profiles} if config else set()
        form_data["name"] = unique_name(profile.name, taken)
    return request.app.state.templates.TemplateResponse(
        request,
        "settings_profile_form.html",
        {
            "form_data": form_data,
            "errors": [],
            "is_new": True,
            "weight_components": sorted(WEIGHT_COMPONENTS),
            "size_choices": SIZES,
        },
    )


# ---- edit profile ---------------------------------------------------------- #


@router.get("/settings/profiles/{profile_name:path}/edit")
async def profile_edit_form(request: Request, profile_name: str):
    config = _get_config(request)
    if config is None:
        return _redirect_with_flash("/settings/profiles", _("No configuration loaded."))

    profile = config.get_profile(profile_name)
    if profile is None:
        return _redirect_with_flash(
            "/settings/profiles", _("Profile '{name}' not found.", name=profile_name)
        )

    form_data = _profile_to_form_dict(profile)
    return request.app.state.templates.TemplateResponse(
        request,
        "settings_profile_form.html",
        {
            "form_data": form_data,
            "errors": [],
            "is_new": False,
            "original_name": profile_name,
            "weight_components": sorted(WEIGHT_COMPONENTS),
            "size_choices": SIZES,
        },
    )


# ---- save profile (create or update) --------------------------------------- #


@router.post("/settings/profiles/save")
async def profile_save(request: Request):
    config = _get_config(request)
    if config is None:
        return _redirect_with_flash("/settings/profiles", _("No configuration loaded."))

    form = await _extract_form_data(request)
    original_name = str(form.get("original_name", "")).strip()
    is_new = form.get("is_new") == "true"
    errors: list[str] = []
    form_dict = _parse_profile_form(form, errors)

    def form_again(messages: list[str]):
        return request.app.state.templates.TemplateResponse(
            request,
            "settings_profile_form.html",
            {
                "form_data": _form_values(form),
                "errors": messages,
                "is_new": is_new,
                "original_name": original_name,
                "weight_components": sorted(WEIGHT_COMPONENTS),
                "size_choices": SIZES,
            },
            status_code=422,
        )

    if errors:
        return form_again(errors)

    # --- validate the profile in isolation first ---
    try:
        profile = SearchProfile.model_validate(form_dict)
    except ValidationError as exc:
        return form_again(_format_validation_errors(exc))
    opened = None if is_new else config.get_profile(original_name)
    answers = str(form.get("answers") or "") if opened is None else opened.answers
    if answers and _still_answers(answers, opened, profile):
        form_dict["answers"] = answers

    # --- rebuild profiles list ---
    other_names = {p.name for p in config.profiles if is_new or p.name != original_name}
    if form_dict["name"] in other_names:
        return form_again([_("A profile named '{name}' already exists.", name=form_dict["name"])])
    profiles = [p.model_dump(mode="json", exclude_none=True) for p in config.profiles]
    position = next(
        (i for i, p in enumerate(profiles) if not is_new and p["name"] == original_name), None
    )
    if position is None:
        profiles.append(form_dict)
    else:
        profiles[position] = form_dict

    # --- validate the full config ---
    updates: dict[str, Any] = {}
    if position is not None and config.scoring.default_profile == original_name:
        updates["scoring"] = {"default_profile": form_dict["name"]}
    elif not config.profiles:
        updates["scoring"] = {"default_profile": form_dict["name"]}
    try:
        new_cfg = _rebuild_config(config, updates=updates, profiles=profiles)
    except ValidationError as exc:
        return form_again(_format_validation_errors(exc))

    _save_and_reload(request, new_cfg)
    return _redirect_with_flash(
        "/settings/profiles",
        _("Profile '{name}' saved successfully.", name=form_dict["name"]),
    )


# ---- delete profile -------------------------------------------------------- #


@router.post("/settings/profiles/{profile_name:path}/delete")
async def profile_delete(request: Request, profile_name: str):
    config = _get_config(request)
    if config is None:
        return _redirect_with_flash("/settings/profiles", _("No configuration loaded."))

    remaining = [
        p.model_dump(mode="json", exclude_none=True)
        for p in config.profiles
        if p.name != profile_name
    ]

    if len(remaining) == len(config.profiles):
        return _redirect_with_flash(
            "/settings/profiles", _("Profile '{name}' not found.", name=profile_name)
        )

    updates: dict[str, Any] = {}
    if remaining and config.scoring.default_profile == profile_name:
        successor = next((p for p in remaining if p["active"]), remaining[0])
        updates["scoring"] = {"default_profile": successor["name"]}
    try:
        new_cfg = _rebuild_config(config, updates=updates, profiles=remaining)
    except ValidationError as exc:
        return _redirect_with_flash(
            "/settings/profiles",
            _("Cannot delete: {problem}", problem="; ".join(_format_validation_errors(exc))),
        )

    _save_and_reload(request, new_cfg)
    return _redirect_with_flash(
        "/settings/profiles",
        _("Profile '{name}' deleted.", name=profile_name),
    )


# ---- general settings ------------------------------------------------------ #


@router.get("/settings/general")
async def general_settings_form(request: Request):
    config = _get_config(request)
    form_data: dict[str, Any] = {}
    if config:
        form_data = {
            "language": config.language,
            "check_interval_minutes": config.check_interval_minutes,
            "alert_best_percent": config.notification.alert_best_percent,
            "minimum_score": config.notification.minimum_score,
            "max_notifications_per_run": config.notification.max_notifications_per_run,
            "min_price_drop_percent": config.notification.min_price_drop_percent,
            "cooldown_hours": config.notification.cooldown_hours,
            "desktop_alerts": "on" if "desktop" in config.notification.channels else "off",
            "digest_frequency": config.notification.digest.frequency,
            "digest_weekday": config.notification.digest.weekday,
            "digest_hour": config.notification.digest.hour,
            "digest_deals_per_profile": config.notification.digest.deals_per_profile,
            **_source_form(config),
        }
    return _general_page(request, config, form_data, flash=request.query_params.get("flash", ""))


def _general_page(
    request: Request,
    config: AppConfig | None,
    form_data: dict[str, Any],
    *,
    errors: list[str] | None = None,
    flash: str = "",
    status_code: int = 200,
):
    return request.app.state.templates.TemplateResponse(
        request,
        "settings_general.html",
        {
            "form_data": form_data,
            "min_ads": MIN_ADS,
            "errors": errors or [],
            "flash": flash,
            "languages": i18n.LANGUAGES,
            "location": location_form(form_data, config),
            "sources": config.enabled_sources if config else [],
            "min_delay_seconds": MIN_DELAY_SECONDS,
            "weekdays": WEEKDAYS,
            "alerts_on": config.notification.enabled if config else True,
            "digest_schedule": (
                digest.schedule(
                    config,
                    getattr(request.app.state, "storage", None),
                    datetime.now(timezone.utc),
                )
                if config
                else {}
            ),
            "timezone": config.timezone if config else "",
        },
        status_code=status_code,
    )


@router.post("/settings/general")
async def general_settings_save(request: Request):
    config = _get_config(request)
    if config is None:
        return _redirect_with_flash("/settings", _("No configuration loaded."))

    form = await _extract_form_data(request)
    errors: list[str] = []

    updates: dict[str, Any] = {}

    if "language" in form:
        updates["language"] = str(form["language"])
        if updates["language"] not in i18n.LANGUAGES:
            errors.append(_("Unknown language."))

    interval = _parse_number(form, "check_interval_minutes", int, errors)
    if interval is not None:
        updates["check_interval_minutes"] = interval

    # -- notification fields ---------------------------------------------------
    notif_updates: dict[str, Any] = {}
    for fields, cast in ((_NOTIFICATION_FLOAT_FIELDS, float), (_NOTIFICATION_INT_FIELDS, int)):
        for fld in fields:
            val = _parse_number(form, fld, cast, errors)
            if val is not None:
                notif_updates[fld] = val
    if "alert_best_percent" in form:  # empty: the minimum score for every profile
        notif_updates["alert_best_percent"] = _parse_number(form, "alert_best_percent", float, errors) or 0.0
    if "desktop_alerts" in form:
        others = [c for c in config.notification.channels if c != "desktop"]
        wanted = form["desktop_alerts"] == "on"
        notif_updates["channels"] = [*others, "desktop"] if wanted else others or ["console"]
    if "digest_frequency" in form:
        notif_updates["digest"] = {
            **config.notification.digest.model_dump(),
            "frequency": str(form.get("digest_frequency") or "off").strip(),
            "weekday": str(form.get("digest_weekday") or "monday").strip(),
        }
        for fld in ("hour", "deals_per_profile"):
            val = _parse_number(form, f"digest_{fld}", int, errors)
            if val is not None:
                notif_updates["digest"][fld] = val
    if notif_updates:
        updates["notification"] = notif_updates

    updates["sources"] = _sources_update(form, config, errors)

    if "location" in form:
        updates["location"] = location_update(form, errors)

    if not errors:
        try:
            new_cfg = _rebuild_config(config, updates=updates)
        except ValidationError as exc:
            errors = _format_validation_errors(exc)
    if errors:
        return _general_page(request, config, form, errors=errors, status_code=422)

    _save_and_reload(request, new_cfg)
    return _redirect_with_flash(
        "/settings/general",
        _("General settings saved successfully."),
    )
