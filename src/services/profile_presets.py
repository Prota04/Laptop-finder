"""Premade search profiles.

The catalog lives here, not in config.json: picking a premade profile copies
it into the user's profiles, where it can be edited like one of their own.
Profiles the user made themselves are never touched. Profiles made from
answers instead come from :mod:`src.services.profile_builder`.

None has a lowest price or an age limit: nobody who picks one asked for them,
and in December 2026 they hid most of the ads that fit (of 2,205 for office work
up to 1,600 BAM, all but 512). Prices are in BAM, like every profile filter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from src.config import SearchProfile
from src.utils.i18n import _


@dataclass(frozen=True)
class Preset:
    """One premade profile."""

    key: str
    summary: str
    profile: Mapping[str, Any]  # SearchProfile fields; "active" is set when added

    @property
    def name(self) -> str:
        return str(self.profile["name"])


def _preset(key: str, summary: str, **profile: Any) -> Preset:
    profile.setdefault("description", summary)
    return Preset(key=key, summary=summary, profile=profile)


_USED_OK = ["new", "used", "refurbished"]

PRESETS: tuple[Preset, ...] = (
    _preset(
        "best-value",
        "An all-rounder: a good laptop at a fair price, with every part counted.",
        name="Best Value Laptop",
        filters={
            "price_max": 2500, "ram_min_gb": 16, "storage_min_gb": 500,
            "storage_type_required": "SSD", "condition_allowed": [*_USED_OK, "unknown"],
            "exclude_damaged": True,
        },
        weights={
            "price_value": 28.93, "gpu_score": 17.18, "ram": 15.91,
            "cpu_score": 13.57, "storage": 9.04, "distance": 9.04, "condition": 6.33,
        },
    ),
    _preset(
        "student",
        "Studying and everyday use on a small budget: price first, then a decent CPU.",
        name="Student Basic",
        filters={
            "price_max": 500, "ram_min_gb": 8, "storage_min_gb": 128,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True,
        },
        weights={
            "price_value": 35.91, "cpu_score": 22.73, "ram": 9.09,
            "storage": 9.09, "condition": 9.09, "distance": 9.09, "battery": 5,
        },
    ),
    _preset(
        "cheapest",
        "Browsing, email and documents for as little as possible: the cheapest laptop "
        "that is still fine to use.",
        name="Cheapest Usable",
        mode="cheapest_acceptable",
        filters={
            "price_max": 450, "ram_min_gb": 8, "storage_min_gb": 128,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True,
        },
        weights={
            "price_value": 40, "cpu_score": 25, "condition": 15,
            "distance": 10, "ram": 5, "storage": 5,
        },
    ),
    _preset(
        "office",
        "Documents, spreadsheets and video calls on a dependable laptop in good condition.",
        name="Office & Business",
        filters={
            "price_max": 900, "ram_min_gb": 8, "storage_min_gb": 256,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True,
        },
        weights={
            "price_value": 30, "cpu_score": 25, "condition": 10,
            "ram": 10, "storage": 10, "distance": 5, "battery": 5, "screen": 5,
        },
    ),
    _preset(
        "programming",
        "Compiling, containers and many open tools: a fast CPU and plenty of memory.",
        name="Programming",
        filters={
            "price_max": 2000, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True,
        },
        weights={
            "cpu_score": 30, "ram": 25, "price_value": 25,
            "storage": 10, "condition": 5, "distance": 5,
        },
    ),
    _preset(
        "gaming-budget",
        "Games on a budget: a dedicated graphics card, then the price.",
        name="Gaming Budget",
        filters={
            "price_max": 1100, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "dedicated_gpu_required": True,
            "condition_allowed": _USED_OK, "exclude_damaged": True,
        },
        weights={
            "gpu_score": 31.82, "price_value": 27.27, "cpu_score": 18.18,
            "distance": 9.09, "ram": 4.55, "storage": 4.55, "condition": 4.55,
        },
    ),
    _preset(
        "gaming-performance",
        "Recent games at good settings: a strong dedicated graphics card comes first.",
        name="Gaming Performance",
        filters={
            "price_max": 3000, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "dedicated_gpu_required": True,
            "condition_allowed": _USED_OK, "exclude_damaged": True,
        },
        weights={
            "gpu_score": 35, "price_value": 25, "cpu_score": 20,
            "ram": 10, "storage": 5, "condition": 5,
        },
    ),
    _preset(
        "creative",
        "Photo and video editing: CPU, graphics and memory all count, with room for "
        "big files.",
        name="Photo & Video Editing",
        filters={
            "price_max": 3000, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True,
        },
        weights={
            "cpu_score": 25, "gpu_score": 20, "ram": 15,
            "price_value": 15, "storage": 10, "condition": 5, "screen": 10,
        },
    ),
    _preset(
        "macbook",
        "Only MacBooks (ads that name macOS or a MacBook), best value first.",
        name="Apple MacBook",
        filters={
            "price_max": 3500, "ram_min_gb": 8, "storage_min_gb": 256,
            "required_os": ["macOS"], "condition_allowed": _USED_OK,
            "exclude_damaged": True,
        },
        weights={
            "price_value": 35, "cpu_score": 30, "ram": 15,
            "storage": 10, "condition": 10,
        },
    ),
    _preset(
        "power-per-km",
        "The most CPU and graphics performance for the price, whatever the use.",
        name="Most Power for the Money",
        mode="performance_per_price",
        filters={
            "price_max": 2500, "ram_min_gb": 8,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True,
        },
        weights={
            "cpu_score": 35, "price_value": 30, "gpu_score": 25, "ram": 10,
        },
    ),
)

_BY_KEY = {p.key: p for p in PRESETS}


def get_preset(key: str) -> Preset | None:
    return _BY_KEY.get(key)


def make_profile(preset: Preset, *, name: str | None = None) -> SearchProfile:
    """``preset`` as a profile of the user's own, turned on. Its name and
    description are in the chosen language, and stay as they are when the
    language is changed later."""
    return SearchProfile.model_validate({
        **preset.profile,
        "name": name or _(preset.name),
        "description": _(preset.summary),
        "active": True,
    })


def unique_name(name: str, taken: set[str]) -> str:
    """``name``, or ``name 2``, ``name 3``... when it is taken."""
    if name not in taken:
        return name
    n = 2
    while f"{name} {n}" in taken:
        n += 1
    return f"{name} {n}"


__all__ = ["PRESETS", "Preset", "get_preset", "make_profile", "unique_name"]
