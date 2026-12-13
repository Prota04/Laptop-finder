"""Offline internal benchmark table (PRD §6.6 fallback tier 3, §21.5).

Hardcoded baseline scores for hardware commonly seen on olx.ba laptop listings.
Used ONLY when NanoReview data is unavailable: no cache entry, network error,
rate limit, or blocked host. Scores are on our internal 0-100 performance scale
(roughly "relative multi-core / graphics rank vs. the mobile fleet circa 2020-
2024"), curated from public NanoReview-style rankings. They are approximations
by design — every result sourced here is flagged ``source="internal_benchmark"``
so the Scoring Engine can lower deal confidence accordingly (PRD §6.6, §12).

Two lookup layers per kind (cpu/gpu):

  * ``*_EXACT_SCORES`` — known model numbers; high-quality approximation.
  * an estimate from the family, generation and power class ("core i5", 11th
    gen, H-series …), so unseen-but-recognizable chips still get a sane figure.
    An old i7 must come out below a newer i5 (PRD §3.2, §10).

The table intentionally contains NO network code and NO scoring logic — it is
pure data plus two pure lookup functions, keeping it trivially testable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "HardwareKind",
    "FallbackMatch",
    "CPU_EXACT_SCORES",
    "GPU_EXACT_SCORES",
    "lookup_internal_score",
]

HardwareKind = Literal["cpu", "gpu"]


@dataclass(frozen=True)
class FallbackMatch:
    """A hit in the offline table."""

    score: float                 # internal 0-100 performance scale
    matched_key: str             # key that produced the score (audit trail)
    tier: Literal["exact", "family"]


# --------------------------------------------------------------------------- #
# CPU exact scores (mobile/laptop parts typical for OLX.ba, 0-100)
# --------------------------------------------------------------------------- #
CPU_EXACT_SCORES: dict[str, float] = {
    # --- Intel 8th gen (the classic OLX "i5 8250U" workhorse) ---
    "i3-8145u": 24.0,
    "i5-8250u": 34.0,
    "i5-8265u": 35.0,
    "i7-8550u": 40.0,
    "i7-8565u": 41.0,
    "i7-8750h": 50.0,
    # --- Intel 10th gen ---
    "i3-1005g1": 26.0,
    "i5-10210u": 38.0,
    "i5-1035g1": 37.0,
    "i5-1035g4": 40.0,
    "i7-10510u": 44.0,
    "i7-1065g7": 46.0,
    "i7-10750h": 55.0,
    "i9-10885h": 62.0,
    # --- Intel 11th gen (Tiger Lake) ---
    "i3-1115g4": 30.0,
    "i5-1135g7": 44.0,
    "i5-11400h": 55.0,
    "i7-1165g7": 50.0,
    "i7-11800h": 63.0,
    "i9-11900h": 68.0,
    # --- Intel 12th gen (Alder Lake) ---
    "i3-1215u": 38.0,
    "i5-1235u": 52.0,
    "i5-1240p": 60.0,
    "i5-12450h": 60.0,
    "i5-12500h": 64.0,
    "i7-1255u": 56.0,
    "i7-12650h": 68.0,
    "i7-12700h": 75.0,
    "i9-12900h": 82.0,
    # --- Intel 13th gen ---
    "i5-1335u": 56.0,
    "i5-13420h": 64.0,
    "i5-13500h": 70.0,
    "i7-1355u": 60.0,
    "i7-13620h": 72.0,
    "i7-13700h": 80.0,
    "i9-13900h": 90.0,
    # --- AMD Ryzen 2000-3000 (very common used market) ---
    "ryzen-3-3200u": 22.0,
    "ryzen-5-3500u": 28.0,
    "ryzen-5-3550u": 29.0,
    "ryzen-7-3700u": 33.0,
    "ryzen-5-4500u": 40.0,
    "ryzen-5-4600h": 48.0,
    "ryzen-7-4700u": 46.0,
    "ryzen-7-4800h": 58.0,
    # --- AMD Ryzen 5000 ---
    "ryzen-3-5300u": 32.0,
    "ryzen-5-5500u": 44.0,
    "ryzen-5-5560u": 46.0,
    "ryzen-5-5600h": 55.0,
    "ryzen-5-5625u": 45.0,
    "ryzen-7-5700u": 52.0,
    "ryzen-7-5800h": 62.0,
    "ryzen-7-5825u": 54.0,
    "ryzen-9-5900hx": 72.0,
    # --- AMD Ryzen 6000/7000 ---
    "ryzen-3-7320u": 28.0,
    "ryzen-5-7520u": 34.0,
    "ryzen-5-7535hs": 58.0,
    "ryzen-5-6600h": 58.0,
    "ryzen-7-6800h": 66.0,
    "ryzen-7-6800u": 62.0,
    "ryzen-5-7530u": 52.0,
    "ryzen-5-7540u": 56.0,
    "ryzen-7-7730u": 58.0,
    "ryzen-7-7735hs": 64.0,
    "ryzen-9-7940hs": 84.0,
    # --- Apple silicon (M-series) ---
    "m1": 66.0,
    "m1-pro": 76.0,
    "m1-max": 80.0,
    "m2": 78.0,
    "m2-pro": 84.0,
    "m2-max": 88.0,
    "m3": 84.0,
    "m3-pro": 88.0,
    "m3-max": 94.0,
    "m4": 92.0,
    "m4-pro": 97.0,
    "m4-max": 100.0,
    # --- Low-power Intel ---
    "n95": 18.0,
    "n97": 19.0,
    "n100": 20.0,
    "n150": 22.0,
    "n200": 22.0,
    "n305": 34.0,
}

# --------------------------------------------------------------------------- #
# GPU exact scores (0-100 relative gaming/graphics performance)
# Integrated parts sit low by design — never misclassify them as dedicated.
# --------------------------------------------------------------------------- #
GPU_EXACT_SCORES: dict[str, float] = {
    # --- Intel integrated ---
    "hd": 4.0,
    "hd-3000": 1.5,
    "hd-4000": 2.5,
    "hd-4400": 3.0,
    "hd-4600": 3.5,
    "hd-5500": 4.0,
    "hd-5600": 4.5,
    "hd-520": 5.0,
    "hd-530": 5.0,
    "hd-620": 5.0,
    "hd-630": 6.0,
    "uhd": 5.0,
    "uhd-600": 3.0,
    "uhd-605": 4.0,
    "uhd-620": 5.0,
    "uhd-630": 6.0,
    "iris": 8.0,
    "iris-plus": 9.0,
    "iris-pro": 9.0,
    "iris-xe": 14.0,
    "intel-graphics": 18.0,      # Core Ultra U/HX: 4 Xe cores
    "arc": 28.0,
    "arc-130t": 30.0,
    "arc-130v": 30.0,
    "arc-140v": 33.0,
    "arc-140t": 33.0,
    # --- AMD integrated ---
    "radeon-graphics": 12.0,
    "vega": 11.0,
    "vega-3": 7.0,
    "vega-6": 10.0,
    "vega-7": 11.0,
    "vega-8": 12.0,
    "vega-10": 14.0,
    "vega-11": 14.0,
    "radeon-610m": 9.0,
    "radeon-820m": 13.0,
    "radeon-660m": 20.0,
    "radeon-680m": 26.0,
    "radeon-740m": 19.0,
    "radeon-760m": 28.0,
    "radeon-780m": 32.0,
    "radeon-840m": 25.0,
    "radeon-860m": 31.0,
    "radeon-880m": 36.0,
    "radeon-890m": 40.0,
    # --- Apple silicon (integrated; base chips per their usual core count) ---
    "apple-m1": 26.0,
    "apple-m1-pro": 45.0,
    "apple-m1-max": 60.0,
    "apple-m2": 32.0,
    "apple-m2-pro": 52.0,
    "apple-m2-max": 66.0,
    "apple-m3": 38.0,
    "apple-m3-pro": 52.0,
    "apple-m3-max": 74.0,
    "apple-m4": 42.0,
    "apple-m4-pro": 60.0,
    "apple-m4-max": 80.0,
    "apple-m5": 48.0,
    "apple-m5-pro": 68.0,
    "apple-m5-max": 86.0,
    # --- Intel Arc (dedicated) ---
    "arc-a350m": 34.0,
    "arc-a370m": 38.0,
    "arc-a550m": 48.0,
    "arc-a730m": 58.0,
    "arc-a770m": 66.0,
    # --- NVIDIA MX / GeForce M (dedicated) ---
    "mx110": 10.0,
    "mx130": 11.0,
    "mx150": 17.0,
    "mx230": 14.0,
    "mx250": 18.0,
    "mx330": 19.0,
    "mx350": 20.0,
    "mx450": 26.0,
    "mx550": 30.0,
    "mx570": 34.0,
    "gtx-950m": 14.0,
    "gtx-960m": 18.0,
    "gtx-965m": 24.0,
    "gtx-970m": 32.0,
    "gtx-980m": 40.0,
    # --- NVIDIA GTX (dedicated) ---
    "gtx-1050": 22.0,
    "gtx-1050-ti": 27.0,
    "gtx-1060": 42.0,
    "gtx-1070": 52.0,
    "gtx-1080": 60.0,
    "gtx-1650": 38.0,
    "gtx-1650-ti": 41.0,
    "gtx-1660-ti": 55.0,
    # --- NVIDIA RTX 20 (dedicated) ---
    "rtx-2050": 40.0,
    "rtx-2060": 58.0,
    "rtx-2070": 66.0,
    "rtx-2080": 74.0,
    # --- NVIDIA RTX 30 (dedicated) ---
    "rtx-3050": 45.0,
    "rtx-3050-ti": 52.0,
    "rtx-3060": 64.0,
    "rtx-3070": 74.0,
    "rtx-3070-ti": 79.0,
    "rtx-3080": 84.0,
    "rtx-3080-ti": 89.0,
    # --- NVIDIA RTX 40 (dedicated) ---
    "rtx-4050": 55.0,
    "rtx-4060": 68.0,
    "rtx-4070": 78.0,
    "rtx-4080": 88.0,
    "rtx-4090": 96.0,
    # --- NVIDIA RTX 50 (dedicated) ---
    "rtx-5050": 62.0,
    "rtx-5060": 74.0,
    "rtx-5070": 82.0,
    "rtx-5070-ti": 90.0,
    "rtx-5080": 95.0,
    "rtx-5090": 100.0,
    # --- NVIDIA workstation (dedicated) ---
    "rtx-a500": 38.0,
    "rtx-a1000": 45.0,
    "rtx-a2000": 52.0,
    "rtx-a3000": 62.0,
    "rtx-a4000": 72.0,
    "rtx-a5000": 80.0,
    "rtx-a5500": 84.0,
    "rtx-500-ada": 45.0,
    "rtx-1000-ada": 52.0,
    "rtx-2000-ada": 62.0,
    "rtx-3000-ada": 68.0,
    "rtx-3500-ada": 76.0,
    "rtx-4000-ada": 84.0,
    "rtx-5000-ada": 92.0,
    "quadro-rtx-3000": 56.0,
    "quadro-rtx-4000": 64.0,
    "quadro-rtx-5000": 72.0,
    "t500": 22.0,
    "t550": 26.0,
    "t600": 30.0,
    "t1000": 36.0,
    "t1200": 40.0,
    "t2000": 40.0,
    "quadro-p500": 15.0,
    "quadro-p520": 17.0,
    "quadro-p600": 21.0,
    "quadro-p620": 23.0,
    "quadro-p1000": 28.0,
    "quadro-p2000": 34.0,
    "quadro-p3200": 45.0,
    # --- AMD Radeon RX (dedicated) ---
    "rx-550": 14.0,
    "rx-560": 20.0,
    "rx-5300m": 28.0,
    "rx-5500m": 36.0,
    "rx-5600m": 48.0,
    "rx-6500m": 44.0,
    "rx-6600m": 60.0,
    "rx-6700m": 68.0,
    "rx-6800m": 76.0,
    "rx-7600s": 62.0,
    "rx-7700s": 74.0,
}


# --------------------------------------------------------------------------- #
# Estimates for models missing from the tables
# --------------------------------------------------------------------------- #

#: A mid-range low-power part of each generation; other tiers are scaled from it.
_INTEL_I5_U_BY_GEN = {1: 6.0, 2: 9.0, 3: 11.0, 4: 14.0, 5: 16.0, 6: 19.0, 7: 21.0, 8: 34.0,
                      9: 36.0, 10: 38.0, 11: 44.0, 12: 52.0, 13: 56.0, 14: 58.0}
_INTEL_TIER = {"3": 0.72, "5": 1.0, "7": 1.15, "9": 1.3}
_RYZEN_5_U_BY_SERIES = {1: 20.0, 2: 22.0, 3: 28.0, 4: 42.0, 5: 45.0, 6: 49.0, 7: 52.0, 8: 60.0, 9: 66.0}
_RYZEN_TIER = {"3": 0.72, "5": 1.0, "7": 1.18, "9": 1.4}
#: Generation assumed when the ad names only the family ("Intel Core i5").
_ASSUMED_INTEL_GEN = 8
_ASSUMED_RYZEN_SERIES = 4
_ULTRA = {"5": 62.0, "7": 70.0, "9": 84.0}
_CORE_SERIES = {"3": 45.0, "5": 56.0, "7": 60.0, "9": 66.0}

_CPU_WORDS: tuple[tuple[str, float], ...] = (
    (r"core 2 (?:duo|quad)", 4.0),
    (r"atom", 4.0),
    (r"celeron n5", 11.0),
    (r"celeron", 8.0),
    (r"pentium (?:silver )?n[56]", 13.0),
    (r"pentium", 10.0),
    (r"athlon gold", 18.0),
    (r"athlon", 15.0),
    (r"xeon w", 55.0),
    (r"xeon", 30.0),
    (r"amd a(?:4|6)\b", 6.0),
    (r"amd a(?:8|9|10|12)\b", 9.0),
    (r"amd e[12]\b", 4.0),
    (r"snapdragon x", 70.0),
    (r"snapdragon", 20.0),
)


def _power_factor(suffix: str) -> float:
    """H-class chips draw (and deliver) more than the U-class baseline."""
    s = suffix.lower()
    if s.startswith("hx"):
        return 1.35
    if s.startswith("h"):
        return 1.2
    if s.startswith("p"):
        return 1.12
    if s.startswith("y"):
        return 0.75
    return 1.0


def _intel_generation(num: str) -> int | None:
    if len(num) == 3:
        return 1
    if len(num) == 5 or num[:2] in ("10", "11", "12", "13", "14"):
        return int(num[:2])
    return int(num[0])


def _cpu_key(low: str) -> str | None:
    """Table key of a CPU name, e.g. "intel core i5-8250u" -> "i5-8250u"."""
    m = re.search(r"\bi([3579])[\s-]?(\d{3,5}[a-z0-9]*)\b", low)
    if m:
        return f"i{m.group(1)}-{m.group(2)}"
    m = re.search(r"\bryzen[\s-]([3579])[\s-](?:pro[\s-])?(\d{4}[a-z0-9]*)\b", low)
    if m:
        return f"ryzen-{m.group(1)}-{m.group(2)}"
    m = re.search(r"\bm([1-5])(?:[\s-](pro|max|ultra))?\b", low)
    if m:
        return f"m{m.group(1)}" + (f"-{m.group(2)}" if m.group(2) else "")
    m = re.search(r"\bintel (?:processor )?(n\d{2,3})\b", low)
    return m.group(1) if m else None


def _estimate_cpu(low: str) -> tuple[float, str] | None:
    m = re.search(r"\bcore ultra ([579])(?: (\d)\d{2}([a-z]*))?", low)
    if m:
        score = _ULTRA[m.group(1)]
        if m.group(2):
            score *= 1.0 + 0.08 * (int(m.group(2)) - 1)
            score *= {"u": 0.88, "v": 0.92, "hx": 1.15}.get(m.group(3), 1.0)
        return score, f"core ultra {m.group(1)}"
    m = re.search(r"\bcore i([3579])(?:[\s-](\d{3,5})([a-z]*)\w*| (\d{1,2})(?:st|nd|rd|th) gen)?", low)
    if m:
        num, suffix, stated = m.group(2), m.group(3) or "", m.group(4)
        gen = _intel_generation(num) if num else int(stated) if stated else _ASSUMED_INTEL_GEN
        base = _INTEL_I5_U_BY_GEN[max(1, min(gen or _ASSUMED_INTEL_GEN, 14))]
        return base * _INTEL_TIER[m.group(1)] * _power_factor(suffix), f"core i{m.group(1)} gen {gen}"
    m = re.search(r"\bcore ([3579]) (\d)\d{2}([a-z]*)", low)
    if m:
        return _CORE_SERIES[m.group(1)] * _power_factor(m.group(3)), f"core {m.group(1)}"
    m = re.search(r"\bintel core ([357])$", low)
    if m:  # no model number: assume the common low-power U part
        return _CORE_SERIES[m.group(1)] * _power_factor("u"), f"core {m.group(1)}"
    m = re.search(r"\bryzen ai(?: max)?(?: ([579]))?", low)
    if m:
        return _ULTRA[m.group(1) or "7"] + 2.0, "ryzen ai"
    m = re.search(r"\bryzen(?: ([3579]))?(?: (\d)(\d{2,3})([a-z]*))?", low)
    if m:
        tier = m.group(1) or "5"
        series = int(m.group(2)) if m.group(2) else _ASSUMED_RYZEN_SERIES
        if m.group(3) and len(m.group(3)) == 2:  # "Ryzen 7 250": 2025 names for the 8000 series
            series = 8
        base = _RYZEN_5_U_BY_SERIES[max(1, min(series, 9))]
        return base * _RYZEN_TIER[tier] * _power_factor(m.group(4) or ""), f"ryzen {tier} series {series}"
    for pattern, score in _CPU_WORDS:
        if re.search(rf"\b{pattern}", low):
            return score, pattern
    return None


def _gpu_key(low: str) -> str | None:
    """Table key of a GPU name, e.g. "nvidia geforce rtx 3050 ti laptop" -> "rtx-3050-ti"."""
    patterns: tuple[tuple[str, str], ...] = (
        (r"\bapple m([1-5])(?:[\s-](pro|max|ultra))? gpu\b", "apple-m{0}-{1}"),
        (r"^intel graphics$", "intel-graphics"),
        (r"\brtx[\s-]?a(\d{3,4})\b", "rtx-a{0}"),
        (r"\brtx[\s-]?(\d{3,4})[\s-]ada\b", "rtx-{0}-ada"),
        (r"\bquadro rtx[\s-]?(\d{4})\b", "quadro-rtx-{0}"),
        (r"\b(rtx|gtx)[\s-]?(\d{3,4})(m)?(?:[\s-]?(ti|super))?\b", "{0}-{1}{2}-{3}"),
        (r"\bmx[\s-]?(\d{3})\b", "mx{0}"),
        (r"\b(?:quadro|nvidia) t(\d{3,4})\b", "t{0}"),
        (r"\bquadro p(\d{3,4})\b", "quadro-p{0}"),
        (r"\brx[\s-]?(\d{3,4})([ms]?)", "rx-{0}{1}"),
        (r"\barc[\s-](?:graphics[\s-])?([ab]\d{3}m|1\d{2}[vt])\b", "arc-{0}"),
        (r"\barc\b", "arc"),
        (r"\biris[\s-](xe|plus|pro)\b", "iris-{0}"),
        (r"\biris\b", "iris"),
        (r"\b(uhd|hd)(?:[\s-]graphics)?(?:[\s-](\d{3,4}))?\b", "{0}-{1}"),
        (r"\bvega(?:[\s-](\d{1,2}))?\b", "vega-{0}"),
        (r"\bradeon (\d{3}m)\b", "radeon-{0}"),
        (r"\bradeon graphics\b", "radeon-graphics"),
    )
    for pattern, template in patterns:
        m = re.search(pattern, low)
        if m:
            key = template.format(*((g or "") for g in m.groups()))
            return re.sub(r"-+$", "", key).replace("--", "-")
    return None


def _estimate_gpu(low: str) -> tuple[float, str] | None:
    m = re.search(r"\brtx[\s-]?(\d)0([5-9])0(?:[\s-]?(ti|super))?", low)
    if m:
        tier = {"5": 40.0, "6": 56.0, "7": 66.0, "8": 74.0, "9": 80.0}[m.group(2)]
        gen = 1.0 + 0.1 * (int(m.group(1)) - 2)
        return tier * gen + (5.0 if m.group(3) else 0.0), "rtx"
    if re.search(r"\bgtx[\s-]?16", low):
        return 42.0, "gtx 16"
    if re.search(r"\bgtx[\s-]?10", low):
        return 34.0, "gtx 10"
    if re.search(r"\bgtx[\s-]?[89]\d{2}", low):
        return 20.0, "gtx m"
    m = re.search(r"\brx[\s-]?([4-9])(\d{2,3})", low)
    if m:
        if len(m.group(2)) == 2:
            return 18.0, "rx 400/500"
        tier = {"3": 32.0, "4": 34.0, "5": 42.0, "6": 58.0, "7": 68.0, "8": 76.0, "9": 86.0}.get(m.group(2)[0], 45.0)
        return tier, "rx"
    for pattern, score in (
        (r"\brtx", 55.0),
        (r"\bquadro (?:rtx)", 60.0),
        (r"\bquadro", 20.0),
        (r"\bnvidia t\d", 30.0),
        (r"\btesla", 40.0),
        (r"\bgeforce (?:gt )?\d{3}mx?", 9.0),
        (r"\bgeforce mx", 18.0),
        (r"\bradeon pro", 22.0),
        (r"\bradeon r\d m\d", 8.0),
        (r"\bradeon (?:5[2-5]\d|6[23]\d)", 10.0),
        (r"\bradeon hd", 6.0),
        (r"\bradeon r\d", 6.0),
        (r"\barc [ab]\d", 45.0),
        (r"\barc", 28.0),
        (r"\biris", 9.0),
        (r"\bu?hd\b", 5.0),
        (r"\bvega", 11.0),
        (r"\bradeon", 12.0),
    ):
        if re.search(pattern, low):
            return score, pattern
    return None


def lookup_internal_score(kind: HardwareKind, name: str | None) -> FallbackMatch | None:
    """Look up an approximate 0-100 score for ``name`` in the offline table.

    Tier "exact": the model is listed. Tier "family": estimated from its family,
    generation and power class. Returns ``None`` when the name is not
    recognized — the caller must then flag ``confidence="unavailable"`` (PRD
    §6.6). Never raises.
    """
    if not name or not name.strip():
        return None
    low = re.sub(r"\s+", " ", re.sub(r"[()\u00ae\u2122]", " ", name.lower())).strip()

    exact = CPU_EXACT_SCORES if kind == "cpu" else GPU_EXACT_SCORES
    key = _cpu_key(low) if kind == "cpu" else _gpu_key(low)
    if key is not None and key in exact:
        return FallbackMatch(score=exact[key], matched_key=key, tier="exact")

    estimate = _estimate_cpu(low) if kind == "cpu" else _estimate_gpu(low)
    if estimate is None:
        return None
    score, matched = estimate
    return FallbackMatch(score=round(max(0.0, min(score, 100.0)), 1), matched_key=matched, tier="family")
