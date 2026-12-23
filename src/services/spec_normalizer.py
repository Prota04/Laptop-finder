"""Spec Normalizer (PRD §8.2, §8.3, §7) — Module 3 of the implementation order.

Pure function module: turns messy listing text into normalized values, which
the benchmark table then scores. No I/O, no database, no network.

* CPU names   → canonical vendor-prefixed form ("i5 1240p" → "Intel Core i5-1240P",
                "r5 5500u" → "AMD Ryzen 5 5500U"). A CPU without a model number
                keeps its stated generation ("i5 11. gen" → "Intel Core i5 11th Gen").
* GPU names   → "rtx3050" → "NVIDIA GeForce RTX 3050 Laptop"; integrated graphics
                are flagged explicitly (PRD §9.1).
* RAM/storage → "16GB DDR4" → 16; "16/512" → 16 + 512; "1TB NVMe" → (1024, "SSD").
* Prices      → "1.200 KM" → 1200; "Po dogovoru" → None + negotiable.
* Condition   → Bosnian/English vocabulary; damage words win (PRD §6.2, §17.2).
* OS, screen, battery and posted-date strings ("Danas u 14:32", "Prije 2 sata").

Every normalizer returns ``None``/a neutral value instead of raising: malformed
listings must never crash the pipeline (PRD §18).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.models.domain import Condition, ScreenSpecs

# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CpuNorm:
    canonical: str | None          # normalized name, None if nothing found
    recognized: bool               # matched our known-pattern vocabulary
    family: str | None = None      # e.g. "Intel Core i5", "AMD Ryzen 7"
    generation: int | None = None  # Intel gen / Ryzen series number when derivable
    model: str | None = None       # e.g. "8250U"; None for a bare family mention


@dataclass(frozen=True)
class GpuNorm:
    canonical: str | None
    recognized: bool
    is_dedicated: bool | None      # None = unknown/not stated
    family: str | None = None      # "RTX 30", "GTX 16", "RX 6", "Iris Xe"
    vram_gb: int | None = None


@dataclass(frozen=True)
class RamTypeNorm:
    type: str | None               # "DDR4", "LPDDR5X", ... None if not stated
    speed_mts: int | None = None   # "DDR4-3200" / "3200 MHz" → 3200


@dataclass(frozen=True)
class StorageNorm:
    capacity_gb: int | None
    type: str | None               # "SSD" | "HDD" | "hybrid" | "eMMC" | None
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PriceNorm:
    amount_bam: float | None
    negotiable: bool = False       # "po dogovoru" style
    invalid_reason: str | None = None


# --------------------------------------------------------------------------- #
# Text hygiene helpers
# --------------------------------------------------------------------------- #

_WS_RE = re.compile(r"\s+")
_PAREN_RE = re.compile(r"\(([^()]*)\)")
#: Control characters picked up from HTML entities or mojibake (\t\n\r are left
#: for the whitespace collapse).
_CTRL_RE = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]")
_MOJIBAKE_RE = re.compile(r"[� ​‎‏﻿]")


_TRADEMARK_RE = re.compile("[\u00ae\u00a9\u2122\u2120]")  # ® © ™ ℠


def clean_text(text: str | None) -> str:
    """Normalize *text* for safe regex matching (PRD §9, §17).

    Trademark signs removed (before NFKC, which would turn "Core™" into
    "CoreTM"), NFKC normalization, control characters and zero-width glyphs
    removed, typographic dashes/quotes mapped to ASCII, brackets dropped (their
    content is kept), whitespace collapsed.
    """
    if text is None:
        return ""
    if isinstance(text, bytes):  # tolerate raw bytes from an adapter layer
        text = text.decode("utf-8", errors="replace")
    t = unicodedata.normalize("NFKC", _TRADEMARK_RE.sub(" ", str(text)))
    t = _MOJIBAKE_RE.sub(" ", t)
    t = _CTRL_RE.sub("", t)
    t = t.replace("–", "-").replace("—", "-").replace("’", "'")
    t = t.replace("“", '"').replace("”", '"')
    t = t.replace("′′", '"').replace("″", '"')
    t = _PAREN_RE.sub(r" \1 ", t)
    t = _WS_RE.sub(" ", t)
    return t.strip(" ,;|/-\t")


# --------------------------------------------------------------------------- #
# CPU normalization (PRD §8.2, §9.1: "i7" is NOT automatically better)
# --------------------------------------------------------------------------- #

#: A number followed by one of these is a capacity, resolution or speed.
_NOT_A_MODEL = r"(?!\s*(?:gb|tb|gib|mb|g\b|ghz|mhz|hz|km|eur))"
#: Four digits that read as a calendar year rather than a CPU model.
_YEAR = r"(?!(?:19[89]|20[012])\d(?![a-z0-9]))"

_CORE_I_RE = re.compile(
    r"(?<![a-z0-9])(?:core[\s\-]*)?i\s?-?([3579])[\s\-]*(?:procesor[\s\-]*)?" + _YEAR +
    r"(?:(\d{4,5})(?:\s?(g[1-7])(?![a-z0-9])|\s?([a-z]{1,2}\d?)(?![a-z0-9]))?|(\d{3})\s?(u?m|lm|qm|xm|e)(?![a-z]))"
    r"(?![a-z0-9])" + _NOT_A_MODEL,
)
#: "X1404VA-I512256": a shop's own code for an i5 with 12 GB and a 256 GB drive.
_CAPACITY_CODE = r"(?:4|8|12|16|24|32)(?:128|256|512)"
_CAPACITY_CODE_RE = re.compile(_CAPACITY_CODE)
#: The same code behind an ASUS model number, whose first letter tells the
#: chip's generation.
_ASUS_CPU_CODE_RE = re.compile(
    r"(?<![a-z0-9])[a-z]{1,3}\d{3,4}([a-z])[a-z]{1,3}-i([3579])" + _CAPACITY_CODE + r"(?![a-z0-9])"
)
_ASUS_INTEL_GEN = {"z": 12, "v": 13}
#: "Processor" between the family and the number, as spec sheets write it.
_PROCESSOR_WORD = r"(?:process?or[\s\-]*)?"
_ULTRA_RE = re.compile(
    r"(?<![a-z0-9])(?:core[\s\-]*)?(?:ultra[\s\-]*|u)([579])[\s\-]*(?:pro[\s\-]*)?" + _PROCESSOR_WORD +
    r"(\d{3})\s?(hx|[uhv])(?![a-z0-9])"
)
#: Core Ultra series 3 (2026), named with no suffix or an X: "Core Ultra 5 325",
#: "Core Ultra X7 358H".
_ULTRA3_RE = re.compile(
    r"(?<![a-z0-9])(?:core[\s\-]*)?ultra[\s\-]*(x)?([579])[\s\-]*(?:pro[\s\-]*)?" + _PROCESSOR_WORD +
    r"(3\d{2})(h)?(?![a-z0-9])(?![.,]\d)(?!\s*(?:hz|gb|tb|mb|mm|cm|nit|w\b|g\b))"
)
#: Shop shorthand for the same parts: "HP PB4G1iR 14 5-120U", "ProBook 7-150U".
_CORE_SHORT_RE = re.compile(r"(?<![a-z0-9.\-/])([357])-([12]\d{2})(hx|[uh])(?![a-z0-9])")
#: The same without the hyphen, "HP PB4G1iR 16 7 150U": only Intel's plain Core
#: numbers, in a text that names no Ryzen.
_CORE_SPACED_RE = re.compile(r"(?<=\s)([357])\s([12]\d0)(hx|[uh])(?![a-z0-9])")
#: "C5-320U", "C5 120U", "IC7 150U" (Intel Core 7), "IC5 320", "Intel 7 230H": a plain Core.
_CORE_C_SHORT_RE = re.compile(
    r"(?<![a-z0-9])(?:(?:i?c|intel[\s\-]+)([3579])[\s\-]?([123]\d{2})(hx|[uh])|ic([3579])[\s\-]?([123]\d{2}))(?![a-z0-9])"
)
#: "Core m5-6Y54", "m3-7Y30", "Core M-5Y71", or "Core m3" alone: Intel's chips
#: for thin tablets, not Apple's M5. "8-core M3" is Apple's.
_CORE_M_RE = re.compile(
    r"(?<![a-z0-9])(?:(?<!\d[\s\-])core[\s\-]*m([357])?(?:[\s\-]+(\dy\d{2}[ac]?|8100y))?"
    r"|m([357])[\s\-]+(\dy\d{2}|8100y))(?![a-z0-9])"
)
#: "i5 120U", "i7 240H", "i7-155H": a Core 5/7 or a Core Ultra, written like
#: the older Core i5.
_CORE_I_SERIES_RE = re.compile(
    r"(?<![a-z0-9])(?:core[\s\-]*)?i([3579])[\s\-]*([12]\d{2})(hx|[uhv])(?![a-z0-9])"
)
#: "Intel Ultra 225H": a Core Ultra without its tier, which its number tells.
_ULTRA_NO_TIER_RE = re.compile(
    r"(?<![a-z0-9])(?:core[\s\-]*)?ultra[\s\-]+([12][235678][1-9])(hx|[uhv])(?![a-z0-9])"
)
_ULTRA_TIER_BY_DIGIT = {"2": "5", "3": "5", "5": "7", "6": "7", "7": "9", "8": "9"}
#: Core 3/5/7 series 1 and later: "Core 5 120U", "Core 7-240H", "Core5 120" (no suffix given).
_CORE_SERIES_RE = re.compile(
    r"(?<![a-z0-9])core[\s\-]*([3579])[\s\-]*" + _PROCESSOR_WORD +
    r"(\d{3})(?:\s?(hx|[uh]))?(?![a-z0-9])(?![.,]\d)(?!\s*(?:hz|gb|tb|mb|mm|cm|w\b|g\b|nit))"
)
_RYZEN_AI_RE = re.compile(
    r"(?<![a-z0-9])ryzen[\s\-]*ai[\s\-]*(max\+?)?[\s\-]*([579])?[\s\-]*(?:pro[\s\-]*)?(hx)?[\s\-]*(\d{3})(?![a-z0-9])"
    + _NOT_A_MODEL
)
_RYZEN_RE = re.compile(
    r"(?<![a-z0-9])(?:ryzen|(?<!radeon )(?<!radeon-)ry?(?=[\s\-]?[3579][\s\-]))[\s\-]*([3579])?[\s\-]*(?:pro[\s\-]*)?" + _YEAR +
    r"(\d{4})(?:\s?(x3d|[a-z]{1,2})(?![a-z0-9]))?(?![a-z0-9])" + _NOT_A_MODEL
)
#: The 2025 naming scheme: "Ryzen 5 220", "Ryzen 7 250"; shops add a "U"
#: ("Ryzen 5 220U", "R7 250U"), which AMD's names don't have. Also the two
#: smallest, "Ryzen 3 30" and "Ryzen 5 40".
_RYZEN_3DIGIT_RE = re.compile(
    r"(?<![a-z0-9])(?:ryzen[\s\-]*([3579])[\s\-]+((?:1[0-7]|2[0-7])0|(?:(?<=3[\s\-])30|(?<=5[\s\-])40)(?!\s*(?:%|w\b|cm|mm))(?![.,]\d))(?:hs|hx|u|h)?"
    r"|(?<!radeon )(?<!radeon-)r([3579])[\s\-]+((?:1[0-7]|2[0-7])0)u)(?![a-z0-9])" + _NOT_A_MODEL +
    r"(?!\s*(?:ssd|hdd|nvme))"
)
_RYZEN_AI_NUMBER = r"((?:3[3-7]|4[3-7])[05])"
#: Ryzen AI with its words swapped or left out: "Ryzen 5 AI 340", "Ryzen 7 350",
#: "AI 7 350", "R5 AI 330".
_RYZEN_AI_SHORT_RE = re.compile(
    r"(?<![a-z0-9])(?:ryzen[\s\-]*([579])[\s\-]*(?:ai[\s\-]*)?|r([579])[\s\-]*ai[\s\-]*|ai[\s\-]*([579])[\s\-]+)"
    r"(?:pro[\s\-]*)?(?:hx?[\s\-]+)?" + _RYZEN_AI_NUMBER + r"(?![a-z0-9])" + _NOT_A_MODEL
)
#: "R5-220", "R9-365", "R5 330": also how a Radeon R5 graphics card is written,
#: so only an ad naming no other processor means a Ryzen.
_R_NUMBER_RE = re.compile(
    r"(?<![a-z0-9])(?<!radeon )(?<!radeon-)r([3579])[\s\-]+(?:((?:1[0-7]|2[0-7])0)|" + _RYZEN_AI_NUMBER + r")(?![a-z0-9])"
    + _NOT_A_MODEL
)
_INTEL_NAMED_RE = re.compile(r"(?<![a-z0-9])(?:intel|core|i[3579]|celeron|pentium|xeon)(?![a-z0-9])")
_APPLE_RE = re.compile(
    r"(?<![a-z0-9.])m([1-6])(?:[\s\-](pro|max|ultra))?(?![a-z0-9])(?!\s*(?:ssd|nvme|sata|pcie|disk))"
)
#: The iPhone chips in the MacBook Neo: "A18 Pro", "Apple A18".
_APPLE_A_RE = re.compile(r"(?<![a-z0-9.])(apple[\s\-]*)?a(1[89])(?:[\s\-]*(pro))?(?![a-z0-9])")
_LEGACY_INTEL_RE = re.compile(
    r"(?<![a-z0-9])(pentium|celeron|atom)(?:[\s\-]+(?:gold|silver|dual[\s\-]?core|quad[\s\-]?core|processor|procesor))*"
    r"(?:[\s\-]+([nbjgtx]?\d{3,4}[a-z]{0,2})(?![a-z0-9])" + _NOT_A_MODEL + r")?(?![a-z0-9])"
)
#: Intel's N-series chips by number: (name before the number, family).
_INTEL_N_NAMES: dict[str, tuple[str, str]] = {
    **{n: ("Intel N", "Intel N-series") for n in ("50", "95", "97", "100", "150", "200", "250")},
    **{n: ("Intel Core i3-N", "Intel Core i3") for n in ("300", "305")},
    **{n: ("Intel Core 3 N", "Intel Core 3") for n in ("350", "355")},
    **{n: ("Intel Celeron N", "Intel Celeron") for n in (
        "2840", "3060", "3350", "3450", "4000", "4020", "4100", "4120", "4500", "4505", "5100", "5105")},
    "4200": ("Intel Pentium N", "Intel Pentium"),
    **{n: ("Intel Pentium Silver N", "Intel Pentium Silver") for n in ("5000", "5030", "6000", "6005")},
}
#: "N100", "Intel N4500", "Celeron N4020", "Core 3 N355", "Core3 N355", "3N355",
#: "i3-N305", "Processor N100". Group 1: the CPU word right before it, if any.
_INTEL_N_RE = re.compile(
    r"(?<![a-z0-9])((?:intel|celeron|pentium(?:[\s\-]+silver)?|process?or|core[\s\-]*i?3|i3)[\s\-]*)?"
    r"3?n(\d{2,4})(?![a-z0-9])"
)
#: Makers whose older laptops are named like N-series chips: the Dell
#: Inspiron N4020 and N5030, the Samsung N150 netbook.
_N_NAMED_LAPTOPS_RE = re.compile(r"(?<![a-z0-9])(?:dell|inspiron|samsung)(?![a-z0-9])")
_XEON_RE = re.compile(
    r"(?<![a-z0-9])xeon(?:[\s\-]+((?:e[357]|w|d)[\s\-]?\d{3,5}[a-z]{0,2}(?:\s?v\d)?))?(?![a-z0-9])"
)
_ATHLON_RE = re.compile(
    r"(?<![a-z0-9])athlon(?:[\s\-]+(silver|gold|black))?(?:[\s\-]+(\d{3,4}[a-z]{0,2}))?(?![a-z0-9])" + _NOT_A_MODEL
)
_EPYC_RE = re.compile(r"(?<![a-z0-9])epyc(?:[\s\-]+(\d{3,4}[a-z0-9]*))?(?![a-z0-9])")
_AMD_APU_RE = re.compile(
    r"(?<![a-z0-9])(?:amd[\s\-]+(a(?:4|6|8|9|10|12)|e[12])(?:[\s\-]+(\d{4}[a-z]{0,2}))?"
    r"|(a(?:4|6|8|9|10|12))-(\d{4}[a-z]{0,2}))(?![a-z0-9])"
)
#: "Snapdragon X Elite X1E-78-100", "Snapdragon X X1-26-100", "Snapdragon X2 Elite", "Snapdragon X1P-42-100",
#: "Snapdragon Elite" (an X Elite), "Snapdragon C1".
_SNAPDRAGON_RE = re.compile(
    r"(?<![a-z0-9])snapdragon(?:[\s\-]+(x2?|c1?))?(?:[\s\-]+(elite|plus))?"
    r"(?:[\s\-]+(x[12][ep]?-\d{2}-\d{3}))?(?![a-z0-9])"
)
_CORE2_RE = re.compile(r"(?<![a-z0-9])core[\s\-]*2[\s\-]*(duo|quad)(?![a-z0-9])")

_BARE_CORE_I_RE = re.compile(r"(?<![a-z0-9])(?:core[\s\-]*)?i([3579])(?![a-z0-9])")
_BARE_ULTRA_RE = re.compile(r"(?<![a-z0-9])(?:core[\s\-]*)?ultra[\s\-]*([579])(?![a-z0-9])")
#: "Core 5", "Core 7" with no number (Intel's 2024+ names), but not a core
#: count with a clock speed ("8 core 5 GHz", "6 core 3.5 GHz").
_BARE_CORE_SERIES_RE = re.compile(
    r"(?<![a-z0-9])core[\s\-]?([357])(?![a-z0-9])(?![.,]\d)(?!\s*(?:ghz|gb|jezgr|core|x\b))"
)
_BARE_RYZEN_RE = re.compile(
    r"(?<![a-z0-9])(?:ryzen[\s\-]*([3579])|(?<!radeon )(?<!radeon-)r([3579])(?!\s*m\d))(?![a-z0-9])"
)
_BARE_RYZEN_ANY_RE = re.compile(r"(?<![a-z0-9])ryzen(?![a-z0-9])")
#: "Ryzen AI 7", "Ryzen 7 AI", "Ryzen AI" with no model number.
_BARE_RYZEN_AI_RE = re.compile(
    r"(?<![a-z0-9])ryzen[\s\-]*(?:ai(?:[\s\-]*(max))?(?:[\s\-]*([579])(?![a-z0-9]))?|([579])[\s\-]*ai)(?![a-z0-9])"
)

#: "11th gen", "11. gen", "11 generacija", "i5-11th", "gen 11" …
_GEN_RE = re.compile(
    r"(?<![a-z0-9.,])(\d{1,2})(?:\s?(?:th|st|nd|rd|te|ta)(?![a-z])|\s?[.\-]?\s?gen(?![a-z])|\s?[.\-]?\s?generacij[aeu])"
    r"|(?<![a-z0-9])generacij[aeu]\s*[:\-]?\s*(\d{1,2})(?![a-z0-9])"
)

_RYZEN_TIER_BY_DIGIT = {"1": "3", "2": "3", "3": "3", "4": "3", "5": "5", "6": "5",
                        "7": "7", "8": "7", "9": "9", "0": "5"}


def _intel_gen(num: str) -> int | None:
    """Derive the Intel Core generation from the model number."""
    if len(num) == 3:
        return 1
    if len(num) == 5 or num[:2] in ("10", "11", "12", "13", "14"):
        return int(num[:2])
    return int(num[0]) if num[0] in "23456789" else None


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _build_snapdragon(m: re.Match[str]) -> CpuNorm:
    series, tier, code = m.group(1), m.group(2), m.group(3)
    if tier and not series:
        series = "x"
    if code:
        series = series or ("x2" if code.startswith("x2") else "x")
        tier = tier or {"e": "elite", "p": "plus"}.get(code[2])
    name = " ".join(
        x for x in ("Qualcomm Snapdragon", (series or "").upper(), (tier or "").title(), (code or "").upper()) if x
    )
    return CpuNorm(name, True, "Qualcomm Snapdragon", None, code.upper() if code else None)


def normalize_cpu(text: str | None) -> CpuNorm:
    """Extract & canonicalize a CPU name from free text.

    The first CPU with a model number wins; a bare family ("i5", "Ryzen 7") is
    used only when no model number appears anywhere. ``recognized=False`` with a
    raw candidate means something CPU-like was seen that matches no known
    pattern (PRD §8.3 "flag as unknown hardware").
    """
    try:
        return _normalize_cpu_inner(text)
    except Exception:  # parsing must not take down a run (PRD §18)
        return CpuNorm(None, False)


def _normalize_cpu_inner(text: str | None) -> CpuNorm:
    t = clean_text(text)
    if not t:
        return CpuNorm(None, False)
    low = t.lower()

    found: list[tuple[int, CpuNorm]] = []

    def add(m: re.Match[str] | None, build) -> None:
        if m is not None:
            norm = build(m)
            if norm is not None:
                found.append((m.start(), norm))

    def add_first(pattern: re.Pattern[str], build) -> None:
        """The first match that names a chip, past numbers that name none."""
        hits = ((m.start(), build(m)) for m in pattern.finditer(low))
        hit = next((h for h in hits if h[1] is not None), None)
        if hit is not None:
            found.append(hit)

    add_first(_CORE_I_RE, _build_core_i)
    add(_ASUS_CPU_CODE_RE.search(low), _build_asus_code)
    add(_CORE_M_RE.search(low), _build_core_m)
    add(_ULTRA_RE.search(low), lambda m: _ultra_or_core(m.group(1), m.group(2), m.group(3).upper()))
    add(_CORE_SERIES_RE.search(low), _build_core_series)
    add(_ULTRA3_RE.search(low), lambda m: _ultra_or_core(
        m.group(2), m.group(3), (m.group(4) or "").upper(), "X" if m.group(1) else ""))
    add(_CORE_SHORT_RE.search(low), lambda m: CpuNorm(
        f"Intel Core {m.group(1)} {m.group(2)}{m.group(3).upper()}", True,
        f"Intel Core {m.group(1)}", int(m.group(2)[0]), f"{m.group(2)}{m.group(3).upper()}"))
    if "ryzen" not in low and "amd" not in low:
        add(_CORE_SPACED_RE.search(low), lambda m: _ultra_or_core(m.group(1), m.group(2), m.group(3).upper()))
    add(_CORE_C_SHORT_RE.search(low), lambda m: _plain_core(
        m.group(1) or m.group(4), m.group(2) or m.group(5), (m.group(3) or "").upper()))
    add(_CORE_I_SERIES_RE.search(low), lambda m: _ultra_or_core(
        m.group(1), m.group(2), m.group(3).upper()))
    add(_ULTRA_NO_TIER_RE.search(low), lambda m: _ultra_or_core(
        _ULTRA_TIER_BY_DIGIT[m.group(1)[1]], m.group(1), m.group(2).upper()))
    add(_RYZEN_AI_RE.search(low), _build_ryzen_ai)
    add(_RYZEN_AI_SHORT_RE.search(low), lambda m: _ryzen_ai(m.group(1) or m.group(2) or m.group(3), m.group(4)))
    add_first(_RYZEN_RE, _build_ryzen)
    add(_RYZEN_3DIGIT_RE.search(low), lambda m: CpuNorm(
        f"AMD Ryzen {m.group(1) or m.group(3)} {m.group(2) or m.group(4)}", True,
        f"AMD Ryzen {m.group(1) or m.group(3)}", int((m.group(2) or m.group(4))[0]), m.group(2) or m.group(4)))
    add(_apple_match(low), lambda m: CpuNorm(
        f"Apple M{m.group(1)}" + (f" {m.group(2).title()}" if m.group(2) else ""),
        True, "Apple Silicon", int(m.group(1)), f"M{m.group(1)}"))
    # A MacBook's A-series chip is always the Pro (the MacBook Neo's A18 Pro).
    add(_apple_a_match(low), lambda m: CpuNorm(
        f"Apple A{m.group(2)}" + (" Pro" if m.group(3) or "macbook" in low else ""), True,
        "Apple Silicon", int(m.group(2)), f"A{m.group(2)}" + (" Pro" if m.group(3) or "macbook" in low else "")))
    add(_XEON_RE.search(low), lambda m: _build_word("Intel Xeon", m.group(1)))
    add(_LEGACY_INTEL_RE.search(low), lambda m: _build_word(f"Intel {m.group(1).title()}", m.group(2)))
    add(_intel_n_match(low), _build_intel_n)
    add(_ATHLON_RE.search(low), lambda m: _build_word(
        " ".join(x for x in ("AMD Athlon", (m.group(1) or "").title()) if x), m.group(2), "AMD Athlon"))
    add(_EPYC_RE.search(low), lambda m: _build_word("AMD EPYC", m.group(1)))
    add(_AMD_APU_RE.search(low), _build_amd_apu)
    add(_SNAPDRAGON_RE.search(low), _build_snapdragon)
    add(_CORE2_RE.search(low), lambda m: CpuNorm(
        f"Intel Core 2 {m.group(1).title()}", True, f"Intel Core 2 {m.group(1).title()}"))

    with_model = [f for f in found if f[1].model]
    if with_model:
        return min(with_model, key=lambda f: f[0])[1]
    m = _R_NUMBER_RE.search(low)
    if m and not _INTEL_NAMED_RE.search(low):
        return _ryzen_ai(m.group(1), m.group(3)) if m.group(3) else CpuNorm(
            f"AMD Ryzen {m.group(1)} {m.group(2)}", True, f"AMD Ryzen {m.group(1)}", int(m.group(2)[0]), m.group(2))

    bare = _bare_cpu(low)
    if bare is not None:
        return bare
    if found:
        return min(found, key=lambda f: f[0])[1]

    candidate = _guess_unknown_cpu(t)
    return CpuNorm(candidate, False) if candidate else CpuNorm(None, False)


def _build_core_i(m: re.Match[str]) -> CpuNorm | None:
    tier = m.group(1)
    num = m.group(2) or m.group(5)
    suffix = (m.group(3) or m.group(4) or m.group(6) or "").upper()
    if suffix in ("GB", "TB", "IN", "TH", "SD", "RA") or (num == "1080" and suffix == "P"):
        return None
    if not suffix and (_CAPACITY_CODE_RE.fullmatch(num) or _RTX_NUMBER_RE.fullmatch(num)):
        return None  # "i7 4050 24G": the graphics card's number
    gen = _intel_gen(num)
    if gen is None or (len(num) == 5 and not 10 <= gen <= 14):
        return None
    model = f"{num}{suffix}"
    return CpuNorm(f"Intel Core i{tier}-{model}", True, f"Intel Core i{tier}", gen, model)


def _build_asus_code(m: re.Match[str]) -> CpuNorm:
    family, gen = f"Intel Core i{m.group(2)}", _ASUS_INTEL_GEN.get(m.group(1))
    return CpuNorm(f"{family} {_ordinal(gen)} Gen" if gen else family, True, family, gen)


def _build_core_m(m: re.Match[str]) -> CpuNorm:
    family = f"Intel Core m{m.group(1) or m.group(3) or ''}"
    model = (m.group(2) or m.group(4) or "").upper()
    return CpuNorm(f"{family}-{model}" if model else family, True, family, int(model[0]) if model else None, model or None)


def _build_ryzen(m: re.Match[str]) -> CpuNorm | None:
    tier, num, suffix = m.group(1), m.group(2), (m.group(3) or "").upper()
    if suffix in ("GB", "TB", "SS", "RA", "IN"):
        suffix = ""
    if num[0] not in "123456789":
        return None
    if not suffix and _RTX_NUMBER_RE.fullmatch(num):  # "Ryzen 7 4060": the graphics card's number
        return None
    if tier is None:
        tier = _RYZEN_TIER_BY_DIGIT[num[1]]
    model = f"{num}{suffix}"
    return CpuNorm(f"AMD Ryzen {tier} {model}", True, f"AMD Ryzen {tier}", int(num[0]), model)


def _build_ryzen_ai(m: re.Match[str]) -> CpuNorm | None:
    if m.group(2) and not m.group(1):
        return _ryzen_ai(m.group(2), m.group(4), hx=bool(m.group(3)))
    family = "AMD Ryzen AI" + (" Max" if m.group(1) else "") + (f" {m.group(2)}" if m.group(2) else "")
    model = ("HX " if m.group(3) else "") + m.group(4)
    return CpuNorm(f"{family} {model}", True, family, int(m.group(4)[0]), model)


def _ryzen_ai(tier: str, number: str, hx: bool = False) -> CpuNorm:
    """"Ryzen AI 7 350"; the 370 and 375 (and 470, 475) are only sold as HX."""
    family = f"AMD Ryzen AI {tier}"
    model = f"HX {number}" if hx or number in ("370", "375", "470", "475") else number
    return CpuNorm(f"{family} {model}", True, family, int(number[0]), model)


def _intel_n_match(low: str) -> re.Match[str] | None:
    """The first Intel N-series chip named. A bare "N4020" counts unless the ad
    names a maker whose laptops are called that; "Celeron N4020" always does."""
    bare_ok = not _N_NAMED_LAPTOPS_RE.search(low)
    return next(
        (m for m in _INTEL_N_RE.finditer(low)
         if m.group(2) in _INTEL_N_NAMES and (bare_ok or m.group(1))),
        None,
    )


def _build_intel_n(m: re.Match[str]) -> CpuNorm:
    name, family = _INTEL_N_NAMES[m.group(2)]
    return CpuNorm(f"{name}{m.group(2)}", True, family, None, f"N{m.group(2)}")


def _build_word(word: str, model: str | None, family: str | None = None) -> CpuNorm:
    model = re.sub(r"\s+", "", model).upper() if model else None
    return CpuNorm(f"{word} {model}" if model else word, True, family or word, None, model)


def _build_amd_apu(m: re.Match[str]) -> CpuNorm:
    family = f"AMD {(m.group(1) or m.group(3)).upper()}"
    model = (m.group(2) or m.group(4) or "").upper()
    return CpuNorm(f"{family}-{model}" if model else family, True, family, None, model or None)


def _apple_match(low: str) -> re.Match[str] | None:
    m = next((m for m in _APPLE_RE.finditer(low) if not _is_core_m(low, m)), None)
    if m and (m.group(2) or re.search(r"mac|apple", low)):
        return m
    return None


def _is_core_m(low: str, m: re.Match[str]) -> bool:
    """Whether the "m5" matched is Intel's Core m5 rather than Apple's M5."""
    return any(c.start() <= m.start() < c.end() for c in _CORE_M_RE.finditer(low))


def _build_core_series(m: re.Match[str]) -> CpuNorm:
    """"Core 5 120U"; "Core 5 225U" is a Core Ultra 5 225U, as series 1 and 2
    plain Core models end in 0."""
    tier, number, suffix = m.group(1), m.group(2), (m.group(3) or "").upper()
    return _ultra_or_core(tier, number, suffix) if number[0] in "12" else _plain_core(tier, number, suffix)


def _plain_core(tier: str, number: str, suffix: str) -> CpuNorm:
    return CpuNorm(f"Intel Core {tier} {number}{suffix}", True, f"Intel Core {tier}",
                   int(number[0]), f"{number}{suffix}")


def _ultra_or_core(tier: str, number: str, suffix: str, x: str = "") -> CpuNorm:
    """A Core Ultra, or the plain Core that shops also call "Ultra" ("U5 120U").

    Plain Core models end in 0 (100U, 120U, 220H, 320), but for the Core 5
    205H; Core Ultra models never do (125U, 226V, 255H, 325).
    """
    if number.endswith("0") or number == "205":
        return _plain_core(tier, number, suffix)
    return CpuNorm(f"Intel Core Ultra {x}{tier} {number}{suffix}", True, f"Intel Core Ultra {tier}",
                   int(number[0]), f"{number}{suffix}")


def _apple_a_match(low: str) -> re.Match[str] | None:
    """An A-series chip, said with "Pro", "Apple" or in a MacBook ad."""
    m = _APPLE_A_RE.search(low)
    if m and (m.group(1) or m.group(3) or "macbook" in low):
        return m
    return None


def _bare_cpu(low: str) -> CpuNorm | None:
    """A CPU family without a model number, plus its generation when stated."""
    m = _BARE_ULTRA_RE.search(low)
    if m:
        family = f"Intel Core Ultra {m.group(1)}"
        return CpuNorm(family, True, family)
    m = _BARE_CORE_SERIES_RE.search(low)
    if m and not _BARE_CORE_I_RE.search(low):
        family = f"Intel Core {m.group(1)}"
        return CpuNorm(family, True, family)
    m = _BARE_CORE_I_RE.search(low)
    if m:
        family = f"Intel Core i{m.group(1)}"
        gen = _stated_generation(low, m)
        return CpuNorm(f"{family} {_ordinal(gen)} Gen" if gen else family, True, family, gen)
    m = _BARE_RYZEN_AI_RE.search(low)
    if m:
        tier = m.group(2) or m.group(3)
        family = "AMD Ryzen AI" + (" Max" if m.group(1) else "") + (f" {tier}" if tier else "")
        return CpuNorm(family, True, family)
    m = _BARE_RYZEN_RE.search(low)
    if m:
        family = f"AMD Ryzen {m.group(1) or m.group(2)}"
        return CpuNorm(family, True, family)
    if _BARE_RYZEN_ANY_RE.search(low):
        return CpuNorm("AMD Ryzen", True, "AMD Ryzen")
    return None


def _stated_generation(low: str, cpu: re.Match[str]) -> int | None:
    """Intel generation written next to the CPU ("i5-11th", "11th gen i5")."""
    best: tuple[int, int] | None = None
    for m in _GEN_RE.finditer(low):
        gen = int(m.group(1) or m.group(2))
        distance = m.start() - cpu.end() if m.start() >= cpu.end() else cpu.start() - m.end()
        if 1 <= gen <= 14 and distance <= 25 and (best is None or distance < best[0]):
            best = (distance, gen)
    return best[1] if best else None


_UNKNOWN_CPU_RE = re.compile(
    r"\b(intel|amd)[\s\-]+((?!hd\b|uhd\b|iris\b|arc\b|radeon\b|rx\b|vega\b|graphics\b|grafik|firepro\b|quadro\b)"
    r"[a-z]+[\s\-]?[a-z]?\d{2,4}[a-z]{0,2})\b",
    re.IGNORECASE,
)


def _guess_unknown_cpu(text: str) -> str | None:
    m = _UNKNOWN_CPU_RE.search(text)
    if not m:
        return None
    vendor = "Intel" if m.group(1).lower() == "intel" else "AMD"
    return f"{vendor} {m.group(2)}"


def cpu_is_apple_silicon(cpu: CpuNorm) -> bool:
    return bool(cpu.canonical and cpu.canonical.startswith("Apple"))


# --------------------------------------------------------------------------- #
# GPU normalization (PRD §9: GTX ≠ RTX ≠ "better just because NVIDIA")
# --------------------------------------------------------------------------- #

_RTX_A_RE = re.compile(r"\brtx[\s\-]*a(\d{3,4})\b", re.IGNORECASE)
_RTX_ADA_RE = re.compile(r"\brtx[\s\-]*(\d{3,4})[\s\-]*ada\b", re.IGNORECASE)
_RTX_PRO_RE = re.compile(r"\brtx[\s\-]*pro[\s\-]*(\d{3,4})\b", re.IGNORECASE)
_RTX_RE = re.compile(r"\brtx[\s\-]*(\d{4})[\s\-]*(ti|super)?(?![a-z0-9])", re.IGNORECASE)
#: The model numbers of GeForce RTX laptop cards: 2050 to 5090.
_RTX_NUMBER_RE = re.compile(r"[2-5]0[5-9]0")
_GTX_RE = re.compile(r"\bgtx[\s\-]*(\d{3,4})[\s\-]*(ti|super|m|mx)?(?![a-z0-9])", re.IGNORECASE)
_GEFORCE_M_RE = re.compile(
    r"\b(?:(?:geforce|nvidia)[\s\-]+(?:gt[\s\-]*)?|gt[\s\-]*)(\d{3})[\s\-]?(mx?|m)\b", re.IGNORECASE
)
#: A card named by its number alone: "Nvidia GF. 3050-4GB", "GFX 3070",
#: "NVIDIA 1050", or "5050 8GB" with its memory.
_NVIDIA_NUMBER_RE = re.compile(
    r"\b(?:nvidia|geforce|gfx|gf\.?)[\s\-]+([2-5]0[5-9]0|10[5-8]0|16[56]0)[\s\-]*(ti|super)?(?![a-z0-9])", re.IGNORECASE
)
_NUMBER_AND_VRAM_RE = re.compile(
    r"(?<![\w./\-])(?<!\d,)([2-5]0[5-9]0)[\s\-]*(ti)?[\s\-]+([4-8])\s?gb\b", re.IGNORECASE
)
_MX_RE = re.compile(r"\bmx[\s\-]*([1-5][1-9]0)\b", re.IGNORECASE)
_QUADRO_RE = re.compile(r"\bquadro[\s\-]+(rtx[\s\-]*)?([tpmk]?[\s\-]?\d{3,4}m?)\b", re.IGNORECASE)
_NVIDIA_T_RE = re.compile(r"\bt(400|500|550|600|1000|1200|2000)\b", re.IGNORECASE)
_TESLA_RE = re.compile(r"\btesla[\s\-]+([a-z]?\d{2,4})\b", re.IGNORECASE)

#: The RX 540X-580X are 2018's names for the RX 540-580.
_RX_RE = re.compile(
    r"\b(?:radeon[\s\-]+)?rx[\s\-]*(5[4-8]0x|[4-9]\d{2,3})[\s\-]?(xtx|xt|m|s)?(?![a-z0-9])", re.IGNORECASE
)
_RADEON_PRO_RE = re.compile(
    r"\b(?:radeon[\s\-]+pro[\s\-]+(?:wx[\s\-]*)?|firepro[\s\-]+)(w?\d{3,4}[mx]?)\b", re.IGNORECASE
)
_RADEON_RM_RE = re.compile(r"\b(?:radeon[\s\-]+)?r([579])[\s\-]+(m\d{3}x?)\b", re.IGNORECASE)
_RADEON_HD_M_RE = re.compile(r"\bradeon[\s\-]+hd[\s\-]*(\d{4}m)\b", re.IGNORECASE)
_RADEON_DGPU_RE = re.compile(r"\bradeon[\s\-]+(520|530|535|540x?|550x?|620|625|630)\b", re.IGNORECASE)
_RADEON_IGPU_M_RE = re.compile(r"\b(610|660|680|740|760|780|820|840|860|880|890)m\b", re.IGNORECASE)
_RADEON_IGPU_R_RE = re.compile(r"\bradeon[\s\-]+r([2-7])\b", re.IGNORECASE)
_RADEON_IGPU_NUM_RE = re.compile(r"\bradeon[\s\-]+(\d{3})[\s\-]+graphics\b", re.IGNORECASE)
_VEGA_RE = re.compile(r"\bvega(?:[\s\-]*(\d{1,2}))?\b", re.IGNORECASE)

_ARC_DGPU_RE = re.compile(r"\barc[\s\-]*(?:graphics[\s\-]*)?([ab]\d{3}m?)\b", re.IGNORECASE)
_ARC_RE = re.compile(r"\b(?:intel[\s\-]+arc|arc[\s\-]+graphics|arc[\s\-]+(1[34]0[vt]))\b(?:[\s\-]*(1[34]0[vt])\b)?", re.IGNORECASE)
_IRIS_RE = re.compile(r"\biris(?:[\s\-]*(xe|plus|pro))?(?:[\s\-]+graphics)?(?:[\s\-]*(5\d0|6[45]\d))?\b", re.IGNORECASE)
_INTEL_HD_RE = re.compile(
    r"\b(?:intel[\s\-]+)?(u?hd)[\s\-]*(?:graphics[\s\-]*)?"
    r"(2000|2500|3000|4000|4200|4400|4600|5000|5300|5500|6000|400|405|500|505|510|515|520|530|600|605|610|615|617|620|630|730|750|770)\b"
    r"|\bintel[\s\-]+(u?hd)\b|\b(u?hd)[\s\-]+graphics\b",
    re.IGNORECASE,
)

_VRAM_RE = re.compile(
    r"(?<![\w.,])(\d{1,2})\s*gb\s*(?:vram|gddr\d?x?)\b|\b(?:vram|gddr\d?x?)\s*:?\s*(\d{1,2})\s*gb\b",
    re.IGNORECASE,
)


#: A graphics card by name, "RTX 4060", "R7 360", or by number alone, "3050".
_CARD = (
    r"(?:\b(?:rtx|gtx|mx|rx|quadro)[\s\-]*[a-z]?\d{3,4}(?:[\s\-]?(?:ti|super|xt|x|ada|m))?"
    r"|\br[579][\s\-]+m?3\d{2}x?|\bgt\s?\d{3}m?|\bt(?:1000|1200|2000)"
    r"|(?<![\w./\-])[2-5]0[5-9]0(?:[\s\-]?ti)?)"
)
#: "GTX 1650 4GB": a figure this small right after a graphics card is its own memory.
_GPU_VRAM_RE = re.compile(_CARD + r"[\s,\-]+(?:od\s+)?([2346])\s?(?:gb|gigabajta?)\b", re.IGNORECASE)
#: "NVIDIA 4GB", "Radeon 2 GB", "grafička 2gb", "4GB grafika": the same without the card's name.
_CARD_MEMORY_RE = re.compile(
    r"\b(?:nvidia|geforce|radeon|gpu)\s+[1-46]\s?(?:gb|gigabajta?)\b(?!\s*(?:ram|lp?ddr|ddr|memorij))"
    r"|\b(?:dual)?gra(?:f|ph)i\w*\s+[1-46]\s?(?:gb?|gigabajta?)\b(?!\s*(?:ram|memorij))"
    r"|(?<![\w.,])[1-46]\s?(?:gb|gigabajta?)\s+(?:gra(?:f|ph)i\w*|gpu|vga)\b(?!\s*:)",
    re.IGNORECASE,
)
#: "RTX 4060 8GB" may be the card's memory or the laptop's.
_CARD_THEN_8GB_RE = re.compile(r"(" + _CARD + r")[\s\-]+8\s?gb\b(?!\s*(?:ram|lp?ddr|ddr|memorij))", re.IGNORECASE)


#: "32GB RTX 5060 8GB": with the RAM already stated, a figure after the card is the card's.
_RAM_THEN_VRAM_RE = re.compile(
    r"((?<!\d)\d{1,2}\s?gb\b.{0,30}?\b(?:rtx|gtx|rx|quadro)[\s\-]*[a-z]?\d{3,4}"
    r"(?:[\s\-]?(?:ti|super|xt|x|ada|m))?[\s,]+)\d{1,2}\s?gb\b",
    re.IGNORECASE,
)


def normalize_gpu(text: str | None) -> GpuNorm:
    """Canonicalize a GPU name; distinguish integrated vs dedicated vs absent.

    No GPU mention → ``(None, recognized=False, is_dedicated=None)``: the caller
    must treat this as *unknown*, not as "no GPU" (PRD §8.3). Never raises.
    """
    try:
        return _normalize_gpu_inner(text)
    except Exception:
        return GpuNorm(None, False, None)


def _normalize_gpu_inner(text: str | None) -> GpuNorm:
    t = clean_text(text)
    if not t:
        return GpuNorm(None, False, None)
    low = t.lower()
    vm = _VRAM_RE.search(t) or _GPU_VRAM_RE.search(t)
    vram = next((int(g) for g in vm.groups() if g), None) if vm else None

    def dedicated(canonical: str | None, family: str | None = None) -> GpuNorm:
        return GpuNorm(canonical, True, True, family, vram)

    # --- Dedicated NVIDIA -------------------------------------------------- #
    m = _RTX_A_RE.search(t)
    if m:
        return dedicated(f"NVIDIA RTX A{m.group(1)}", "RTX A")
    m = _RTX_ADA_RE.search(t)
    if m:
        return dedicated(f"NVIDIA RTX {m.group(1)} Ada", "RTX Ada")
    m = _RTX_PRO_RE.search(t)
    if m:
        return dedicated(f"NVIDIA RTX PRO {m.group(1)}", "RTX PRO")
    m = _QUADRO_RE.search(t)
    if m:
        model = re.sub(r"[\s\-]", "", m.group(2)).upper()
        return dedicated(f"NVIDIA Quadro {'RTX ' if m.group(1) else ''}{model}", "Quadro")
    m = _RTX_RE.search(t)
    if m:
        model, variant = m.group(1), (m.group(2) or "").title()
        if not _RTX_NUMBER_RE.fullmatch(model):  # RTX 3000/4000… are workstation parts
            return dedicated(f"NVIDIA Quadro RTX {model}", "Quadro")
        return dedicated(*_geforce(model, variant))
    m = _NVIDIA_NUMBER_RE.search(t) or _NUMBER_AND_VRAM_RE.search(t)
    if m:
        if vram is None and m.re is _NUMBER_AND_VRAM_RE:
            vram = int(m.group(3))
        return dedicated(*_geforce(m.group(1), m.group(2) or ""))
    m = _GTX_RE.search(t)
    if m:
        model, variant = m.group(1), (m.group(2) or "").lower()
        if variant in ("m", "mx"):
            return dedicated(f"NVIDIA GeForce GTX {model}M", f"GTX {model[:-2]}")
        return dedicated(
            f"NVIDIA GeForce GTX {model}{' ' + variant.title() if variant else ''} Laptop",
            f"GTX {model[:-2]}",
        )
    m = _MX_RE.search(t)
    if m:
        return dedicated(f"NVIDIA GeForce MX{m.group(1)}", "GeForce MX")
    m = _GEFORCE_M_RE.search(t)
    if m:
        return dedicated(f"NVIDIA GeForce {m.group(1)}{m.group(2).upper()}", "GeForce M")
    m = _TESLA_RE.search(t)
    if m:
        return dedicated(f"NVIDIA Tesla {m.group(1).upper()}", "Tesla")
    if "nvidia" in low:
        m = _NVIDIA_T_RE.search(t)
        if m:
            return dedicated(f"NVIDIA T{m.group(1)}", "NVIDIA T")

    # --- Dedicated AMD / Intel Arc ------------------------------------------ #
    m = _RX_RE.search(t)
    if m:
        model, variant = m.group(1).upper(), (m.group(2) or "").upper()
        joined = f"{model}{variant}" if variant in ("M", "S", "") else f"{model} {variant}"
        return dedicated(f"AMD Radeon RX {joined}", f"RX {model[0]}")
    m = _RADEON_PRO_RE.search(t)
    if m:
        return dedicated(f"AMD Radeon Pro {m.group(1).upper()}", "Radeon Pro")
    m = _RADEON_RM_RE.search(t)
    if m:
        return dedicated(f"AMD Radeon R{m.group(1)} {m.group(2).upper()}", "Radeon R")
    m = _RADEON_HD_M_RE.search(t)
    if m:
        return dedicated(f"AMD Radeon HD {m.group(1).upper()}", "Radeon HD")
    m = _RADEON_DGPU_RE.search(t)
    if m:
        return dedicated(f"AMD Radeon {m.group(1).upper()}", "Radeon 500")
    m = _ARC_DGPU_RE.search(t)
    if m:
        return dedicated(f"Intel Arc {m.group(1).upper()}", "Intel Arc")

    # --- Integrated -------------------------------------------------------- #
    m = _IRIS_RE.search(t)
    if m:
        kind = (m.group(1) or "").title()
        canonical = f"Intel Iris {kind} Graphics" if kind else "Intel Iris Graphics"
        if m.group(2) and kind != "Xe":
            canonical += f" {m.group(2)}"
        return GpuNorm(canonical, True, False, f"Intel Iris {kind}".strip())
    m = _ARC_RE.search(t)
    if m:
        model = (m.group(1) or m.group(2) or "").upper()
        return GpuNorm(f"Intel Arc {model}" if model else "Intel Arc Graphics", True, False, "Intel Arc")
    m = _RADEON_IGPU_M_RE.search(t)
    if m and "intel" in low and not re.search(r"radeon|ryzen|\bamd\b", low):
        return dedicated(f"NVIDIA GeForce GTX {m.group(1)}M", "GTX")  # "i7, Intel GTC 880M 8 giga"
    if m and re.search(r"radeon|ryzen|amd|grafi", low):
        return GpuNorm(f"AMD Radeon {m.group(1)}M", True, False, "Radeon Graphics")
    m = _VEGA_RE.search(t)
    if m:
        num = f" {m.group(1)}" if m.group(1) else ""
        return GpuNorm(f"AMD Radeon Vega{num} Graphics", True, False, "Radeon Vega")
    m = _RADEON_IGPU_R_RE.search(t)
    if m:
        return GpuNorm(f"AMD Radeon R{m.group(1)} Graphics", True, False, "Radeon R")
    m = _RADEON_IGPU_NUM_RE.search(t)
    if m:
        return GpuNorm(f"AMD Radeon {m.group(1)} Graphics", True, False, "Radeon Graphics")
    m = _INTEL_HD_RE.search(t)
    if m:
        kind = (m.group(1) or m.group(3) or m.group(4)).upper()
        num = f" {m.group(2)}" if m.group(2) else ""
        return GpuNorm(f"Intel {kind} Graphics{num}", True, False, f"Intel {kind} Graphics")
    if re.search(r"\bradeon\s+graphics\b", low):
        return GpuNorm("AMD Radeon Graphics", True, False, "Radeon Graphics")
    # "Vrsta grafičke: Zasebna" is the seller's own answer on OLX's ad form.
    stated_dedicated = re.search(r"\bzasebn\w*", low)
    if "radeon" in low and not stated_dedicated:  # no model stated: likely integrated, never claimed dedicated
        return GpuNorm("AMD Radeon Graphics", False, False, "Radeon Graphics")

    # --- Language hints without a model ------------------------------------ #
    if stated_dedicated or re.search(r"\bdedicira?n\w*|\bdedicated\b|\beksterna\s+grafik|\bdiscrete\s+graphic|\bnvidia\b|\bgeforce\b", low):
        return GpuNorm(None, True, True, None, vram)
    if re.search(r"\bintegri[rs]an\w*|\bintegrated\b", low):
        return GpuNorm(None, True, False)

    return GpuNorm(None, False, None)


def _geforce(number: str, variant: str = "") -> tuple[str, str]:
    """A GeForce card's name and family: "4060" -> ("NVIDIA GeForce RTX 4060 Laptop", "RTX 40")."""
    line = "RTX" if _RTX_NUMBER_RE.fullmatch(number) else "GTX"
    return f"NVIDIA GeForce {line} {number}{' ' + variant.title() if variant else ''} Laptop", f"{line} {number[:2]}"


# --------------------------------------------------------------------------- #
# Graphics cards of gaming laptops
#
# Gaming lines are only sold with a graphics card, which many ads don't name:
# they give its number alone, or a model code whose letters stand for it, or
# tick "Integrisana" (integrated).
# --------------------------------------------------------------------------- #

_GAMING_LINE_RE = re.compile(
    r"\b(?:rog(?!\s+(?:(?:xbox\s+)?ally|flow))|tuf|legion(?!\s+go)|loq|nitro|predator|omen|victus|alienware|aorus"
    r"|(?:ideapad|pavilion)\s+gaming|gigabyte\s+(?:nb\s+)?(?:gaming|eagle|g[567])"
    r"|msi\s+(?:\w+\s+)?(?:katana|cyborg|raider|vector|stealth|sword|crosshair|pulse|titan|thin))\b",
    re.IGNORECASE,
)
_CARD_NUMBER_RE = re.compile(r"(?<![\w./\-])(?<!\d,)([2-5]0[5-9]0)[\s\-]*(ti)?(?![\w/]|\s*x\b)", re.IGNORECASE)

#: "G614PR", "FX607VJR", "FA506NCG": the size, then a letter for the platform
#: and one for the graphics card.
_ASUS_CARD_CODE_RE = re.compile(r"\b((?:G|FX|FA|GU|GA|GV|GX|GZ)([4-8])\d{2}([A-Z])([A-Z])[A-Z]{0,2}\d?)\b", re.IGNORECASE)
#: What the card letter means changes with the generation, which the platform
#: letter and the size tell. From ASUS's own lists of the 2022, 2023 and 2024
#: models; for 2021 and 2025, from the ads that name both. (platform letters,
#: size digits, cards); a letter in none of them says nothing.
_ASUS_CARDS: tuple[tuple[str, str, dict[str, str]], ...] = (
    ("QH", "45678", {"C": "3050", "E": "3050 Ti", "M": "3060", "R": "3070", "S": "3080"}),
    ("RZ", "45678", {"C": "3050", "E": "3050 Ti", "M": "3060", "S": "3080", "W": "3070 Ti", "X": "3080 Ti"}),
    ("Z", "45678", {"U": "4050", "V": "4060", "I": "4070"}),
    ("N", "45678", {"C": "3050"}),
    ("NPVX", "57", {"F": "2050", "J": "3050", "U": "4050", "V": "4060", "I": "4070"}),
    ("JMNPUVX", "468", {"F": "2050", "J": "3050", "U": "4050", "V": "4060", "I": "4070", "Z": "4080", "Y": "4090"}),
    ("ADGJLPSU", "468", {"H": "5050", "M": "5060", "P": "5070", "R": "5070 Ti", "W": "5080", "X": "5090"}),
)
#: MSI's codes work alike: "B13VEK" is a 13th gen with an RTX 4050. From the
#: December 2026 ads that name both; the letters no ad settles are left out.
_MSI_CARD_CODE_RE = re.compile(r"\b([A-E]\d{1,2}[A-Z]?([UVW][C-G])[A-Z]{0,3})\b", re.IGNORECASE)
_MSI_CARDS = {"UC": "3050", "UD": "3050", "VE": "4050", "WE": "5050", "WF": "5060", "WG": "5070"}


def is_gaming_line(title: str | None) -> bool:
    """Whether ``title`` names a laptop line only sold with a graphics card."""
    return bool(_GAMING_LINE_RE.search(clean_text(title)))


def card_by_number(title: str | None) -> GpuNorm | None:
    """The card a gaming laptop's title gives by number alone ("... 512GB 3050")."""
    m = _CARD_NUMBER_RE.search(clean_text(title))
    if m is None:
        return None
    name, family = _geforce(m.group(1), m.group(2) or "")
    return GpuNorm(name, True, True, family)


def card_by_model_code(text: str | None) -> tuple[GpuNorm, str] | None:
    """The card that the letters of an ASUS or MSI gaming model code stand for,
    and the code: "G614PR" -> RTX 5070 Ti."""
    t = clean_text(text)
    if re.search(r"\b(?:asus|rog|tuf)\b", t, re.IGNORECASE):
        for m in _ASUS_CARD_CODE_RE.finditer(t):
            platform, card = m.group(3).upper(), m.group(4).upper()
            for platforms, sizes, cards in _ASUS_CARDS:
                if platform in platforms and m.group(2) in sizes and card in cards:
                    return _card(cards[card]), m.group(1).upper()
    if re.search(r"\bmsi\b", t, re.IGNORECASE):
        for m in _MSI_CARD_CODE_RE.finditer(t):
            number = _MSI_CARDS.get(m.group(2).upper())
            if number:
                return _card(number), m.group(1).upper()
    return None


def _card(number: str) -> GpuNorm:
    name, family = _geforce(*number.split())
    return GpuNorm(name, True, True, family)


# --------------------------------------------------------------------------- #
# Integrated graphics named by the CPU model
#
# A laptop CPU's built-in GPU is fixed by its model: an "i5-1235U" always has
# Iris Xe, a "Ryzen 7 8845HS" a Radeon 780M. Ads rarely name it, so it is
# read off the CPU instead of leaving the GPU unknown.
# --------------------------------------------------------------------------- #

#: Names an ad uses for integrated graphics without saying which one.
GENERIC_IGPU_NAMES = frozenset({
    "AMD Radeon Graphics", "Intel UHD Graphics", "Intel HD Graphics", "Intel Graphics",
})

_INTEL_HD_BY_GEN = {
    # gen: (low-power U/Y parts, H/M parts)
    1: ("Intel HD Graphics", "Intel HD Graphics"),
    2: ("Intel HD Graphics 3000", "Intel HD Graphics 3000"),
    3: ("Intel HD Graphics 4000", "Intel HD Graphics 4000"),
    4: ("Intel HD Graphics 4400", "Intel HD Graphics 4600"),
    5: ("Intel HD Graphics 5500", "Intel HD Graphics 5600"),
    6: ("Intel HD Graphics 520", "Intel HD Graphics 530"),
    7: ("Intel HD Graphics 620", "Intel HD Graphics 630"),
    8: ("Intel UHD Graphics 620", "Intel UHD Graphics 630"),
    9: ("Intel UHD Graphics 620", "Intel UHD Graphics 630"),
    10: ("Intel UHD Graphics 620", "Intel UHD Graphics 630"),
}

_IRIS_XE = "Intel Iris Xe Graphics"
_INTEL_UHD = "Intel UHD Graphics"
#: Core Ultra U and HX parts: Xe graphics too small to carry the Arc name.
_INTEL_GRAPHICS = "Intel Graphics"

#: AMD Ryzen 2000-5000 and 7x30 parts: Radeon Vega, sized by tier (3/5/7/9).
_VEGA_BY_SERIES = {
    2: {"3": 3, "5": 8, "7": 10},
    3: {"3": 3, "5": 8, "7": 10},
    4: {"3": 5, "5": 6, "7": 7, "9": 8},
    5: {"3": 6, "5": 7, "7": 8, "9": 8},
    7: {"3": 6, "5": 7, "7": 8},
}


def _intel_core_igpu(cpu: CpuNorm, tier: str) -> str | None:
    m = re.fullmatch(r"(\d{3,5})([a-z]*)(\d?)", (cpu.model or "").lower())
    if not m or cpu.generation is None:
        return None
    digits, suffix, graphics_level = m.group(1), m.group(2), m.group(3)
    gen = cpu.generation
    if suffix == "g":  # Ice/Tiger Lake: G1/G4 basic graphics, G7 the big one
        if gen == 10:
            return _INTEL_UHD if graphics_level == "1" else "Intel Iris Plus Graphics"
        if gen == 11:
            return _IRIS_XE if graphics_level == "7" else _INTEL_UHD
        return None  # 8th-gen "G" parts carry an AMD Radeon RX Vega M
    if gen in _INTEL_HD_BY_GEN:
        low_power, high_power = _INTEL_HD_BY_GEN[gen]
        return low_power if suffix in ("u", "y", "") else high_power
    if gen == 11:
        return _INTEL_UHD  # Tiger Lake H
    if gen in (12, 13, 14):
        if suffix.startswith("hx") or tier == "3":
            return _INTEL_UHD
        # The cut-down H parts (12450H, 12650H, 13420H, 13620H) carry UHD.
        if suffix.startswith("h") and digits[-2:] in ("50", "20"):
            return _INTEL_UHD
        return _IRIS_XE
    return None


def _intel_core_n_igpu(cpu: CpuNorm) -> str | None:
    """"Core 5 120U" / "Core 7 240H" (2024-25 Raptor Lake refresh)."""
    m = re.fullmatch(r"(\d)\d{2}([a-z]*)", (cpu.model or "").lower())
    if not m:
        return None
    tier = (cpu.family or "")[-1:]
    if m.group(1) not in ("1", "2"):
        return _INTEL_GRAPHICS  # 2026 and later: not named here yet
    if m.group(2) == "u" and tier in ("5", "7"):
        return _IRIS_XE
    return _INTEL_UHD


def _intel_ultra_igpu(cpu: CpuNorm) -> str | None:
    m = re.fullmatch(r"(\d)\d{2}([a-z]*)", (cpu.model or "").lower())
    if not m:
        return None
    series, suffix = m.group(1), m.group(2)
    tier = (cpu.family or "")[-1:]
    if series not in ("1", "2"):
        return _INTEL_GRAPHICS  # series 3 (2026): not named here yet
    if suffix == "v":  # Lunar Lake
        return "Intel Arc 130V" if tier == "5" else "Intel Arc 140V"
    if suffix == "h":
        if series == "1":
            return "Intel Arc Graphics"
        return "Intel Arc 130T" if tier == "5" else "Intel Arc 140T"
    return _INTEL_GRAPHICS  # U and HX parts


def _intel_small_igpu(cpu: CpuNorm) -> str | None:
    """Celeron / Pentium / N-series."""
    model = (cpu.model or "").upper()
    if re.fullmatch(r"N4[01][0-2]0", model):  # Gemini Lake: N4000, N4020, N4100, N4120
        return "Intel UHD Graphics 600"
    if re.fullmatch(r"N50[03]0", model):
        return "Intel UHD Graphics 605"
    if re.fullmatch(r"N\d{3,4}", model):
        return _INTEL_UHD
    return None


def _ryzen_igpu(cpu: CpuNorm, tier: str) -> str | None:
    model = (cpu.model or "").lower()
    m = re.fullmatch(r"(\d)(\d)(\d)(\d)([a-z]*)", model)
    if m:
        series, place, segment = int(m.group(1)), m.group(2), m.group(3) + m.group(4)
        if m.group(5) not in ("u", "h", "hs", "hx"):
            return None  # desktop parts: many have no graphics at all
        if series == 7 and segment == "20":
            return "AMD Radeon 610M"
        if series == 7 and segment == "45":
            return "AMD Radeon 610M"  # Dragon Range HX
        if series == 7 and segment == "35":
            if place in ("2", "4"):
                return None  # 7235HS / 7435HS ship without graphics
            return "AMD Radeon 660M" if tier == "5" else "AMD Radeon 680M"
        if series == 6:
            return "AMD Radeon 660M" if tier == "5" else "AMD Radeon 680M"
        if series in (7, 8) and segment in ("40", "45"):
            if place in ("3", "4", "5"):
                return "AMD Radeon 740M"
            return "AMD Radeon 760M" if place == "6" else "AMD Radeon 780M"
        if series <= 5 or (series == 7 and segment == "30"):
            vega = _VEGA_BY_SERIES.get(series, {}).get(tier)
            return f"AMD Radeon Vega {vega} Graphics" if vega else None
        return None
    if model in ("30", "40"):  # 2025 names for the 7320U and 7520U
        return "AMD Radeon 610M"
    m = re.fullmatch(r"(\d)(\d)0", model)  # 2025 names: "Ryzen 7 250" = 8840HS
    if m and m.group(1) == "2":
        if tier in ("7", "9"):
            return "AMD Radeon 780M"
        if tier == "5" and m.group(2) in ("3", "4"):
            return "AMD Radeon 760M"
        return "AMD Radeon 740M"
    return None


#: Ryzen AI 300 parts by model number. Later series are left unknown until
#: their graphics are known for sure.
_RYZEN_AI_IGPU = {
    "370": "AMD Radeon 890M", "375": "AMD Radeon 890M",
    "360": "AMD Radeon 880M", "365": "AMD Radeon 880M",
    "350": "AMD Radeon 860M",
    "340": "AMD Radeon 840M",
    "330": "AMD Radeon 820M",
}


def _ryzen_ai_igpu(cpu: CpuNorm) -> str | None:
    if "max" in (cpu.canonical or "").lower():
        return None  # Strix Halo: no figures for its Radeon 8050S/8060S yet
    m = re.search(r"(\d{3})$", cpu.model or "")
    return _RYZEN_AI_IGPU.get(m.group(1)) if m else None


def integrated_gpu(cpu: CpuNorm) -> GpuNorm | None:
    """The graphics built into ``cpu``, or None when its model does not say.

    Needs a model number: "Intel Core i5 11th Gen" covers chips with Iris Xe
    and chips with UHD, so it gives nothing. Never raises.
    """
    try:
        name = _integrated_gpu_name(cpu)
    except Exception:
        return None
    if name is None:
        return None
    return GpuNorm(name, True, False, _igpu_family(name))


def _integrated_gpu_name(cpu: CpuNorm) -> str | None:
    if not cpu.canonical or not cpu.model:
        return None
    family = cpu.family or ""
    tier = family[-1:]
    if cpu_is_apple_silicon(cpu):
        return f"{cpu.canonical} GPU"
    if family.startswith("Intel Core Ultra"):
        return _intel_ultra_igpu(cpu)
    if re.fullmatch(r"Intel Core i[3579]", family):
        return _intel_core_igpu(cpu, tier)
    if re.fullmatch(r"Intel Core [3579]", family):
        return _intel_core_n_igpu(cpu)
    if family in ("Intel Celeron", "Intel Pentium", "Intel N-series"):
        return _intel_small_igpu(cpu)
    if family.startswith("AMD Ryzen AI"):
        return _ryzen_ai_igpu(cpu)
    if re.fullmatch(r"AMD Ryzen [3579]", family):
        return _ryzen_igpu(cpu, tier)
    return None


def _igpu_family(name: str) -> str:
    if name.startswith("Apple"):
        return "Apple GPU"
    if "Vega" in name:
        return "Radeon Vega"
    if name.startswith("AMD"):
        return "Radeon Graphics"
    if "Arc" in name:
        return "Intel Arc"
    if "Iris" in name:
        return name.removesuffix(" Graphics")
    if name == _INTEL_GRAPHICS:
        return _INTEL_GRAPHICS
    return "Intel UHD Graphics" if "UHD" in name else "Intel HD Graphics"


# --------------------------------------------------------------------------- #
# RAM / storage (PRD §8.2 examples: "16GB DDR4" → ram_gb=16)
#
# Both values are read from the same list of capacity tokens, because a title
# such as "i5 16GB 512GB SSD" only makes sense when the two are told apart
# together: sizes of 120 GB and up are disks, smaller ones are memory, and the
# neighbouring words settle the overlap.
# --------------------------------------------------------------------------- #

_RAM_SIZES = frozenset({1, 2, 3, 4, 6, 8, 10, 12, 16, 18, 20, 24, 32, 36, 40, 48, 64, 96, 128, 192})
#: Disk sizes trusted without a unit ("256 SSD", "16/512").
_DISK_SIZES = frozenset({120, 128, 180, 240, 250, 256, 480, 500, 512, 960, 1000, 1024, 2000, 2048})
#: Sizes sold (almost) only as SSDs in laptops; spinning disks came in 250/320/500/750/1000.
_SSD_ONLY_SIZES = frozenset({120, 128, 180, 240, 256, 480, 512, 960, 1024, 2048, 4096})
_GB_PER_TB = 1024

#: Numbers that look like capacities but are not: CPU/GPU/screen/speed/year.
_MASKS: tuple[re.Pattern[str], ...] = (
    _VRAM_RE,
    _GPU_VRAM_RE,
    _CARD_MEMORY_RE,
    _CORE_I_RE,
    _ULTRA_RE,
    _CORE_SERIES_RE,
    _RYZEN_AI_RE,
    _RYZEN_RE,
    _RYZEN_3DIGIT_RE,
    _RTX_A_RE,
    _RTX_ADA_RE,
    _RTX_PRO_RE,
    _RTX_RE,
    _GTX_RE,
    _MX_RE,
    _QUADRO_RE,
    _RX_RE,
    re.compile(r"\b(?:up\s+to|do|max\.?|pro[sš]irivo\s+(?:na|do))\s+\d{1,3}\s*(?:gb|tb)\b", re.IGNORECASE),
    re.compile(r"\b\d{1,2}(?:[.,]\d)?\s*(?:\"|''|-?\s?in(?:ch|[cč]\w?)(?:\w*))", re.IGNORECASE),
    re.compile(r"\b1[0-8][.,]\d\b"),
    re.compile(r"\b\d{1,3}\s*%"),
    re.compile(r"\b\d+(?:[.,]\d+)?\s*ghz(?![a-z])", re.IGNORECASE),  # "4.1GHz8GB"
    re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:mhz|ghz|hz|mah|wh|w|nits?|mp|km|bam|eur|mb)\b|\b\d+\s*€", re.IGNORECASE),
    re.compile(r"\b(?:19|20)\d{2}\b(?!\s*(?:gb|g\b))"),
)

_DRIVE_WORD = r"(?:ssd|nvme|hdd|sshd|emmc|m\.2|hard\s*(?:drive|dis[ck]))"
_RAM_WORD = r"(?:ram|lp?ddr\d?x?|ddr\d?|memorij)"

_PAIR_RE = re.compile(
    r"(?<![\w.\-])(?<!(?<!\b[iur])\d/)(\d{1,2})\s*(?:gb|g)?\s*(?:ram\s*)?[/+]\s*(\d{3,4})\s*(?:gb|g)?(?:(?![\w/\-.])|(?=/\d\s?tb\b))",
    re.IGNORECASE,
)
#: Titles a shop's list cut short or ran together: "U7/16/51214\"" is 512 GB and
#: 14 inches, "16GB/5116 FHD" 512 and 16, "U7/16/51 16\"" 512 again.
_CUT_PAIR_RE = re.compile(
    r"((?<![\d.])(?:8|16|24|32|48|64)(?:gb)?/)(51|25)[26]?\s*(1[3-7])(?=\s*(?:\"|”|''|fhd|wuxga|wqxga|2[.,]?[58]?k))",
    re.IGNORECASE,
)
#: "Ryzen 3 308GB DDR5": a Ryzen 3 30 with 8 GB.
_RYZEN_THEN_RAM_RE = re.compile(r"\b(ryzen\s+[357]\s+[34]0)(8|16|24|32)(?=gb\b)", re.IGNORECASE)
#: "16 256SSD" / "8, 256 ssd"
_LOOSE_PAIR_RE = re.compile(
    r"(?<![\w/.,\-])(\d{1,2})\s*[ ,]\s*(\d{3,4})\s*(?:gb)?\s*(?=" + _DRIVE_WORD + r")", re.IGNORECASE
)
_PAIR_TB_RE = re.compile(r"(?<![\w/.\-])(\d{1,2})\s*/\s*(\d)\s*tb\b", re.IGNORECASE)

_UNIT_CAP_RE = re.compile(
    r"(?:(?<![a-z0-9])(?<![^a-z]\d[.,])|(?<=gb)|(?<=tb))(?:(\d)\s*x\s*)?(\d{1,4}(?:[.,]5)?)\s*-?\s*"
    r"(tb|tera(?:bajta?)?|gb|giga(?:bajta?)?|g)(?=$|[^a-z0-9]|ssd|hdd|nvme|emmc|m\.2|ram|lpddr|ddr|\d)",
    re.IGNORECASE,
)
#: The same without a unit: "256 SSD" and "SSD: 256".
_BARE_BEFORE_WORD_RE = re.compile(
    r"(?<![a-z0-9])(?<![^a-z]\d[.,])(\d{1,4})(?=[\s\-]*(" + _DRIVE_WORD + r"|m2\b|" + _RAM_WORD + r"))",
    re.IGNORECASE,
)
_BARE_AFTER_WORD_RE = re.compile(
    r"(" + _DRIVE_WORD + r"|" + _RAM_WORD + r")\s*[:=\-]?\s+(?=(\d{1,4})(?![\w\"'])(?![.,]\d))", re.IGNORECASE
)
#: A word that already belongs to the figure before it ("16GB RAM 512…").
_CLAIMED_RE = re.compile(r"\d\s*(?:gb|tb|g)?[\s\-]*$", re.IGNORECASE)

_FILLER = r"(?:(?:m\.?2|pcie|sata\s?\d?|gen\s?\d|brzi|brz|novi|nov|dual|sodimm|samsung|kingston|disk|type|tip)\s*)*"
_AFTER_DRIVE_RE = re.compile(r"[\s\-,]*" + _FILLER + r"(" + _DRIVE_WORD + r")", re.IGNORECASE)
_AFTER_RAM_RE = re.compile(r"[\s\-]*" + _FILLER + r"(" + _RAM_WORD + r")", re.IGNORECASE)
_BEFORE_RAM_RE = re.compile(_RAM_WORD + r"\w*(?:\s*memorij\w*)?\s*[:=\-]?\s*$", re.IGNORECASE)
_BEFORE_DRIVE_RE = re.compile(r"(" + _DRIVE_WORD + r")\w*\s*(?:disk)?\s*[:=\-]?\s*$", re.IGNORECASE)

_SSD_RE = re.compile(r"ssd|nvme|m\.2|\bpcie\b", re.IGNORECASE)
_HDD_RE = re.compile(r"\bs?hdd\b|\dhdd\b|\b(?:gb|tb)hdd\b|hard\s*(?:drive|dis[ck])|mehani[cč]ki", re.IGNORECASE)
_SSHD_RE = re.compile(r"sshd|hybrid", re.IGNORECASE)
_NO_DRIVE_RE = re.compile(r"\bbez\s+(?:ssd|hdd|diska?|hard\s*diska?)\w*", re.IGNORECASE)


@dataclass(frozen=True)
class _Cap:
    gb: int
    pos: int
    explicit_unit: bool
    role: str | None  # "ram" | "ssd" | "hdd" | "emmc" | None


#: What follows the G of a model's generation: "G8", "G1i", "G10".
_GENERATION_RE = re.compile(r"\d{1,2}[a-z]{0,2}(?![\w])", re.IGNORECASE)


def _drive_role(word: str) -> str:
    w = word.lower()
    if w == "emmc":
        return "emmc"
    if w.startswith("h"):
        return "hdd"
    return "ssd"


def _prepare_capacity_text(text: str | None) -> str:
    t = _RAM_THEN_VRAM_RE.sub(r"\1", clean_text(text).lower())
    t = _RYZEN_THEN_RAM_RE.sub(r"\1 \2", t)
    t = _CUT_PAIR_RE.sub(lambda m: f"{m.group(1)}{'512' if m.group(2) == '51' else '256'} {m.group(3)}", t)
    for rx in _MASKS:
        t = rx.sub(lambda m: " " + "x" * max(0, m.end() - m.start() - 2) + " ", t)

    def pair(m: re.Match[str]) -> str:
        ram, disk = int(m.group(1)), int(m.group(2))
        if ram in _RAM_SIZES and disk in _DISK_SIZES:
            return f" {ram}gb ram {disk}gb "
        return m.group(0)

    t = _PAIR_RE.sub(pair, t)
    t = _LOOSE_PAIR_RE.sub(pair, t)
    t = _PAIR_TB_RE.sub(
        lambda m: f" {m.group(1)}gb ram {m.group(2)}tb " if int(m.group(1)) in _RAM_SIZES else m.group(0), t
    )
    return _WS_RE.sub(" ", t)


def _capacities(t: str) -> list[_Cap]:
    caps: list[_Cap] = []
    spans: list[tuple[int, int]] = []
    for m in _UNIT_CAP_RE.finditer(t):
        unit = m.group(3).lower()
        amount = float(m.group(2).replace(",", ".")) * int(m.group(1) or 1)
        if unit.startswith("t") and amount in _DISK_SIZES:
            unit = "gb"  # "SSD 512 TB"
        gb = int(amount * _GB_PER_TB) if unit.startswith("t") else int(amount)
        before, after = t[max(0, m.start() - 30):m.start()], t[m.end():m.end() + 40]
        after_ram = _AFTER_RAM_RE.match(after)
        if unit == "g" and not (after_ram or gb in (8, 12, 16, 24, 32) or gb in _DISK_SIZES):
            continue  # "4G" / "5G" is a modem
        if unit == "g" and _GENERATION_RE.match(after):
            continue  # "EliteBook 8 G1i", "HP 250 G8"
        if not 1 <= gb <= 8192:
            continue
        spans.append(m.span())
        caps.append(_Cap(gb, m.start(), True, _role(gb, before, after)))

    bare = [(m.start(1), m.group(1), m.group(2)) for m in _BARE_BEFORE_WORD_RE.finditer(t)]
    bare += [
        (m.start(2), m.group(2), m.group(1)) for m in _BARE_AFTER_WORD_RE.finditer(t)
        if not _CLAIMED_RE.search(t[:m.start()])
    ]
    for start, digits, word in bare:
        if any(s <= start < e for s, e in spans) or any(c.pos == start for c in caps):
            continue
        num = int(digits)
        is_ram = re.match(_RAM_WORD, word, re.IGNORECASE) is not None
        if num in (_RAM_SIZES if is_ram else _DISK_SIZES):
            caps.append(_Cap(num, start, False, "ram" if is_ram else _drive_role(word)))
    caps.sort(key=lambda c: c.pos)
    return caps


def _role(gb: int, before: str, after: str) -> str | None:
    """Decide what one capacity describes from its size and neighbours."""
    ram_after = _AFTER_RAM_RE.match(after)
    drive_after = _AFTER_DRIVE_RE.match(after)
    if gb >= 160:
        if drive_after:
            return _drive_role(drive_after.group(1))
        drive_before = _BEFORE_DRIVE_RE.search(before)
        return _drive_role(drive_before.group(1)) if drive_before else None
    if ram_after:
        return "ram"
    ram_before = _BEFORE_RAM_RE.search(before)
    if gb < 120 and ram_before and not _CLAIMED_RE.search(before[:ram_before.start()]):
        return "ram"
    if drive_after:
        return _drive_role(drive_after.group(1))
    drive_before = _BEFORE_DRIVE_RE.search(before)
    if drive_before and gb >= 60:
        return _drive_role(drive_before.group(1))
    return None


def _is_disk(cap: _Cap) -> bool:
    return cap.role in ("ssd", "hdd", "emmc") or (cap.role is None and cap.gb >= 120)


def _split_caps(caps: list[_Cap]) -> tuple[list[_Cap], list[_Cap]]:
    """Return (memory, disks)."""
    big_disks = [c for c in caps if _is_disk(c) and c.gb >= 120]
    disks: list[_Cap] = []
    memory: list[_Cap] = []
    for c in caps:
        if _is_disk(c):
            # "8GB SSD 256GB": the small figure is the memory, not the drive.
            # So is "16GB SSD" alone: no laptop's SSD is that small.
            small = c.gb <= 48 and c.role == "ssd" and c.gb in _RAM_SIZES
            (memory if small and (big_disks or c.gb < 32) else disks).append(c)
        elif c.gb in _RAM_SIZES:
            memory.append(c)
    return memory, disks


def normalize_ram(text: str | None) -> int | None:
    """Return RAM size in GB, or None."""
    try:
        memory, disks = _split_caps(_capacities(_prepare_capacity_text(text)))
    except Exception:  # parsing must not take down a run (PRD §18)
        return None
    stated = [c for c in memory if c.role == "ram"]
    if stated:
        explicit = [c for c in stated if c.explicit_unit]
        return (explicit or stated)[0].gb
    # An unlabelled 64/96 GB figure on its own is more likely a small disk.
    loose = [c for c in memory if c.explicit_unit and (c.gb < 64 or disks)]
    if not loose:
        return None
    if disks:
        before_disk = [c for c in loose if c.pos < disks[0].pos]
        if before_disk:
            return before_disk[-1].gb
    return loose[0].gb


def without_card_memory(text: str | None) -> str:
    """``text`` without an "8GB" right after a graphics card, which may be the
    card's memory ("RTX 4060 8GB")."""
    return _CARD_THEN_8GB_RE.sub(r"\1", clean_text(text))


#: "DDR4", "LPDDR5X", "DDR3L", "16DDR5", "16GBDDR4"; never the "GDDR6" of a graphics card.
_RAM_TYPE_RE = re.compile(r"(?:(?<![a-z])|(?<=gb))(lp[\s\-]?)?ddr[\s\-]?([2-5])(x)?(l)?(?![a-z0-9])", re.IGNORECASE)
#: A speed right after the type: "DDR4-3200", "DDR5 5600MHz", "LPDDR5X @ 7500 MT/s".
_RAM_SPEED_AFTER_RE = re.compile(r"^[\s\-@,:]*(\d{4,5})(?:\s*(?:mhz|mt\s*/\s*s))?(?![\d.,]|\s*gb)", re.IGNORECASE)
#: A speed right before it: "3200MHz DDR4".
_RAM_SPEED_BEFORE_RE = re.compile(r"(\d{4,5})\s*(?:mhz|mt\s*/\s*s)[\s,]*$", re.IGNORECASE)
#: Speeds each memory generation is sold at; anything else is another number.
_RAM_SPEED_RANGE = {2: (400, 1066), 3: (800, 2400), 4: (1600, 4800), 5: (3200, 10700)}


def normalize_ram_type(text: str | None) -> RamTypeNorm:
    """Memory type and speed as the ad states them; never raises."""
    try:
        t = clean_text(text)
        m = _RAM_TYPE_RE.search(t)
        if not m:
            return RamTypeNorm(None)
        gen = int(m.group(2))
        kind = f"{'LP' if m.group(1) else ''}DDR{gen}{'X' if m.group(3) else ''}"
        lo, hi = _RAM_SPEED_RANGE[gen]
        for found in (
            _RAM_SPEED_AFTER_RE.match(t[m.end():m.end() + 20]),
            _RAM_SPEED_BEFORE_RE.search(t[max(0, m.start() - 20):m.start()]),
        ):
            if found and lo <= int(found.group(1)) <= hi:
                return RamTypeNorm(kind, int(found.group(1)))
        return RamTypeNorm(kind)
    except Exception:
        return RamTypeNorm(None)


def ram_generation(ram_type: str | None) -> int | None:
    """4 for "DDR4" / "LPDDR4X", 5 for "DDR5" / "LPDDR5X" ..."""
    m = re.search(r"DDR(\d)", ram_type or "")
    return int(m.group(1)) if m else None


#: Drive sizes sold in laptops, in GB, HDDs and eMMC included. 1536 is 1 TB and 512 GB.
_DRIVES_SOLD = (32, 64, 80, 120, 128, 160, 180, 240, 256, 320, 480, 512, 640, 750, 960, 1024, 1152, 1280, 1536,
                2048, 3072, 4096, 4608, 6144, 8192)


def same_drive(a: float, b: float) -> bool:
    """Whether two figures are one drive's size: "1000 GB" and "1 TB", or as
    Windows shows it, "477 GB" for 512."""
    big, small = max(a, b), min(a, b)
    return small >= 0.965 * big or 0.925 <= small / big <= 0.935


def drive_sold(gb: float) -> bool:
    """Whether laptops have a drive of about this size: not 100, 1200 or 2470 GB."""
    return any(0.92 <= gb / size <= 1.08 for size in _DRIVES_SOLD)


def drives(text: str | None) -> list[tuple[int, str | None]]:
    """Each drive ``text`` gives: (GB, "ssd" / "hdd" / "emmc" when it says)."""
    try:
        return [(c.gb, c.role) for c in _split_caps(_capacities(_prepare_capacity_text(text)))[1]]
    except Exception:  # parsing must not take down a run (PRD §18)
        return []


def normalize_storage(text: str | None) -> StorageNorm:
    """Extract capacity (GB) + drive type from messy text.

    With an SSD and an HDD present the SSD is reported, flagged ``hybrid``.
    """
    try:
        return _normalize_storage_inner(text)
    except Exception:
        return StorageNorm(None, None)


def _normalize_storage_inner(text: str | None) -> StorageNorm:
    raw = clean_text(text)
    if not raw:
        return StorageNorm(None, None)
    if _NO_DRIVE_RE.search(raw):
        return StorageNorm(None, None, ["no drive included"])

    has_ssd = bool(_SSD_RE.search(raw))
    has_hdd = bool(_HDD_RE.search(raw))
    if _SSHD_RE.search(raw) or (has_ssd and has_hdd):
        stype: str | None = "hybrid"
    elif has_ssd:
        stype = "SSD"
    elif has_hdd:
        stype = "HDD"
    elif re.search(r"emmc", raw, re.IGNORECASE):
        stype = "eMMC"
    else:
        stype = None

    _, disks = _split_caps(_capacities(_prepare_capacity_text(text)))
    if not disks:
        return StorageNorm(None, stype, ["capacity not stated"])

    notes: list[str] = []
    pool = disks
    if stype == "hybrid":
        pool = [d for d in disks if d.role == "ssd"] or disks
        if len(disks) > 1:
            notes.append("dual-drive system; using the SSD for scoring")
    chosen = max(pool, key=lambda d: d.gb).gb
    if stype is None and chosen in _SSD_ONLY_SIZES:
        stype = "SSD"
        notes.append("type inferred from capacity")
    return StorageNorm(chosen, stype, notes)


# --------------------------------------------------------------------------- #
# Price parsing (PRD §6.2 "cijena po dogovoru", §17.1 "1.200 KM")
# --------------------------------------------------------------------------- #

_NEGOTIABLE_RE = re.compile(
    r"po\s+dogovoru|na\s+upit|negotiable|min\.?\s*cijena|od\s+\d", re.IGNORECASE
)
_FREE_RE = re.compile(r"\b(gratis|besplatno|poklanjam|free)\b", re.IGNORECASE)
_PRICE_NUM_RE = re.compile(
    r"(\d{1,3}(?:[.\s]\d{3})+(?!\d)|\d{1,6})(?:[.,]\d{1,2}(?!\d))?\s*(km|bam|dem|€|eur|\$)?", re.IGNORECASE
)

#: Plausible asking prices for a laptop, in the listing's own currency.
MIN_PLAUSIBLE_PRICE = 20
MAX_PLAUSIBLE_PRICE = 20000


def check_price(value: float) -> PriceNorm:
    """Range-check an already-numeric price (PRD §6.2 unrealistic prices)."""
    if value < MIN_PLAUSIBLE_PRICE:
        return PriceNorm(None, invalid_reason=f"implausibly low ({value})")
    if value > MAX_PLAUSIBLE_PRICE:
        return PriceNorm(None, invalid_reason=f"implausibly high ({value})")
    return PriceNorm(value)


def normalize_price(text: str | None) -> PriceNorm:
    """Parse a price string.

    * "1.200 KM" / "1 200KM" / "950 BAM" / "900" → numeric value.
    * "Cijena po dogovoru" / "Na upit" → (None, negotiable=True).
    * "Gratis/poklanjam" → 0.0.
    * Implausible values → None with ``invalid_reason`` set.
    """
    t = clean_text(text)
    if not t:
        return PriceNorm(None, invalid_reason="empty")
    if _FREE_RE.search(t):
        return PriceNorm(0.0)
    negotiable = bool(_NEGOTIABLE_RE.search(t))
    m = _PRICE_NUM_RE.search(t)
    if not m:
        return PriceNorm(None, negotiable=negotiable,
                         invalid_reason=None if negotiable else "no number found")
    checked = check_price(float(re.sub(r"\D", "", m.group(1))))
    return PriceNorm(checked.amount_bam, negotiable, checked.invalid_reason)


# --------------------------------------------------------------------------- #
# Condition (PRD §6.2 damage keywords, §7 condition field)
# --------------------------------------------------------------------------- #

_NOT_DAMAGED_RE = re.compile(
    r"\bneo[šs]te[ćc]en\w*|\b(?:bez|nema|nije|nikakv\w+)\s+(?:(?:ikakv\w+|nikakv\w+|vidljiv\w+|ve[ćc]ih)\s+)*"
    r"(?:o[šs]te[ćc]en\w*|kvar\w*|slomljen\w*|napuk\w*|puknut\w*|polomljen\w*)"
    r"|\bne\s+fali\b|\bni[šs]ta\s+ne\s+fali\b|\bundamaged\b|\b(?:no|not)\s+damaged?\b|\bnot\s+broken\b",
    re.IGNORECASE,
)
_DAMAGE_RE = re.compile(
    r"o[šs]te[ćc]en|napuk(?:l|nut)|\bpuknut|\bpukao\b|\brazbijen|slomljen|polomljen|\bneispravn|\bneispravan"
    r"|\bpokvaren|\bu\s+kvaru\b|\bne\s+radi\b|\bne\s+pali\b|\bne\s+puni\b|neupotrebljiv|\bfali\s+"
    r"|rezervni\s+dijelovi?|\bza\s+(?:dij?elove|djelove)\b|\bfor\s+parts\b|\bbroken\b|\bdamaged\b|\bcracked\b"
    r"|\bnot\s+working\b|\bdefekt",
    re.IGNORECASE,
)
_LIKE_NEW_RE = re.compile(r"\b(?:k[ao]o\s+(?:da\s+je\s+)?nov\w*|like\s+new|skoro\s+nov\w*|as\s+new)\b", re.IGNORECASE)
_REFURB_RE = re.compile(r"refurb|\brenovira|\bobnovljen|\breparira|\bservisirano\b|\bosve[žz]eno\b|\bsecond\s+life\b", re.IGNORECASE)
_USED_RE = re.compile(r"\bpolovn\w*|\bpolovan\b|\brabljen\w*|\bkori[šs]ten\w*|\bused\b|\bpre-?owned\b|\bsecond\s*hand\b", re.IGNORECASE)
#: "nova baterija" or "Novi Grad" says nothing about the laptop.
_NEW_RE = re.compile(
    r"\b(?:nov(?:o|a|i)?|new)\b(?!\s+(?:bater|ekran|displ|punja|tastatur|ssd|hdd|disk|ram\b|matic|hlad|windows|grad|sarajev|travnik|pazar|sad\b|york))"
    r"|\bne(?:otpakov|otpak|raspak|kori[šs]ten|no[šs]en)\w*|\bzapakovan\w*|\bsealed\b",
    re.IGNORECASE,
)


def normalize_condition(*texts: str | None) -> tuple[Condition, bool]:
    """Return (condition, damage_flagged).

    Damage keywords win over everything (PRD §6.2: exclude-damaged profiles
    must catch "kao nov, ali oštećen ekran").
    """
    joined = " ".join(filter(None, (clean_text(x) for x in texts)))
    if not joined:
        return "unknown", False
    joined = _NOT_DAMAGED_RE.sub(" ", joined)
    if _DAMAGE_RE.search(joined):
        return "damaged", True
    if _REFURB_RE.search(joined):
        return "refurbished", False
    if _LIKE_NEW_RE.search(joined) or _USED_RE.search(joined):
        return "used", False
    if _NEW_RE.search(joined):
        return "new", False
    return "unknown", False


# --------------------------------------------------------------------------- #
# OS / screen / battery
# --------------------------------------------------------------------------- #

_OS_RES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bbez\s+(?:os|windows|operativnog)|\bno\s+os\b", re.IGNORECASE), "none"),
    (re.compile(r"\bwin(?:dows)?\s*-?(11|10|8\.1|8|7|xp|vista)?(?![a-z0-9])", re.IGNORECASE), "Windows"),
    (re.compile(r"\b(linux\s+mint|linux|ubuntu|fedora|debian)\b", re.IGNORECASE), "Linux"),
    (re.compile(r"\bmac\s*os\b|\bsequoia\b|\bsonoma\b|\bventura\b|\bmacbook\b", re.IGNORECASE), "macOS"),
    (re.compile(r"\bchrome\s*os\b|\bchromebook\b", re.IGNORECASE), "ChromeOS"),
    (re.compile(r"\b(?:free\s*)?dos\b", re.IGNORECASE), "DOS"),
]


def normalize_os(text: str | None) -> str | None:
    t = clean_text(text)
    for rx, canon in _OS_RES:
        m = rx.search(t)
        if m is None:
            continue
        if canon == "Windows":
            return f"Windows {m.group(1)}" if m.group(1) else "Windows"
        if canon == "Linux":
            return "Linux" if "linux" in m.group(1).lower() else m.group(1).title()
        return canon
    return None


_SCREEN_RES = (
    re.compile(r"(?<![\d.,])(\d{2}(?:[.,]\d{1,2})?)\s*(?:\"|''|-?\s?in(?:ch\w*|[cč]\w{0,2})\b)", re.IGNORECASE),
    re.compile(r"(?<![\w.,])(10[.,]1|11[.,]6|12[.,][345]|13[.,][0-6]|14[.,][0-5]|15[.,][0-6]|16[.,][0-2]|17[.,]3|18[.,]4)(?![\d.,])(?!\s*(?:gb|tb|ghz|kg|km|cm))", re.IGNORECASE),
    re.compile(r"(?<![\w.,])(1[1-8])\s+(?:full\s*hd|fhd|qhd|uhd|wuxga|wqxga|2[.,]?[58]?k|4k|oled|ips|touch)\b", re.IGNORECASE),
)


def normalize_screen_inches(text: str | None) -> float | None:
    t = clean_text(text)
    for rx in _SCREEN_RES:
        for m in rx.finditer(t):
            val = float(m.group(1).replace(",", "."))
            if 10.0 <= val <= 20.0:
                return val
    return None


# --------------------------------------------------------------------------- #
# Screen quality and battery capacity: what the ad or the maker's specs say
# --------------------------------------------------------------------------- #

#: "1920 x 1080", "2560×1600": a sane laptop screen, not "Latitude 7410 x360".
_PIXELS_RE = re.compile(r"(?<![\d.,])(\d{4})\s?[x×*]\s?(\d{3,4})(?!\d|[.,]\d)")
#: Resolution names, most specific first.
_RESOLUTION_NAMES: tuple[tuple[re.Pattern[str], tuple[int, int]], ...] = tuple(
    (re.compile(r"(?<![a-z0-9.,])(?:" + rx + r")(?![a-z0-9])", re.IGNORECASE), size)
    for rx, size in (
        (r"4k\+?|uhd\+?|2160p|wquxga", (3840, 2160)),
        (r"3[.,]2k", (3200, 2000)),
        (r"3k|2[.,]8k", (2880, 1800)),
        (r"2[.,]5k|wqxga|qhd\+", (2560, 1600)),
        (r"2k|w?qhd|1440p", (2560, 1440)),
        (r"wuxga|fhd\+|full[\s\-]?hd\+", (1920, 1200)),
        (r"fhd|full[\s\-]?hd|1080p", (1920, 1080)),
        (r"hd\+|1600\s?x\s?900", (1600, 900)),
        # A bare "HD" only as a panel's name (HP's "HD SVA"): else it is "HD Graphics".
        (r"hd(?=\s+(?:sva|u?wva|tn|ips|ag|bv|led)(?![a-z]))|hd[\s\-]ready", (1366, 768)),
    )
)
#: A resolution that is not the screen's: a webcam, an HDMI output, Intel's
#: "UHD Graphics", a price ("2k KM").
_NOT_THE_SCREEN_AFTER = re.compile(
    r"\s*(?:ir\s*)?(?:kamer|camera|cam\b|webcam|web\s?cam|graphics|grafi|video|izlaz|output|monitor|tv\b"
    r"|@|km\b|eur|€)",
    re.IGNORECASE,
)
_NOT_THE_SCREEN_BEFORE = re.compile(
    r"(?:kamer\w*|camera|webcam|hdmi|izlaz|output)(?:\W{1,3}\d(?:[.,]\d)?)?\W{0,3}$", re.IGNORECASE
)
_PANELS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![a-z])(?:am)?oled(?![a-z])", re.IGNORECASE), "OLED"),
    (re.compile(r"mini[\s\-]?led|retina\s+xdr|(?<![a-z])xdr(?![a-z])", re.IGNORECASE), "mini-LED"),
    (re.compile(r"(?<![a-z])(?:ips|u?wva)(?![a-z])|retina", re.IGNORECASE), "IPS"),
    (re.compile(r"(?<![a-z])va(?=[\s\-]*(?:panel|ekran|display|matric))", re.IGNORECASE), "VA"),
    # HP's SVA panels are TN-like; a bare "TN" only next to a screen word.
    (re.compile(
        r"(?<![a-z])sva(?![a-z])|(?<![a-z])tn(?=[\s\-]*(?:panel|ekran|display|matric|\d{3}\s?(?:cd|nit)))"
        r"|(?:fhd|hd|panel|ekran|display)[\s,/\-]{1,3}tn(?![a-z])",
        re.IGNORECASE,
    ), "TN"),
)
_REFRESH_RE = re.compile(r"(?<![\d.,])(\d{2,3})\s?hz(?![a-z])", re.IGNORECASE)
_PROMOTION_RE = re.compile(r"(?<![a-z])promotion(?![a-z])", re.IGNORECASE)
#: "400 nits", "300 cd/m²", HP's "300n144Hz", and HP's bare "UWVA 300" / "FHD 300 UWVA".
_NITS_RE = re.compile(
    r"(?<![\d.,])(\d{3,4})\s?(?:nits?(?![a-z])|cd/m[²2]|n(?=\d))"
    r"|(?<![a-z])(?:u?wva|sva|ips)\s+(\d{3,4})(?![\d.,])(?!\s*(?:gb|mb|hz))"
    r"|(?<![\d.,])(\d{3})\s+(?:u?wva|sva)(?![a-z])",
    re.IGNORECASE,
)
#: "100% sRGB", "sRGB 100%", "100% DCI-P3", "45% NTSC"; Icecat's bare "250 cd/m² 45%" is NTSC.
_GAMUT_RE = re.compile(
    r"(?<![\d.,])(\d{2,3})\s?%\s?(srgb|ntsc|dci[\s\-]?p3|p3|adobe)"
    r"|(srgb|ntsc|dci[\s\-]?p3|adobe\s?rgb)\s?(\d{2,3})\s?%"
    r"|cd/m[²2]\s+(\d{2,3})\s?%",
    re.IGNORECASE,
)
#: A gamut's share of DCI-P3, per percent of it.
_P3_PER_PERCENT = {"srgb": 0.74, "ntsc": 1.0, "p3": 1.0, "adobe": 0.9}
_RETINA_RE = re.compile(r"(?<![a-z])retina(?![a-z])", re.IGNORECASE)
_BATTERY_WH_RE = re.compile(r"(?<![\d.,])(\d{2,3}(?:[.,]\d{1,2})?)\s?wh(?![a-z])", re.IGNORECASE)


def normalize_screen(text: str | None) -> ScreenSpecs | None:
    """Resolution, panel, refresh rate, brightness and colour gamut; the first
    of each the text names. None when it names none of them."""
    t = clean_text(text)
    if not t:
        return None
    width, height = _screen_pixels(t)
    # The first named; at the same place, the more specific ("Retina XDR").
    panel = min(
        ((m.start(), i, name) for i, (rx, name) in enumerate(_PANELS) if (m := rx.search(t))),
        default=(0, 0, None),
    )[2]
    rates = [int(m.group(1)) for m in _REFRESH_RE.finditer(t) if 48 <= int(m.group(1)) <= 500]
    if _PROMOTION_RE.search(t):
        rates.append(120)
    nits = next(
        (n for m in _NITS_RE.finditer(t) if 200 <= (n := int(m.group(1) or m.group(2) or m.group(3))) <= 2000),
        None,
    )
    gamut = _gamut(t)
    if gamut is None and _RETINA_RE.search(t):
        gamut = 100  # Apple's Retina screens since 2016 are wide-gamut (DCI-P3)
    screen = ScreenSpecs(
        width_px=width, height_px=height, panel=panel,
        refresh_hz=max(rates) if rates else None, nits=nits, gamut_p3_pct=gamut,
    )
    return screen if screen != ScreenSpecs() else None


def _screen_pixels(t: str) -> tuple[int | None, int | None]:
    found: list[tuple[int, int, int]] = []
    for m in _PIXELS_RE.finditer(t):
        w, h = int(m.group(1)), int(m.group(2))
        if 1024 <= w <= 7680 and 600 <= h and 1.2 <= w / h <= 2.4 and _is_the_screen(t, m):
            found.append((m.start(), w, h))
    for rx, (w, h) in _RESOLUTION_NAMES:
        found.extend((m.start() + _PIXELS_WIN_WITHIN, w, h) for m in rx.finditer(t) if _is_the_screen(t, m))
    if not found:
        return None, None
    _, w, h = min(found)
    return w, h


#: How far after a resolution's name its exact pixels still win ("FHD 1920x1200").
_PIXELS_WIN_WITHIN = 20


def _is_the_screen(t: str, m: re.Match[str]) -> bool:
    return not (
        _NOT_THE_SCREEN_AFTER.match(t, m.end()) or _NOT_THE_SCREEN_BEFORE.search(t[max(0, m.start() - 25):m.start()])
    )


def _gamut(t: str) -> int | None:
    m = _GAMUT_RE.search(t)
    if m is None:
        return None
    if m.group(5):
        pct, kind = m.group(5), "ntsc"
    else:
        pct, kind = m.group(1) or m.group(4), (m.group(2) or m.group(3)).lower()
    kind = "p3" if "p3" in kind else "adobe" if "adobe" in kind else kind
    share = int(pct) * _P3_PER_PERCENT[kind]
    return round(min(share, 100.0)) if 20 <= int(pct) <= 150 else None


def normalize_battery_wh(text: str | None) -> float | None:
    """The battery's capacity in watt-hours: "56 Wh", "52,6Wh"."""
    for m in _BATTERY_WH_RE.finditer(clean_text(text)):
        wh = float(m.group(1).replace(",", "."))
        if 20 <= wh <= 120:
            return wh
    return None


_BATTERY_PCT_RE = re.compile(
    r"\bbat(?:erij\w*|eria|tery)\b[^.%]{0,40}?(\d{1,3})\s*%|(\d{1,3})\s*%\s*(?:zdravlj\w+\s+)?bat(?:erij|tery)",
    re.IGNORECASE,
)
_BATTERY_WORD_RE = re.compile(
    r"\bbaterij\w*\s+(?:je\s+)?(nova|dobra|dobro|slaba|slabo|lo[šs]a|lo[šs]e|odli[čc]na|odli[čc]no)\b"
    r"|\b(nova|dobra|slaba|lo[šs]a|odli[čc]na)\s+baterij",
    re.IGNORECASE,
)


def normalize_battery(text: str | None) -> str | None:
    t = clean_text(text)
    m = _BATTERY_PCT_RE.search(t)
    if m:
        pct = int(m.group(1) or m.group(2))
        if 0 <= pct <= 100:
            return f"{pct}%"
    m = _BATTERY_WORD_RE.search(t)
    if m:
        return (m.group(1) or m.group(2)).lower()
    return None


# --------------------------------------------------------------------------- #
# Posted date/time text (PRD §6.1; Bosnian phrasing)
# --------------------------------------------------------------------------- #

_UTC = timezone.utc
try:
    _LOCAL_TZ: timezone | ZoneInfo = ZoneInfo("Europe/Sarajevo")
except ZoneInfoNotFoundError:  # no tz database on this machine
    _LOCAL_TZ = timezone(timedelta(hours=1))

_AGO_RE = re.compile(
    r"\bprije\s+(?:(\d+)\s*)?(sekund|min|sat|h\b|dan|sedmic|nedjelj|tjed|mjesec|godin)"
    r"|\b(\d+)\s*(second|minute|hour|day|week|month|year)s?\s+ago\b",
    re.IGNORECASE,
)
_UNIT_SECONDS = {
    "sekund": 1, "second": 1, "min": 60, "minute": 60, "sat": 3600, "h": 3600, "hour": 3600,
    "dan": 86400, "day": 86400, "sedmic": 7 * 86400, "nedjelj": 7 * 86400, "tjed": 7 * 86400,
    "week": 7 * 86400, "mjesec": 30 * 86400, "month": 30 * 86400, "godin": 365 * 86400, "year": 365 * 86400,
}
_DMY_RE = re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4}|\d{2})\b")
_YMD_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_HHMM_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def parse_posted_datetime(text: str | None, *, now: datetime | None = None) -> datetime | None:
    """Best-effort conversion of listing date text to a tz-aware UTC datetime.

    Returns None when unparseable — callers then fall back to first_seen_at.
    Never returns a time in the future (clock skew guard).
    """
    t = clean_text(text)
    if not t:
        return None
    now = now or datetime.now(_UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_UTC)

    try:
        iso = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        pass
    else:
        return min(iso if iso.tzinfo else iso.replace(tzinfo=_UTC), now)

    hhmm = _HHMM_RE.search(t)
    clock = (int(hhmm.group(1)), int(hhmm.group(2))) if hhmm else None

    for rx, order in ((_YMD_RE, "ymd"), (_DMY_RE, "dmy")):
        m = rx.search(t)
        if m:
            a, b, c = (int(g) for g in m.groups())
            y, mo, d = (a, b, c) if order == "ymd" else (c if c > 99 else 2000 + c, b, a)
            try:
                local = datetime(y, mo, d, *(clock or (0, 0)), tzinfo=_LOCAL_TZ)
            except ValueError:
                continue
            return min(local.astimezone(_UTC), now)

    m = _AGO_RE.search(t)
    if m:
        count = int(m.group(1) or m.group(3) or 1)
        unit = (m.group(2) or m.group(4)).lower()
        return now - timedelta(seconds=count * _UNIT_SECONDS[unit])

    for rx, days in ((r"\b(?:danas|today)\b", 0), (r"\b(?:ju[čc]er|ju[čc]e|yesterday)\b", 1)):
        if re.search(rx, t, re.IGNORECASE):
            if clock is None:
                return now - timedelta(days=days)
            local = (now.astimezone(_LOCAL_TZ) - timedelta(days=days)).replace(
                hour=clock[0], minute=clock[1], second=0, microsecond=0
            )
            return min(local.astimezone(_UTC), now)

    if re.search(r"\b(?:sada|upravo|now)\b", t, re.IGNORECASE):
        return now
    if re.search(r"\b(?:maloprije|a\s*little\s+while\s+ago)\b", t, re.IGNORECASE):
        return now - timedelta(minutes=15)
    return None


__all__ = [
    "CpuNorm",
    "GENERIC_IGPU_NAMES",
    "GpuNorm",
    "PriceNorm",
    "RamTypeNorm",
    "StorageNorm",
    "check_price",
    "clean_text",
    "cpu_is_apple_silicon",
    "integrated_gpu",
    "ram_generation",
    "normalize_battery",
    "normalize_condition",
    "normalize_cpu",
    "normalize_gpu",
    "normalize_os",
    "normalize_price",
    "normalize_ram",
    "normalize_ram_type",
    "normalize_screen_inches",
    "normalize_storage",
    "parse_posted_datetime",
]
