"""How a laptop's memory and power limits move its CPU and graphics scores.

One benchmark figure per chip hides two things its name does not tell:

* **Memory channels.** Built-in graphics use the laptop's memory. With one
  stick instead of two they are far slower: the same i5-1235U gained 48 to 63%
  from a second one (nerdzap.com, December 2026). A chip Intel calls "Iris Xe"
  or "Arc" keeps that name only with two channels, so its figure is for two;
  other chips' figures mix both kinds.
* **Power limits.** The same chip gets 15 W in a thin laptop and 28 W or more
  in a thicker one: three of them did 30 to 41% less multi-core work at 15 W
  (Tom's Hardware, 2024). A graphics card matters less: an RTX 4060 at 140 W
  was about 10% faster than at 105 W (Laptopmedia).

Where the ad, the maker's specs or another ad for the same code tells, the
score moves (:func:`graphics_factor`). Where nothing does, it stays, and
:func:`likely_factors` gives how far off it may be, from which the score's
range comes. Pure functions, no I/O.
"""

from __future__ import annotations

import re

from src.models.domain import ParsedSpecs

__all__ = [
    "TWO_CHANNELS", "card_watts", "graphics_factor", "likely_factors", "memory_channels", "settled_memory",
    "unknown_build",
]

#: Built-in graphics against their figure, with one and with two channels.
_ONE_CHANNEL, TWO_CHANNELS = 0.75, 1.10
#: The same where the figure is for two channels already.
_ONE_CHANNEL_NAMED = 0.66
_NAMED_FOR_TWO_RE = re.compile(r"\b(?:iris xe|arc)\b", re.I)
#: A CPU against its figure, at the lowest and the highest usual power limit.
_CPU_POWER = (0.85, 1.10)
#: Built-in graphics likewise, their memory known.
_GRAPHICS_POWER = (0.95, 1.05)
#: A graphics card likewise.
_CARD_POWER = (0.88, 1.07)
#: Usual power of a laptop graphics card by its class (RTX 40*60*), in watts, and
#: how its speed follows it: from 105 to 140 W, a third more, 10% faster.
_CARD_WATTS = {"50": 80, "60": 115, "70": 125, "80": 140, "90": 150}
_CARD_EXPONENT = 0.33

#: Chips that come with one kind of memory only, which their figure is for:
#: Apple's, Snapdragon X, Core Ultra 2xxV (on the chip), Ryzen AI Max, and those
#: with a single channel: Ryzen 7020 and its renamed 10 to 40, Intel N.
_SETTLED_RE = re.compile(
    r"^(?:apple |qualcomm |intel core ultra \d 2\d\dv|amd ryzen ai max|amd ryzen \d (?:7[2-5]20\w*|[1-4]0)$"
    r"|amd athlon (?:gold |silver )?(?:7[12]20\w*|[1-4]0)$"
    r"|intel (?:core (?:i3-|3 ))?n\d{2,3}$|intel (?:celeron|pentium) n\d{4}$)",
    re.I,
)

_GB = r"(?:4|8|12|16|24|32|48|64)\s?gb"
_STICKS_RE = re.compile(rf"\b([1248])\s?[x×*]\s?({_GB})\b(?!\s*(?:ssd|nvme|gddr|vram))", re.I)
_MODULES_RE = re.compile(r"\bkonfiguracija memorije\W{0,3}([1248]) modul", re.I)
_DUAL_RE = re.compile(
    r"\b(?:dual[\s-]?channel|dvokanaln\w+|2 kanala|dva kanala)\b(?!\s*(?:capable|support|podr|konfig|wi-?fi))", re.I
)
_CAPABLE_RE = re.compile(r"(?:podr[zž]\w*|podr[sš]k\w*|support\w*|mogu[cć]nost)[^.|\n]{0,20}$", re.I)
#: "16GB (free slot)", "16GB DDR5 5600+ 1 free slot", "2 (jedan slobodan)".
_FREE_SLOT_RE = re.compile(
    rf"\b{_GB}[^|\n]{{0,36}}?\W(?:1\s?|jedan )?(?:slot\s)?(?:free|slobodan|prazan)\s?(?:ram |so-?dimm )?slot"
    rf"|\b{_GB}\s?\(1\s?slot free\)|memorijski slotovi\W{{0,3}}2 \(jedan slobodan\)",
    re.I,
)
_CARD_WATTS_RE = re.compile(
    r"\b(?:rtx|gtx)\W{0,3}(?:rtx\W)?\d{4}(?:(?!\bryzen|\bintel|\bcpu|\bpunja|\badapter)[^|\n]){0,45}?\b(\d{2,3})\s?w\b", re.I
)


def settled_memory(cpu: str | None) -> bool:
    """Whether every laptop with ``cpu`` has its memory fitted alike."""
    return bool(cpu and _SETTLED_RE.match(cpu))


def memory_channels(text: str, ram_type: str | None) -> int | None:
    """1 or 2 memory channels in use, as far as an ad tells; None if it does not.

    Soldered LPDDR memory fills both; the chips it does not are in
    :func:`settled_memory`.
    """
    sticks = _STICKS_RE.search(text) or _MODULES_RE.search(text)
    if sticks:
        return 1 if sticks.group(1) == "1" else 2
    if ram_type and ram_type.startswith("LP"):
        return 2
    dual = _DUAL_RE.search(text)
    if dual and not _CAPABLE_RE.search(text[:dual.start()]):
        return 2
    return 1 if _FREE_SLOT_RE.search(text) else None


def card_watts(text: str) -> int | None:
    """The graphics card's power limit an ad gives ("RTX 3050 4GB (95W)")."""
    m = _CARD_WATTS_RE.search(text)
    watts = int(m.group(1)) if m else 0
    return watts if 35 <= watts <= 200 else None


def _channels(specs: ParsedSpecs) -> int | None:
    """The channels in use; LPDDR memory the maker's specs name fills both too."""
    return specs.ram_channels or (2 if (specs.ram_type or "").startswith("LP") else None)


def _one_channel(specs: ParsedSpecs) -> float:
    named = _NAMED_FOR_TWO_RE.search(specs.gpu.normalized_name or "")
    return _ONE_CHANNEL_NAMED if named else _ONE_CHANNEL


def _two_channels(specs: ParsedSpecs) -> float:
    return 1.0 if _NAMED_FOR_TWO_RE.search(specs.gpu.normalized_name or "") else TWO_CHANNELS


def _built_in(specs: ParsedSpecs) -> bool:
    return specs.gpu.is_dedicated is not True


def unknown_build(specs: ParsedSpecs) -> bool:
    """Whether something that moves the graphics' speed is left unsaid."""
    if not _built_in(specs):
        return specs.card_watts is None
    return _channels(specs) is None and not settled_memory(specs.cpu.normalized_name)


def graphics_factor(specs: ParsedSpecs) -> float:
    """What the graphics' benchmark figure is multiplied by: 1 when nothing is known."""
    if _built_in(specs):
        if _channels(specs) is None or settled_memory(specs.cpu.normalized_name):
            return 1.0
        return _one_channel(specs) if _channels(specs) == 1 else _two_channels(specs)
    usual = _CARD_WATTS.get(next(iter(re.findall(r"[RG]TX \d{2}(\d0)\b", specs.gpu.normalized_name or "")), ""))
    if usual is None or specs.card_watts is None:
        return 1.0
    return min(max((specs.card_watts / usual) ** _CARD_EXPONENT, 0.85), 1.10)


def likely_factors(specs: ParsedSpecs) -> dict[str, tuple[float, float]]:
    """"cpu" and "gpu" -> how far below and above its score each may be, for
    what the ad leaves unsaid."""
    cpu_name = specs.cpu.normalized_name or ""
    cpu = (1.0, 1.0) if cpu_name.startswith("Apple") else _CPU_POWER
    if not _built_in(specs):
        return {"cpu": cpu, "gpu": (1.0, 1.0) if specs.card_watts else _CARD_POWER}
    if cpu_name.startswith("Apple"):
        return {"cpu": cpu, "gpu": (1.0, 1.0)}
    if unknown_build(specs):
        return {"cpu": cpu, "gpu": (_one_channel(specs), max(_two_channels(specs), _GRAPHICS_POWER[1]))}
    return {"cpu": cpu, "gpu": _GRAPHICS_POWER}
