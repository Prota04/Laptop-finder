"""The "Help me choose" page's questions, and the profile their answers make.

A profile is built from the answers alone (:func:`build`):

* each ticked use brings what it needs at the least (memory, drive, speed);
  of several uses the most demanding counts, and the visitor can set each of
  these minimums differently (:func:`minimums` says where each comes from);
* how much each thing matters is what the page's steps say (:data:`STEPS`); a
  ticked use only sets the steps to start from;
* what nobody was asked about hides no ad: there is no lowest price and no age
  limit unless the answers have one.

The answers are the page's address (:meth:`Answers.query`): every link on the
page is that address with something changed, and a profile keeps the one it was
made from. Prices are in BAM, like every profile filter.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping
from urllib.parse import urlencode

from src.config import SearchProfile
from src.models.domain import Listing
from src.services.hardware_benchmarks import benchmark_score
from src.services.laptop_models import MAKES, make_of
from src.services.scoring_engine import size_class
from src.services.spec_normalizer import normalize_cpu
from src.utils.i18n import _

__all__ = [
    "BUDGET_RANGE", "LIMITS", "NEEDS", "SIZES", "STEPS", "USES", "Answers", "Limit", "Minimum", "Use",
    "answers_like", "build", "changes_like", "differences", "excluded_makes", "limit_text", "minimums", "read_answers", "starting_step",
]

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

#: Screen sizes, by their names in :data:`src.config.Size`.
SIZES: tuple[tuple[str, str], ...] = (
    ("small", "Up to 14″"),
    ("medium", "15–16″"),
    ("large", "17″ and up"),
)
_SIZE_KEYS = tuple(key for key, _label in SIZES)


@dataclass(frozen=True)
class Limit:
    """A minimum the uses set and the visitor can change."""

    key: str  # the ProfileFilters field
    label: str
    #: From the least to the most: (value, how it is written).
    choices: tuple[tuple[float, str], ...]


#: Hardware scores of 0-100 as in ``hardware_benchmarks``, a little under the
#: part each is named after, whose score depends on the laptop it is in.
LIMITS: tuple[Limit, ...] = (
    Limit("ram_min_gb", "Memory", ((8, "8 GB"), (16, "16 GB"), (32, "32 GB"), (64, "64 GB"))),
    Limit("storage_min_gb", "Drive", ((128, "128 GB"), (256, "256 GB"), (512, "512 GB"), (1024, "1 TB"))),
    Limit("cpu_min_score", "Processor", (
        (11, "Core i5-5300U"), (21, "Core i5-8250U"), (32, "Core i5-1135G7"), (45, "Core i5-1335U"),
        (60, "Ryzen 7 5800H"),
    )),
    Limit("gpu_min_score", "Graphics", (
        (8, "Radeon Vega 8"), (13, "Intel Iris Xe"), (20, "GeForce GTX 1050"), (30, "GeForce GTX 1650"),
        (39, "GeForce RTX 3050"), (53, "GeForce RTX 3060"),
    )),
)
_LIMITS = {limit.key: limit for limit in LIMITS}
_SCORES = ("cpu_min_score", "gpu_min_score")


@dataclass(frozen=True)
class Kind:
    """How demanding a use is, asked only of those who tick it."""

    key: str
    label: str
    least: Mapping[str, float]  # by limit


@dataclass(frozen=True)
class Use:
    """One thing a laptop is for."""

    key: str
    label: str
    hint: str
    name: str  # in the profile's name
    #: The steps to start from, for the needs that are not "normal".
    steps: Mapping[str, str]
    least: Mapping[str, float] = field(default_factory=dict)
    kinds: tuple[Kind, ...] = ()  # the first is chosen unless another is
    not_for_it: tuple[str, ...] = ()  # makes, unless the visitor names them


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
                 {"ram_min_gb": 16, "storage_min_gb": 512, "cpu_min_score": 21}),
            Kind("small", "Learning and smaller projects", {"ram_min_gb": 8, "storage_min_gb": 256}),
        ),
    ),
    Use(
        "gaming", "Gaming", "The graphics card matters most.", "Gaming",
        steps={"price_value": LOT, "cpu_score": LOT, "gpu_score": LOT, "battery": LITTLE},
        kinds=(
            Kind("recent", "Recent games", {"ram_min_gb": 16, "storage_min_gb": 512, "gpu_min_score": 20}),
            Kind("light", "Older or simple games", {"ram_min_gb": 8, "storage_min_gb": 256, "gpu_min_score": 8}),
        ),
        not_for_it=("apple",),  # few games run on macOS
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
        least={"ram_min_gb": 8},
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
    #: Minimums set by the visitor in place of the uses' own; None for no minimum.
    limits: Mapping[str, float | None] = field(default_factory=dict)
    any_drive: bool = False  # a hard disk will do, or a drive the ad doesn't tell the type of
    present_cpu: str | None = None  # of the laptop to be at least as fast as
    sizes: tuple[str, ...] = ()
    size_must: bool = False
    makes: tuple[str, ...] = ()
    make_must: bool = False
    #: The profile being changed; "" for a new one.
    profile: str = ""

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
        out += [(f"limit_{key}", "any" if value is None else f"{value:g}") for key, value in self.limits.items()]
        out += [("size", size) for size in self.sizes] + [("make", make) for make in self.makes]
        for name, value in (
            ("budget", self.budget), ("price_min", self.price_min), ("max_age_days", self.max_age_days),
        ):
            if value is not None:
                out.append((name, f"{value:g}"))
        for name, ticked in (
            ("cheapest", self.cheapest), ("any_drive", self.any_drive),
            ("size_must", self.size_must and self.sizes), ("make_must", self.make_must and self.makes),
        ):
            if ticked:
                out.append((name, "on"))
        for name, text in (("present_cpu", self.present_cpu), ("profile", self.profile)):
            if text:
                out.append((name, text))
        return out

    def query(self) -> str:
        return urlencode(self.fields())


def starting_step(need: str, uses: Iterable[str]) -> str:
    """The step ``uses`` set ``need`` to: the highest that any of them has."""
    steps = [_BY_KEY[use].steps.get(need, NORMAL) for use in uses]
    return max(steps, key=_STEP_WEIGHT.__getitem__, default=NORMAL)


# --------------------------------------------------------------------------- #
# Reading a form
# --------------------------------------------------------------------------- #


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


def _cpu_score(name: str | None) -> tuple[str, float] | None:
    """The processor ``name`` means, as we write it, and its score."""
    cpu = normalize_cpu(name)
    match = benchmark_score("cpu", cpu.canonical) if cpu.canonical and cpu.model else None
    return (cpu.canonical, match.score) if match is not None else None


def _read_limits(form: Any) -> dict[str, float | None]:
    limits: dict[str, float | None] = {}
    for limit in LIMITS:
        raw = str(form.get(f"limit_{limit.key}") or "")
        if raw == "any":
            limits[limit.key] = None
        elif raw:
            highest = 100 if limit.key in _SCORES else limit.choices[-1][0]
            value = _number(raw, 1, highest, "", [])
            if value is not None:
                limits[limit.key] = value if limit.key in _SCORES else int(value)
    return limits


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
    present_cpu = str(form.get("present_cpu") or "").strip()[:60] or None
    if present_cpu and _cpu_score(present_cpu) is None:
        errors.append(_("“{value}” is not a processor we know. Write it like i5-8250U or Ryzen 5 5500U.",
                        value=present_cpu))
    sizes, makes = set(form.getlist("size")), set(form.getlist("make"))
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
        limits=_read_limits(form),
        any_drive=bool(form.get("any_drive")),
        present_cpu=present_cpu,
        sizes=tuple(size for size in _SIZE_KEYS if size in sizes),
        size_must=bool(form.get("size_must")),
        makes=tuple(make for make in MAKES if make in makes),
        make_must=bool(form.get("make_must")),
        profile=str(form.get("profile") or "").strip(),
    ), errors


# --------------------------------------------------------------------------- #
# The minimums, and where each comes from
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Minimum:
    """One of :data:`LIMITS` as the answers have it."""

    limit: Limit
    value: float | None  # None for no minimum
    why: str
    #: Set by the visitor, in place of what the uses need.
    own: bool

    @property
    def text(self) -> str:
        return limit_text(self.limit.key, self.value)


def limit_text(key: str, value: float | None) -> str:
    """How a minimum is written: "16 GB", "like the Core i5-8250U"."""
    if value is None:
        return _("any")
    choice = next((text for least, text in _LIMITS[key].choices if least == value), None)
    if key not in _SCORES:
        return choice or f"{value:g} GB"
    return _("like the {part}", part=choice) if choice else _("score {n}", n=f"{value:g}")


def minimums(answers: Answers) -> list[Minimum]:
    """What the laptop must have at the least, and why."""
    out: list[Minimum] = []
    present = _cpu_score(answers.present_cpu) if answers.present_cpu else None
    for limit in LIMITS:
        if limit.key in answers.limits:
            out.append(Minimum(limit, answers.limits[limit.key], _("you set it"), True))
            continue
        asked: dict[str, float] = {}
        for use in (_BY_KEY[key] for key in answers.uses):
            kind = answers.kind(use)
            least = {**use.least, **(kind.least if kind else {})}.get(limit.key)
            if least is not None:
                name = _(use.label)
                asked[f"{name} ({_(kind.label)})" if kind else name] = least
        value = max(asked.values(), default=None)
        if limit.key == "cpu_min_score" and present and present[1] >= (value or 0):
            out.append(Minimum(limit, present[1], _("your present laptop has the {cpu}", cpu=present[0]), False))
            continue
        names = ", ".join(name for name, least in asked.items() if least == value)
        out.append(Minimum(limit, value, _("you ticked: {uses}", uses=names) if names else "", False))
    return out


def excluded_makes(answers: Answers) -> list[str]:
    """The makes that a ticked use is not for, unless one asks for them."""
    if "mac" in answers.uses or (answers.makes and answers.make_must):
        return []
    return [m for key in answers.uses for m in _BY_KEY[key].not_for_it if m not in answers.makes]


# --------------------------------------------------------------------------- #
# The profile
# --------------------------------------------------------------------------- #


def build(answers: Answers, *, name: str | None = None) -> SearchProfile:
    """The profile ``answers`` ask for, turned on. Its name and description are
    in the chosen language, and stay as they are when the language is changed."""
    uses = [_BY_KEY[key] for key in answers.uses]
    filters: dict[str, Any] = {**_ALWAYS, **{m.limit.key: m.value for m in minimums(answers)}}
    filters["price_max"] = answers.budget
    filters["price_min"] = answers.price_min
    if answers.max_age_days is not None:
        filters["max_listing_age_hours"] = answers.max_age_days * 24
    if not answers.any_drive:
        filters["storage_type_required"] = "SSD"
    if "mac" in answers.uses:
        filters["required_os"] = ["macOS"]
    else:
        filters["excluded_makes"] = excluded_makes(answers) or None
    # The distance counts only while a location is set, so it needs no question.
    points = {need: _STEP_WEIGHT[answers.step(need)] for need, _label in NEEDS} | {"distance": 1.0}
    liked: dict[str, Any] = {}
    for part, chosen, must in (
        ("size", answers.sizes, answers.size_must), ("make", answers.makes, answers.make_must),
    ):
        if chosen and must:
            filters[f"{part}s"] = list(chosen)
        elif chosen:
            liked[f"preferred_{part}s"] = list(chosen)
            points[part] = 1.0
    total = sum(points.values())
    title = " + ".join(_(use.name) for use in uses)
    if answers.budget is not None:
        title = _("{name} (up to {budget} BAM)", name=title, budget=f"{answers.budget:g}")
    return SearchProfile.model_validate({
        "name": name or title,
        "description": _("For: {uses}.", uses=", ".join(_(use.label) for use in uses)),
        "active": True,
        "mode": "cheapest_acceptable" if answers.cheapest else "best_value",
        "filters": {key: value for key, value in filters.items() if value is not None},
        "weights": {need: round(100 * p / total, 2) for need, p in points.items()},
        "answers": replace(answers, profile="").query(),
        **liked,
    })


def differences(before: Answers, after: Answers) -> list[str]:
    """What ``after`` asks that ``before`` did not, in a few words each."""
    out: list[str] = []
    if after.budget != before.budget and after.budget is not None:
        out.append(_("Up to {budget} BAM", budget=f"{after.budget:g}"))
    for old, new in zip(minimums(before), minimums(after)):
        if old.value != new.value:
            out.append(f"{_(new.limit.label)}: {new.text}")
    if (after.sizes, after.size_must) != (before.sizes, before.size_must):
        names = ", ".join(_(label) for key, label in SIZES if key in after.sizes)
        out.append(_("Only {names}", names=names) if after.size_must and names else names or _("Any size"))
    if (after.makes, after.make_must) != (before.makes, before.make_must):
        names = ", ".join(MAKES[make] for make in after.makes)
        out.append(_("Only {names}", names=names) if after.make_must and names else names or _("Any make"))
    if after.any_drive and not before.any_drive:
        out.append(_("Any drive, also a hard disk"))
    if before.price_min and not after.price_min:
        out.append(_("No lowest price"))
    if before.max_age_days and not after.max_age_days:
        out.append(_("Older ads too"))
    steps = {key: label for key, label, _weight in STEPS}
    out += [
        f"{_(label)}: {_(steps[after.step(need)]).lower()}" for need, label in NEEDS
        if after.step(need) != before.step(need)
    ]
    return out


# --------------------------------------------------------------------------- #
# From an ad
# --------------------------------------------------------------------------- #


def _above(key: str, score: float) -> list[float]:
    """Hardware minimums above ``score``: the next step, or else a tenth more."""
    steps = [least for least, _text in _LIMITS[key].choices if least > score * 1.1]
    return [least for least in (*steps[:1], math.ceil(score * 1.1)) if least <= 100]


def changes_like(
    answers: Answers, listing: Listing, cpu: float | None, gpu: float | None
) -> list[tuple[str, Answers]]:
    """"Like this one, but…": each way an ad could suit better, and the answers
    that ask for it. Where one kind comes twice, the first is the better one if
    it finds anything. ``cpu`` and ``gpu`` are the ad's scores."""
    out: list[tuple[str, Answers]] = []
    price = listing.price_bam
    if price is not None:
        lower = math.floor((price - 1) / 10) * 10
        if lower >= max(BUDGET_RANGE[0], answers.price_min or 0):
            out.append(("cheaper", replace(answers, budget=float(lower))))
    for kind, key, score in (("faster", "cpu_min_score", cpu), ("graphics", "gpu_min_score", gpu)):
        if score is not None and (kind == "faster" or answers.step("gpu_score") == LOT):
            out += [
                (kind, replace(answers, limits={**answers.limits, key: least})) for least in _above(key, score)
            ]
    size = size_class(listing.parsed_specs.screen_size_inches)
    if size in ("medium", "large"):
        smaller = _SIZE_KEYS[:_SIZE_KEYS.index(size)]
        out.append(("smaller", replace(answers, sizes=smaller, size_must=True)))
    step = answers.step("screen")
    if step != LOT:
        higher = NORMAL if step == LITTLE else LOT
        out.append(("screen", replace(answers, steps={**answers.steps, "screen": higher})))
    return out


def answers_like(
    listing: Listing, cpu: float | None, gpu: float | None, usual_price: float | None = None
) -> Answers | None:
    """Answers that ask for laptops at least about as good as an ad's, for no
    more than it asks or, if that is more, than such laptops usually cost;
    None without a price to go by. Prices are in BAM."""
    price, specs = listing.price_bam, listing.parsed_specs
    if price is None or price < BUDGET_RANGE[0]:
        return None
    price = max(price, usual_price or 0)
    limits: dict[str, float | None] = {}
    for key, have in (("ram_min_gb", specs.ram_gb), ("storage_min_gb", specs.storage_gb)):
        # Drives are sold as 480, 500 or 512 GB: one class.
        steps = [least for least, _text in _LIMITS[key].choices if have and have >= least * 0.9]
        limits[key] = steps[-1] if steps else None
    for key, score in (("cpu_min_score", cpu), ("gpu_min_score", gpu)):
        limits[key] = math.floor(score * 0.9) or None if score else None
    size = size_class(specs.screen_size_inches)
    return Answers(
        uses=("mac",) if make_of(listing.title) == "apple" else ("any",),
        budget=float(min(math.ceil(price / 10) * 10, BUDGET_RANGE[1])),
        limits=limits,
        any_drive=specs.storage_type != "SSD",
        sizes=(size,) if size else (),
    )
