"""Premade search profiles and the "help me choose" survey.

The catalog lives here, not in config.json: picking a premade profile copies
it into the user's profiles, where it can be edited like one of their own.
Profiles the user made themselves are never touched.

Prices are in BAM, like every profile filter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping

from src.config import SearchProfile
from src.utils.i18n import _

Use = Literal["everyday", "office", "programming", "gaming", "creative", "mac", "any"]
Priority = Literal["balanced", "cheap", "power"]

#: Survey answers, in the order the survey shows them: (key, label, hint).
USES: tuple[tuple[str, str, str], ...] = (
    ("everyday", "Studying and everyday use", "Browsing, documents, video calls, films."),
    ("office", "Office and business work", "Spreadsheets, email and meetings all day."),
    ("programming", "Programming", "Code editors, compiling, containers, many tabs."),
    ("gaming", "Gaming", "Recent games: the graphics card matters most."),
    ("creative", "Photo and video editing", "Big files, editing and exporting."),
    ("mac", "I want a MacBook", "Only Apple laptops."),
    ("any", "Anything: just a great deal", "No particular use in mind."),
)
PRIORITIES: tuple[tuple[str, str, str], ...] = (
    ("balanced", "Best overall value", "A good laptop at a fair price."),
    ("cheap", "Spend as little as possible", "The cheapest laptop that still does the job."),
    ("power", "Most power for the money", "The fastest hardware for the price."),
)
_PRIORITY_MODE = {"cheap": "cheapest_acceptable", "power": "performance_per_price"}
#: The kind of deal each priority looks for, to rank presets by.
_PRIORITY_PREFERS = {**_PRIORITY_MODE, "balanced": "best_value"}

#: The lowest and highest budget the survey accepts, in BAM.
BUDGET_RANGE = (100, 20000)


@dataclass(frozen=True)
class Preset:
    """One premade profile and the survey answers it suits."""

    key: str
    summary: str
    uses: frozenset[str]
    profile: Mapping[str, Any]  # SearchProfile fields; "active" is set when added

    @property
    def name(self) -> str:
        return str(self.profile["name"])

    @property
    def price_min(self) -> float:
        return float(self.profile["filters"]["price_min"])

    @property
    def price_max(self) -> float:
        return float(self.profile["filters"]["price_max"])

    @property
    def mode(self) -> str:
        return str(self.profile.get("mode", "best_value"))


def _preset(key: str, summary: str, uses: set[str], **profile: Any) -> Preset:
    profile.setdefault("description", summary)
    return Preset(key=key, summary=summary, uses=frozenset(uses), profile=profile)


_USED_OK = ["new", "used", "refurbished"]

PRESETS: tuple[Preset, ...] = (
    _preset(
        "best-value",
        "An all-rounder: a good laptop at a fair price, with every part counted.",
        {"any"},
        name="Best Value Laptop",
        filters={
            "price_min": 1500, "price_max": 2500, "ram_min_gb": 16, "storage_min_gb": 500,
            "storage_type_required": "SSD", "condition_allowed": [*_USED_OK, "unknown"],
            "exclude_damaged": True, "max_listing_age_hours": 240,
        },
        weights={
            "price_value": 28.93, "gpu_score": 17.18, "ram": 15.91,
            "cpu_score": 13.57, "storage": 9.04, "distance": 9.04, "condition": 6.33,
        },
    ),
    _preset(
        "student",
        "Studying and everyday use on a small budget: price first, then a decent CPU.",
        {"everyday"},
        name="Student Basic",
        filters={
            "price_min": 150, "price_max": 500, "ram_min_gb": 8, "storage_min_gb": 128,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True, "max_listing_age_hours": 168,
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
        {"everyday", "any"},
        name="Cheapest Usable",
        mode="cheapest_acceptable",
        filters={
            "price_min": 100, "price_max": 450, "ram_min_gb": 8, "storage_min_gb": 128,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True, "max_listing_age_hours": 168,
        },
        weights={
            "price_value": 40, "cpu_score": 25, "condition": 15,
            "distance": 10, "ram": 5, "storage": 5,
        },
    ),
    _preset(
        "office",
        "Documents, spreadsheets and video calls on a dependable laptop in good condition.",
        {"office", "everyday"},
        name="Office & Business",
        filters={
            "price_min": 300, "price_max": 900, "ram_min_gb": 8, "storage_min_gb": 256,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True, "max_listing_age_hours": 168,
        },
        weights={
            "price_value": 30, "cpu_score": 25, "condition": 10,
            "ram": 10, "storage": 10, "distance": 5, "battery": 5, "screen": 5,
        },
    ),
    _preset(
        "programming",
        "Compiling, containers and many open tools: a fast CPU and plenty of memory.",
        {"programming"},
        name="Programming",
        filters={
            "price_min": 800, "price_max": 2000, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True, "max_listing_age_hours": 240,
        },
        weights={
            "cpu_score": 30, "ram": 25, "price_value": 25,
            "storage": 10, "condition": 5, "distance": 5,
        },
    ),
    _preset(
        "gaming-budget",
        "Games on a budget: a dedicated graphics card, then the price.",
        {"gaming"},
        name="Gaming Budget",
        filters={
            "price_min": 400, "price_max": 1100, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "dedicated_gpu_required": True,
            "condition_allowed": ["used", "refurbished"], "exclude_damaged": True,
            "max_listing_age_hours": 72,
        },
        weights={
            "gpu_score": 31.82, "price_value": 27.27, "cpu_score": 18.18,
            "distance": 9.09, "ram": 4.55, "storage": 4.55, "condition": 4.55,
        },
    ),
    _preset(
        "gaming-performance",
        "Recent games at good settings: a strong dedicated graphics card comes first.",
        {"gaming"},
        name="Gaming Performance",
        filters={
            "price_min": 1100, "price_max": 3000, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "dedicated_gpu_required": True,
            "condition_allowed": _USED_OK, "exclude_damaged": True,
            "max_listing_age_hours": 120,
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
        {"creative"},
        name="Photo & Video Editing",
        filters={
            "price_min": 1000, "price_max": 3000, "ram_min_gb": 16, "storage_min_gb": 512,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True, "max_listing_age_hours": 240,
        },
        weights={
            "cpu_score": 25, "gpu_score": 20, "ram": 15,
            "price_value": 15, "storage": 10, "condition": 5, "screen": 10,
        },
    ),
    _preset(
        "macbook",
        "Only MacBooks (ads that name macOS or a MacBook), best value first.",
        {"mac"},
        name="Apple MacBook",
        filters={
            "price_min": 600, "price_max": 3500, "ram_min_gb": 8, "storage_min_gb": 256,
            "required_os": ["macOS"], "condition_allowed": _USED_OK,
            "exclude_damaged": True, "max_listing_age_hours": 240,
        },
        weights={
            "price_value": 35, "cpu_score": 30, "ram": 15,
            "storage": 10, "condition": 10,
        },
    ),
    _preset(
        "power-per-km",
        "The most CPU and graphics performance for the price, whatever the use.",
        {"any"},
        name="Most Power for the Money",
        mode="performance_per_price",
        filters={
            "price_min": 300, "price_max": 2500, "ram_min_gb": 8,
            "storage_type_required": "SSD", "condition_allowed": _USED_OK,
            "exclude_damaged": True, "max_listing_age_hours": 168,
        },
        weights={
            "cpu_score": 35, "price_value": 30, "gpu_score": 25, "ram": 10,
        },
    ),
)

_BY_KEY = {p.key: p for p in PRESETS}


def get_preset(key: str) -> Preset | None:
    return _BY_KEY.get(key)


def tailored(
    preset: Preset,
    *,
    budget: float | None = None,
    priority: str | None = None,
    name: str | None = None,
    active: bool = True,
) -> SearchProfile:
    """``preset`` fitted to a budget and a priority.

    The budget becomes the price ceiling. The floor stays the preset's,
    but never above half the budget, so a smaller budget still finds
    laptops. A priority other than "balanced" sets what "best deal" means.
    A tailored profile's default name says its budget, so it can sit next
    to the preset it came from. Its name and description are in the chosen
    language, and stay as they are when the language is changed later.
    """
    data: dict[str, Any] = {
        **preset.profile,
        "name": _(preset.name),
        "description": _(preset.summary),
        "active": active,
    }
    filters = dict(preset.profile["filters"])
    if budget is not None and budget != preset.price_max:
        filters["price_max"] = float(budget)
        filters["price_min"] = float(min(preset.price_min, round(budget * 0.5, -1)))
        data["name"] = _("{name} (up to {budget} BAM)", name=data["name"], budget=f"{budget:.0f}")
    data["filters"] = filters
    if priority in _PRIORITY_MODE:
        data["mode"] = _PRIORITY_MODE[priority]
    if name:
        data["name"] = name
    return SearchProfile.model_validate(data)


@dataclass(frozen=True)
class Suggestion:
    """A preset fitted to the survey's answers."""

    preset: Preset
    profile: SearchProfile
    why: str


def recommend(use: str, budget: float, priority: str = "balanced", *, limit: int = 3) -> list[Suggestion]:
    """The presets that suit the survey's answers, best first, fitted to them.

    Presets made for ``use`` come first, general ones follow as
    alternatives. Within each, a preset whose own idea of a deal matches
    ``priority`` comes first, then the one whose usual price range holds
    ``budget`` (or is nearest to it).
    """
    wanted_mode = _PRIORITY_PREFERS.get(priority)

    def rank(p: Preset) -> tuple[int, int, float]:
        if p.price_min <= budget <= p.price_max:
            off = 0.0
        else:
            edge = p.price_min if budget < p.price_min else p.price_max
            off = abs(budget - edge) / max(edge, 1.0)
        return (
            0 if use in p.uses else 1,
            0 if p.mode == wanted_mode else 1,
            round(off, 2),
        )

    pool = [p for p in PRESETS if use in p.uses or "any" in p.uses]
    out: list[Suggestion] = []
    for preset in sorted(pool, key=rank)[:limit]:
        out.append(
            Suggestion(
                preset=preset,
                profile=tailored(preset, budget=budget, priority=priority),
                why=_why(preset, use, budget, priority),
            )
        )
    return out


def _why(preset: Preset, use: str, budget: float, priority: str) -> str:
    labels = {key: label.lower() for key, label, _hint in USES} | {"mac": "MacBook buyers"}
    if use in preset.uses and use != "any":
        fits = _("Made for {use}", use=labels[use])
    else:
        fits = _("A general profile")
    lo, hi = preset.price_min, preset.price_max
    if lo <= budget <= hi:
        price = "{budget} BAM is in its usual range ({low}–{high} BAM)"
    else:
        price = "its usual range is {low}–{high} BAM, so it is fitted to {budget} BAM"
    price = _(price, budget=f"{budget:.0f}", low=f"{lo:.0f}", high=f"{hi:.0f}")
    return f"{fits}; {price}."


def unique_name(name: str, taken: set[str]) -> str:
    """``name``, or ``name 2``, ``name 3``... when it is taken."""
    if name not in taken:
        return name
    n = 2
    while f"{name} {n}" in taken:
        n += 1
    return f"{name} {n}"


__all__ = [
    "BUDGET_RANGE",
    "PRESETS",
    "PRIORITIES",
    "Preset",
    "Suggestion",
    "USES",
    "get_preset",
    "recommend",
    "tailored",
    "unique_name",
]
