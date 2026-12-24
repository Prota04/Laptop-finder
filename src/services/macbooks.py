"""The specs of every Apple-silicon MacBook, and the CPUs of the Intel ones
since 2011, kept here: the makers' catalogs
(:mod:`src.sources.spec_catalog`) cover only HP, Lenovo, ASUS and Acer, and
Apple has made few models.

A MacBook ad seldom names an exact configuration, so the model is told from
what the ad says: Air, Pro or Neo, the chip, the screen size and the year.
The kind and the chip must match; the size and the year narrow the models
down when they can (ads often give the year it was bought). What all the
models left share is the answer: the chip when they have one, the memory
type, the screen, the battery... Memory and storage sizes vary by
configuration and are not given (the Neo comes with 8 GB only).

An Intel MacBook (2020 and before) came with a few CPUs a year, close to each
other. Its ads say "i7" and the year, so :func:`intel_macbook` gives the one
of that size and year: at the clock speed the ad gives ("2,6 GHz"), else the
standard one. An ad without a chip is matched to Apple silicon only from 2021
on, and to an Intel one up to 2019, as a 2020 MacBook may be either.

Figures from Apple's tech specs and Wikipedia's model tables (December 2026);
a figure they leave unclear is left out. Pure functions, no I/O.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from src.models.domain import CpuSpecs
from src.sources.spec_catalog import CatalogAnswer

__all__ = ["INTEL_CPUS", "MACBOOKS", "MacBook", "intel_macbook", "macbook_specs"]


@dataclass(frozen=True)
class MacBook:
    name: str
    kind: str  # "air" | "pro" | "neo"
    year: int
    chips: tuple[str, ...]
    screen_inches: float
    display: str
    ram_type: str
    ram_speed_mts: int | None
    battery_wh: float | None
    weight: str | None
    #: The memory size, when the model came with one size only.
    ram_gb: int | None = None


_LR = "Liquid Retina"
_XDR = "Liquid Retina XDR"
_AIR13 = f"{_LR}, 2560 × 1664, 500 nits, 60 Hz"
_AIR15 = f"{_LR}, 2880 × 1864, 500 nits, 60 Hz"
_PRO13 = "Retina, 2560 × 1600, 500 nits, 60 Hz"


def _pro14(nits: int) -> str:
    return f"{_XDR}, 3024 × 1964, {nits} nits, 120 Hz ProMotion"


def _pro16(nits: int) -> str:
    return f"{_XDR}, 3456 × 2234, {nits} nits, 120 Hz ProMotion"


MACBOOKS: tuple[MacBook, ...] = (
    MacBook("MacBook Air (13-inch, M1, 2020)", "air", 2020, ("M1",), 13.3,
            "Retina, 2560 × 1600, 400 nits, 60 Hz", "LPDDR4X", 4266, 49.9, "1.29 kg"),
    MacBook("MacBook Air (13-inch, M2, 2022)", "air", 2022, ("M2",), 13.6, _AIR13, "LPDDR5", 6400, 52.6, "1.24 kg"),
    MacBook("MacBook Air (15-inch, M2, 2023)", "air", 2023, ("M2",), 15.3, _AIR15, "LPDDR5", 6400, 66.5, "1.51 kg"),
    MacBook("MacBook Air (13-inch, M3, 2024)", "air", 2024, ("M3",), 13.6, _AIR13, "LPDDR5", 6400, 52.6, "1.24 kg"),
    MacBook("MacBook Air (15-inch, M3, 2024)", "air", 2024, ("M3",), 15.3, _AIR15, "LPDDR5", 6400, 66.5, "1.51 kg"),
    MacBook("MacBook Air (13-inch, M4, 2025)", "air", 2025, ("M4",), 13.6, _AIR13, "LPDDR5X", 7500, 53.8, "1.24 kg"),
    MacBook("MacBook Air (15-inch, M4, 2025)", "air", 2025, ("M4",), 15.3, _AIR15, "LPDDR5X", 7500, 66.5, "1.51 kg"),
    MacBook("MacBook Air (13-inch, M5, 2026)", "air", 2026, ("M5",), 13.6, _AIR13, "LPDDR5X", 9600, 53.8, "1.23 kg"),
    MacBook("MacBook Air (15-inch, M5, 2026)", "air", 2026, ("M5",), 15.3, _AIR15, "LPDDR5X", 9600, 66.5, "1.51 kg"),
    MacBook("MacBook Pro (13-inch, M1, 2020)", "pro", 2020, ("M1",), 13.3, _PRO13, "LPDDR4X", 4266, 58.2, "1.4 kg"),
    MacBook("MacBook Pro (13-inch, M2, 2022)", "pro", 2022, ("M2",), 13.3, _PRO13, "LPDDR5", 6400, 58.2, "1.4 kg"),
    MacBook("MacBook Pro (14-inch, 2021)", "pro", 2021, ("M1 Pro", "M1 Max"), 14.2, _pro14(500),
            "LPDDR5", 6400, 70, "1.6 kg"),
    MacBook("MacBook Pro (16-inch, 2021)", "pro", 2021, ("M1 Pro", "M1 Max"), 16.2, _pro16(500),
            "LPDDR5", 6400, 100, "2.1–2.2 kg"),
    MacBook("MacBook Pro (14-inch, 2023)", "pro", 2023, ("M2 Pro", "M2 Max"), 14.2, _pro14(500),
            "LPDDR5", 6400, 70, "1.6 kg"),
    MacBook("MacBook Pro (16-inch, 2023)", "pro", 2023, ("M2 Pro", "M2 Max"), 16.2, _pro16(500),
            "LPDDR5", 6400, 100, "2.15–2.16 kg"),
    MacBook("MacBook Pro (14-inch, M3, Nov 2023)", "pro", 2023, ("M3",), 14.2, _pro14(600),
            "LPDDR5", 6400, 70, "1.55 kg"),
    MacBook("MacBook Pro (14-inch, M3 Pro or M3 Max, Nov 2023)", "pro", 2023, ("M3 Pro", "M3 Max"), 14.2,
            _pro14(600), "LPDDR5", 6400, 72.4, "1.61–1.62 kg"),
    MacBook("MacBook Pro (16-inch, Nov 2023)", "pro", 2023, ("M3 Pro", "M3 Max"), 16.2, _pro16(600),
            "LPDDR5", 6400, 100, "2.14–2.16 kg"),
    MacBook("MacBook Pro (14-inch, M4, 2024)", "pro", 2024, ("M4",), 14.2, _pro14(1000),
            "LPDDR5X", 7500, 72.4, "1.55 kg"),
    MacBook("MacBook Pro (14-inch, M4 Pro or M4 Max, 2024)", "pro", 2024, ("M4 Pro", "M4 Max"), 14.2,
            _pro14(1000), "LPDDR5X", 8533, 72.4, "1.6–1.62 kg"),
    MacBook("MacBook Pro (16-inch, 2024)", "pro", 2024, ("M4 Pro", "M4 Max"), 16.2, _pro16(1000),
            "LPDDR5X", 8533, 100, "2.14–2.15 kg"),
    MacBook("MacBook Pro (14-inch, M5)", "pro", 2025, ("M5",), 14.2, _pro14(1000), "LPDDR5X", 9600, 72.4, "1.55 kg"),
    MacBook("MacBook Pro (14-inch, M5 Pro or M5 Max)", "pro", 2026, ("M5 Pro", "M5 Max"), 14.2, _pro14(1000),
            "LPDDR5X", 9600, 72.4, None),
    MacBook("MacBook Pro (16-inch, M5 Pro or M5 Max)", "pro", 2026, ("M5 Pro", "M5 Max"), 16.2, _pro16(1000),
            "LPDDR5X", 9600, 100, None),
    MacBook("MacBook Pro (14-inch PROLED XDR, M5 Pro or M5 Max)", "pro", 2026, ("M5 Pro", "M5 Max"), 14.2,
            "PROLED XDR", "LPDDR5X", 9600, 72.6, None),
    MacBook("MacBook Pro (16-inch PROLED XDR, M5 Pro or M5 Max)", "pro", 2026, ("M5 Pro", "M5 Max"), 16.3,
            "PROLED XDR", "LPDDR5X", 9600, None, None),
    MacBook("MacBook Pro (14-inch, M6)", "pro", 2026, ("M6",), 14.2, _pro14(1000), "LPDDR5X", None, None, "1.55 kg"),
    MacBook("MacBook Neo (13-inch, A18 Pro)", "neo", 2026, ("A18 Pro",), 13.0,
            f"{_LR}, 2408 × 1506, 500 nits, 60 Hz", "LPDDR5X", 7500, 36.5, "1.23 kg", ram_gb=8),
)

#: Intel MacBooks: (kind, whole inches, year, tier) -> the CPUs it came with
#: and their base clocks (GHz), the standard one first. A year without a new
#: model is not listed.
INTEL_CPUS: dict[tuple[str, int, int, str], tuple[tuple[float, str], ...]] = {
    ("air", 13, 2011, "i5"): ((1.7, "i5-2557M"),),
    ("air", 13, 2011, "i7"): ((1.8, "i7-2677M"),),
    ("air", 13, 2012, "i5"): ((1.8, "i5-3427U"),),
    ("air", 13, 2012, "i7"): ((2.0, "i7-3667U"),),
    ("air", 13, 2013, "i5"): ((1.3, "i5-4250U"),),
    ("air", 13, 2013, "i7"): ((1.7, "i7-4650U"),),
    ("air", 13, 2014, "i5"): ((1.4, "i5-4260U"),),
    ("air", 13, 2014, "i7"): ((1.7, "i7-4650U"),),
    ("air", 13, 2015, "i5"): ((1.6, "i5-5250U"),),
    ("air", 13, 2015, "i7"): ((2.2, "i7-5650U"),),
    ("air", 13, 2017, "i5"): ((1.8, "i5-5350U"),),
    ("air", 13, 2017, "i7"): ((2.2, "i7-5650U"),),
    ("air", 13, 2018, "i5"): ((1.6, "i5-8210Y"),),
    ("air", 13, 2019, "i5"): ((1.6, "i5-8210Y"),),
    ("air", 13, 2020, "i3"): ((1.1, "i3-1000NG4"),),
    ("air", 13, 2020, "i5"): ((1.1, "i5-1030NG7"),),
    ("air", 13, 2020, "i7"): ((1.2, "i7-1060NG7"),),
    ("pro", 13, 2011, "i5"): ((2.4, "i5-2435M"), (2.3, "i5-2415M")),
    ("pro", 13, 2011, "i7"): ((2.8, "i7-2640M"), (2.7, "i7-2620M")),
    ("pro", 13, 2012, "i5"): ((2.5, "i5-3210M"),),
    ("pro", 13, 2012, "i7"): ((2.9, "i7-3520M"),),
    ("pro", 13, 2013, "i5"): ((2.4, "i5-4258U"), (2.6, "i5-4288U")),
    ("pro", 13, 2013, "i7"): ((2.8, "i7-4558U"),),
    ("pro", 13, 2014, "i5"): ((2.6, "i5-4278U"), (2.8, "i5-4308U")),
    ("pro", 13, 2014, "i7"): ((3.0, "i7-4578U"),),
    ("pro", 13, 2015, "i5"): ((2.7, "i5-5257U"), (2.9, "i5-5287U")),
    ("pro", 13, 2015, "i7"): ((3.1, "i7-5557U"),),
    ("pro", 13, 2016, "i5"): ((2.0, "i5-6360U"), (2.9, "i5-6267U"), (3.1, "i5-6287U")),
    ("pro", 13, 2016, "i7"): ((3.3, "i7-6567U"), (2.4, "i7-6660U")),
    ("pro", 13, 2017, "i5"): ((2.3, "i5-7360U"), (3.1, "i5-7267U"), (3.3, "i5-7287U")),
    ("pro", 13, 2017, "i7"): ((3.5, "i7-7567U"), (2.5, "i7-7660U")),
    ("pro", 13, 2018, "i5"): ((2.3, "i5-8259U"),),
    ("pro", 13, 2018, "i7"): ((2.7, "i7-8559U"),),
    ("pro", 13, 2019, "i5"): ((1.4, "i5-8257U"), (2.4, "i5-8279U")),
    ("pro", 13, 2019, "i7"): ((2.8, "i7-8569U"), (1.7, "i7-8557U")),
    ("pro", 13, 2020, "i5"): ((1.4, "i5-8257U"), (2.0, "i5-1038NG7")),
    ("pro", 13, 2020, "i7"): ((2.3, "i7-1068NG7"), (1.7, "i7-8557U")),
    ("pro", 15, 2011, "i7"): ((2.2, "i7-2675QM"), (2.0, "i7-2635QM"), (2.4, "i7-2760QM")),
    ("pro", 15, 2012, "i7"): ((2.3, "i7-3615QM"), (2.6, "i7-3720QM"), (2.7, "i7-3820QM")),
    ("pro", 15, 2013, "i7"): ((2.0, "i7-4750HQ"), (2.3, "i7-4850HQ"), (2.4, "i7-3635QM"), (2.7, "i7-3740QM")),
    ("pro", 15, 2014, "i7"): ((2.2, "i7-4770HQ"), (2.5, "i7-4870HQ"), (2.8, "i7-4980HQ")),
    ("pro", 15, 2015, "i7"): ((2.2, "i7-4770HQ"), (2.5, "i7-4870HQ"), (2.8, "i7-4980HQ")),
    ("pro", 15, 2016, "i7"): ((2.6, "i7-6700HQ"), (2.7, "i7-6820HQ"), (2.9, "i7-6920HQ")),
    ("pro", 15, 2017, "i7"): ((2.8, "i7-7700HQ"), (2.9, "i7-7820HQ"), (3.1, "i7-7920HQ")),
    ("pro", 15, 2018, "i7"): ((2.2, "i7-8750H"), (2.6, "i7-8850H")),
    ("pro", 15, 2018, "i9"): ((2.9, "i9-8950HK"),),
    ("pro", 15, 2019, "i7"): ((2.6, "i7-9750H"),),
    ("pro", 15, 2019, "i9"): ((2.3, "i9-9880H"), (2.4, "i9-9980HK")),
    ("pro", 16, 2019, "i7"): ((2.6, "i7-9750H"),),
    ("pro", 16, 2019, "i9"): ((2.3, "i9-9880H"), (2.4, "i9-9980HK")),
}
#: The Intel MacBooks every one of which has a graphics card, and the weakest it
#: came with: (whole inches, year) -> card. Sellers tick "integrated" for them.
INTEL_CARDS: dict[tuple[int, int], str] = {
    (15, 2012): "NVIDIA GeForce GT 650M",
    (15, 2016): "AMD Radeon Pro 450",
    (15, 2017): "AMD Radeon Pro 555",
    (15, 2018): "AMD Radeon Pro 555X",
    (15, 2019): "AMD Radeon Pro 555X",
    (16, 2019): "AMD Radeon Pro 5300M",
}
#: The tier most MacBooks of a size have, for an ad that names none.
_USUAL_TIER = {("air", 13): "i5", ("pro", 13): "i5", ("pro", 15): "i7", ("pro", 16): "i7"}
#: "13", "15", "16" beside "MacBook Pro" or an inch mark, as sizes are written in titles.
_INCHES_RE = re.compile(r"\b(1[356])(?:[.,]\d)?\s*(?:\"|''|”|″|-?\s?in(?:ch|[cč])?\w*\b)", re.I)
_CLOCK_RE = re.compile(r"(?<![\d.,])(\d)[.,](\d)\d?\s?ghz", re.I)
_LATE_RE = re.compile(r"\b(?:early|mid|late)\s+(20[12]\d)\b", re.I)

_KIND_RE = re.compile(r"\bmacbook\s*(air|pro|neo)\b", re.I)
_SIZE_RE = re.compile(r"\bmacbook\s*(?:air|pro|neo)?\s*(1[3-6])(?:[.,]\d)?(?!\d)", re.I)
_YEAR_RE = re.compile(r"\b(20[12]\d)(?=\b|\s?god)")


def intel_macbook(
    title: str, cpu: CpuSpecs, screen_inches: float | None, text: str = "", year: int | None = None
) -> tuple[CatalogAnswer, str] | None:
    """The CPU of the Intel MacBook an ad is for, by its size, year and tier
    ("i7"), and that MacBook's name; None when these do not tell. ``text`` is
    the rest of the ad, ``year`` the one its characteristics give."""
    kind = _KIND_RE.search(re.sub(r"\bmac\s+book\b", "macbook", title or "", flags=re.I))
    name = cpu.normalized_name or ""
    if kind is None or kind.group(1).lower() == "neo" or cpu.model or (name and not name.startswith("Intel Core i")):
        return None
    line = kind.group(1).lower()
    stated = _YEAR_RE.search(title)
    if stated or (stated := _LATE_RE.search(text)):
        year = int(stated.group(1))
    if year is None or year > (2020 if name else 2019):
        return None
    tier = name.removeprefix("Intel Core ")[:2] or None
    size = _SIZE_RE.search(title) or _INCHES_RE.search(title)
    inches = math.floor(float(size.group(1)) if size else screen_inches) if size or screen_inches else None
    if line == "air" or (inches is None and tier == "i5"):  # an 11-inch Air is nearly the 13-inch one
        inches = 13
    elif inches is None and tier == "i9":
        inches = 15
    if inches is None:
        return None
    tier = tier or _USUAL_TIER.get((line, inches))
    # An ad often gives the year it was bought: the last model made by then.
    made = max((y for k, i, y, t in INTEL_CPUS if (k, i, t) == (line, inches, tier) and year - 2 <= y <= year), default=None)
    if made is None:
        return None
    cpus = INTEL_CPUS[line, inches, made, tier]
    clocks = {float(f"{a}.{b}") for a, b in _CLOCK_RE.findall(f"{title} {text}")}
    chip = next((c for clock, c in cpus if clock in clocks), cpus[0][1])
    card = INTEL_CARDS.get((inches, made)) if line == "pro" else None
    return CatalogAnswer("apple", found=True, cpu=f"Intel Core {chip}", gpu=card), f"MacBook {line.title()} ({inches}-inch, {made})"


def macbook_specs(title: str, cpu: CpuSpecs, screen_inches: float | None) -> tuple[CatalogAnswer, str] | None:
    """What every MacBook the ad may be for has in common, and which models
    those are ("MacBook Air (13-inch, M2, 2022)"); None for an ad that names
    no MacBook, or one that may be an Intel one."""
    if not re.search(r"\bmacbook\b", title or "", re.I):
        return None
    name = cpu.normalized_name or ""
    if name and not name.startswith("Apple "):
        return None  # an Intel MacBook
    chip = name.removeprefix("Apple ") or None
    kind = _KIND_RE.search(title)
    year = _YEAR_RE.search(title)
    if chip is None and (kind is None or kind.group(1).lower() != "neo") and (year is None or int(year.group(1)) < 2021):
        return None
    models = [m for m in MACBOOKS if (kind is None or m.kind == kind.group(1).lower())
              and (chip is None or chip in m.chips)]
    size = _SIZE_RE.search(title)
    inches = float(size.group(1)) if size else screen_inches
    for keep in (
        (lambda m: math.floor(m.screen_inches) == math.floor(inches)) if inches else None,
        (lambda m: m.year == int(year.group(1))) if year else None,
    ):
        narrowed = [m for m in models if keep is not None and keep(m)]
        models = narrowed or models
    if not models:
        return None

    def shared(values: list) -> object:
        return values[0] if len(set(values)) == 1 else None

    chips = shared([m.chips for m in models])
    battery = shared([m.battery_wh for m in models])
    facts = {
        "battery": f"{battery:g} Wh" if battery else None,
        "screen": shared([f"{m.screen_inches:g}-inch {m.display}" for m in models]),
        "build": "aluminium",
        "weight": shared([m.weight for m in models]),
    }
    answer = CatalogAnswer(
        "apple",
        found=True,
        cpu=f"Apple {chip or chips[0]}" if chip or (chips and len(chips) == 1) else None,
        dedicated=False,
        ram_gb=shared([m.ram_gb for m in models]),
        ram_type=shared([m.ram_type for m in models]),
        ram_speed_mts=shared([m.ram_speed_mts for m in models]),
        screen_inches=shared([m.screen_inches for m in models]),
        facts={k: v for k, v in facts.items() if v},
    )
    names = [m.name for m in models]
    return answer, " or ".join(names) if len(names) <= 3 else f"one of {len(names)} MacBook models"
