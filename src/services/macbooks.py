"""The specs of every Apple-silicon MacBook, kept here: the makers' catalogs
(:mod:`src.sources.spec_catalog`) cover only HP, Lenovo, ASUS and Acer, and
Apple has made few models.

A MacBook ad seldom names an exact configuration, so the model is told from
what the ad says: Air, Pro or Neo, the chip, the screen size and the year.
The kind and the chip must match; the size and the year narrow the models
down when they can (ads often give the year it was bought). What all the
models left share is the answer: the chip when they have one, the memory
type, the screen, the battery... Memory and storage sizes vary by
configuration and are not given (the Neo comes with 8 GB only).

Intel MacBooks (2020 and before) are not here: one model came with several
CPUs, so their specs would add little. An ad without a chip is matched only
from 2021 on, as an early-2020 MacBook may be an Intel one.

Figures from Apple's tech specs and Wikipedia's model tables (December 2026);
a figure they leave unclear is left out. Pure functions, no I/O.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from src.models.domain import CpuSpecs
from src.sources.spec_catalog import CatalogAnswer

__all__ = ["MACBOOKS", "MacBook", "macbook_specs"]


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

_KIND_RE = re.compile(r"\bmacbook\s*(air|pro|neo)\b", re.I)
_SIZE_RE = re.compile(r"\bmacbook\s*(?:air|pro|neo)?\s*(1[3-6])(?:[.,]\d)?(?!\d)", re.I)
_YEAR_RE = re.compile(r"\b(20[12]\d)\b")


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
