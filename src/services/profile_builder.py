"""The "Help me choose" page's questions, and the profile their answers make.

A profile is built from the answers alone (:func:`build`):

* each ticked use brings what it needs at the least (memory, drive, speed);
  of several uses the most demanding counts;
* how much each thing matters is what the page's steps say (:data:`STEPS`); a
  ticked use only sets the steps to start from;
* what nobody was asked about hides no ad: there is no lowest price and no age
  limit unless the answers have one.

Prices are in BAM, like every profile filter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping
from urllib.parse import urlencode

from src.config import SearchProfile
from src.utils.i18n import _

__all__ = ["BUDGET_RANGE", "NEEDS", "STEPS", "USES", "Answers", "Use", "build", "read_answers"]

#: The lowest and highest budget the page accepts.
BUDGET_RANGE = (100, 20000)
MAX_AGE_DAYS = 365

LITTLE, NORMAL, LOT = "little", "normal", "lot"
#: How much a step counts: (key, label, weight). Tried in December 2026 on 360
#: simulated people who judge their own wishes only roughly: of the 20 ads they
#: would like best, a profile with these weights finds 14, the fixed templates
#: used before 11. Weights further apart did worse, and so did scaling a
#: template's own weights by the step.
STEPS: tuple[tuple[str, str, float], ...] = (
    (LITTLE, "A little", 0.25),
    (NORMAL, "Normal", 1.0),
    (LOT, "A lot", 2.0),
)
_STEP_WEIGHT = {key: weight for key, _label, weight in STEPS}

#: What can matter, in everyday words: (scoring component, label).
NEEDS: tuple[tuple[str, str], ...] = (
    ("price_value", "A good price"),
    ("cpu_score", "Speed"),
    ("gpu_score", "Graphics"),
    ("ram", "Many programs at once"),
    ("storage", "Room for files"),
    ("condition", "Good condition"),
    ("screen", "A good screen"),
    ("battery", "Battery life"),
)


@dataclass(frozen=True)
class Kind:
    """How demanding a use is, asked only of those who tick it."""

    key: str
    label: str
    least: Mapping[str, Any]  # ProfileFilters fields


@dataclass(frozen=True)
class Use:
    """One thing a laptop is for."""

    key: str
    label: str
    hint: str
    name: str  # in the profile's name
    #: The steps to start from, for the needs that are not "normal".
    steps: Mapping[str, str]
    least: Mapping[str, Any] = field(default_factory=dict)
    kinds: tuple[Kind, ...] = ()  # the first is chosen unless another is


#: Scores of 0-100 as in ``hardware_benchmarks``. For graphics, 8 is a Radeon
#: Vega 8, 14 Intel's Iris Xe, 22 a GeForce GTX 1050 and 40 an RTX 3050; for
#: processors, 22 is a Core i5-8250U and 32 a Core i5-1135G7.
USES: tuple[Use, ...] = (
    Use(
        "everyday", "Studying and everyday use", "Browsing, documents, video calls, films.", "Everyday",
        steps={"price_value": LOT, "gpu_score": LITTLE},
        least={"ram_min_gb": 8, "storage_min_gb": 128},
    ),
    Use(
        "office", "Office and business work", "Spreadsheets, email and meetings all day.", "Office",
        steps={"price_value": LOT, "cpu_score": LOT, "gpu_score": LITTLE},
        least={"ram_min_gb": 8, "storage_min_gb": 256},
    ),
    Use(
        "programming", "Programming", "Code editors, compiling, containers, many tabs.", "Programming",
        steps={"price_value": LOT, "cpu_score": LOT, "gpu_score": LITTLE, "ram": LOT},
        kinds=(
            Kind("big", "Big projects, containers, many tools",
                 {"ram_min_gb": 16, "storage_min_gb": 512, "cpu_min_score": 22}),
            Kind("small", "Learning and smaller projects", {"ram_min_gb": 8, "storage_min_gb": 256}),
        ),
    ),
    Use(
        "gaming", "Gaming", "The graphics card matters most.", "Gaming",
        steps={"price_value": LOT, "cpu_score": LOT, "gpu_score": LOT, "battery": LITTLE},
        kinds=(
            Kind("recent", "Recent games",
                 {"ram_min_gb": 16, "storage_min_gb": 512, "gpu_min_score": 20}),
            Kind("light", "Older or simple games", {"ram_min_gb": 8, "storage_min_gb": 256, "gpu_min_score": 8}),
        ),
    ),
    Use(
        "creative", "Photo and video editing", "Big files, editing and exporting.", "Photo & Video",
        steps={"cpu_score": LOT, "gpu_score": LOT, "ram": LOT, "screen": LOT, "battery": LITTLE},
        kinds=(
            Kind("video", "Video and big projects",
                 {"ram_min_gb": 16, "storage_min_gb": 512, "cpu_min_score": 32}),
            Kind("photo", "Photos and short clips", {"ram_min_gb": 8, "storage_min_gb": 256}),
        ),
    ),
    Use(
        "mac", "I want a MacBook", "Only Apple laptops.", "MacBook",
        steps={"price_value": LOT, "cpu_score": LOT, "gpu_score": LITTLE},
        least={"ram_min_gb": 8, "required_os": ["macOS"]},
    ),
    Use(
        "any", "Anything: just a great deal", "No particular use in mind.", "All-round",
        steps={"price_value": LOT},
        least={"ram_min_gb": 8},
    ),
)
_BY_KEY = {use.key: use for use in USES}

#: Whatever the use: a hard disk makes any laptop slow, and faults the ad
#: admits to are for those who look for them. "unknown" is an ad that doesn't
#: say if the laptop is new or used.
_ALWAYS = {
    "storage_type_required": "SSD",
    "condition_allowed": ["new", "used", "refurbished", "unknown"],
    "exclude_damaged": True,
}


@dataclass(frozen=True)
class Answers:
    """What the page's form says."""

    uses: tuple[str, ...] = ()
    kinds: Mapping[str, str] = field(default_factory=dict)  # use -> how demanding
    steps: Mapping[str, str] = field(default_factory=dict)  # need -> step, where answered
    budget: float | None = None
    cheapest: bool = False
    price_min: float | None = None
    max_age_days: int | None = None

    def kind(self, use: Use) -> Kind | None:
        """How demanding ``use`` is: as answered, or else its first kind."""
        chosen = [k for k in use.kinds if k.key == self.kinds.get(use.key)]
        return (chosen or [*use.kinds, None])[0]

    def step(self, need: str) -> str:
        """How much ``need`` matters: as answered, or else as the ticked uses have it."""
        return self.steps.get(need) or starting_step(need, self.uses)

    def fields(self) -> list[tuple[str, str]]:
        """The answers as form fields, for :func:`read_answers`."""
        out = [("use", use) for use in self.uses]
        out += [(f"kind_{use}", kind) for use, kind in self.kinds.items() if use in self.uses]
        out += [(f"step_{need}", self.step(need)) for need, _label in NEEDS]
        for name, value in (("budget", self.budget), ("price_min", self.price_min), ("max_age_days", self.max_age_days)):
            if value is not None:
                out.append((name, f"{value:g}"))
        if self.cheapest:
            out.append(("cheapest", "on"))
        return out

    def query(self) -> str:
        return urlencode(self.fields())


def starting_step(need: str, uses: Iterable[str]) -> str:
    """The step ``uses`` set ``need`` to: the highest that any of them has."""
    steps = [_BY_KEY[use].steps.get(need, NORMAL) for use in uses]
    return max(steps, key=_STEP_WEIGHT.__getitem__, default=NORMAL)


def _number(raw: Any, low: float, high: float, wrong: str, errors: list[str]) -> float | None:
    """A number between ``low`` and ``high``; None when empty or, with an error, not one."""
    text = str(raw or "").strip().replace(" ", "").replace(",", "")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        errors.append(_("'{value}' is not a number.", value=raw))
        return None
    if not low <= value <= high:
        errors.append(_(wrong, low=f"{low:g}", high=f"{high:g}"))
        return None
    return value


def read_answers(form: Any) -> tuple[Answers, list[str]]:
    """The answers in a query or a form, and what is wrong with them."""
    errors: list[str] = []
    ticked = set(form.getlist("use"))
    uses = tuple(use.key for use in USES if use.key in ticked)
    if len(uses) > 1:  # "anything" says nothing beside a use of its own
        uses = tuple(use for use in uses if use != "any")
    if not uses:
        errors.append(_("Pick what you will use the laptop for."))
    before = len(errors)
    budget = _number(
        form.get("budget"), *BUDGET_RANGE, "Enter a budget between {low} and {high} BAM.", errors)
    if budget is None and len(errors) == before:
        errors.append(_("Enter the most you would pay."))
    price_min = _number(
        form.get("price_min"), 0, budget or BUDGET_RANGE[1],
        "The lowest price must be between {low} and {high} BAM.", errors)
    days = _number(form.get("max_age_days"), 1, MAX_AGE_DAYS, "Enter between {low} and {high} days.", errors)
    return Answers(
        uses=uses,
        kinds={
            use.key: str(form.get(f"kind_{use.key}")) for use in USES
            if form.get(f"kind_{use.key}") in {k.key for k in use.kinds}
        },
        steps={
            need: str(form.get(f"step_{need}")) for need, _label in NEEDS
            if form.get(f"step_{need}") in _STEP_WEIGHT
        },
        budget=budget,
        cheapest=bool(form.get("cheapest")),
        price_min=price_min or None,
        max_age_days=int(days) if days is not None else None,
    ), errors


def _least(answers: Answers) -> dict[str, Any]:
    """What the ticked uses need between them."""
    least: dict[str, Any] = {}
    for use in (_BY_KEY[key] for key in answers.uses):
        kind = answers.kind(use)
        for name, value in {**use.least, **(kind.least if kind else {})}.items():
            least[name] = value if isinstance(value, list) else max(value, least.get(name, 0))
    return least


def build(answers: Answers, *, name: str | None = None) -> SearchProfile:
    """The profile ``answers`` ask for, turned on. Its name and description are
    in the chosen language, and stay as they are when the language is changed."""
    uses = [_BY_KEY[key] for key in answers.uses]
    filters = {**_ALWAYS, **_least(answers)}
    if answers.budget is not None:
        filters["price_max"] = answers.budget
    if answers.price_min is not None:
        filters["price_min"] = answers.price_min
    if answers.max_age_days is not None:
        filters["max_listing_age_hours"] = answers.max_age_days * 24
    # The distance counts only while a location is set, so it needs no question.
    points = {need: _STEP_WEIGHT[answers.step(need)] for need, _label in NEEDS} | {"distance": 1.0}
    total = sum(points.values())
    title = " + ".join(_(use.name) for use in uses)
    if answers.budget is not None:
        title = _("{name} (up to {budget} BAM)", name=title, budget=f"{answers.budget:g}")
    return SearchProfile.model_validate({
        "name": name or title,
        "description": _("For: {uses}.", uses=", ".join(_(use.label) for use in uses)),
        "active": True,
        "mode": "cheapest_acceptable" if answers.cheapest else "best_value",
        "filters": filters,
        "weights": {need: round(100 * p / total, 2) for need, p in points.items()},
    })
