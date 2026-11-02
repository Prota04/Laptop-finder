"""Offline internal benchmark table (PRD §6.6 fallback tier 3, §21.5).

Hardcoded baseline scores for hardware commonly seen on olx.ba laptop listings.
Used ONLY when NanoReview data is unavailable: no cache entry, network error,
rate limit, or blocked host. Scores are on our internal 0-100 performance scale
(roughly "relative multi-core / graphics rank vs. the mobile fleet circa 2020-
2024"), curated from public NanoReview-style rankings. They are approximations
by design — every result sourced here is flagged ``source="internal_benchmark"``
so the Scoring Engine can lower deal confidence accordingly (PRD §6.6, §12).

Two lookup layers per kind (cpu/gpu):

  * ``EXACT_SCORES``   — known model numbers; high-quality approximation.
  * ``FAMILY_BASELINES`` — family/series-level fallback (e.g. "core i5",
    "ryzen 5", "rtx 30") with a generation modifier, so unseen-but-recognizable
    chips still get a sane estimate instead of nothing.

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
    "CPU_FAMILY_BASELINES",
    "GPU_FAMILY_BASELINES",
    "lookup_internal_score",
]

HardwareKind = Literal["cpu", "gpu"]


@dataclass(frozen=True)
class FallbackMatch:
    """A hit in the offline table."""

    score: float                 # internal 0-100 performance scale
    matched_key: str             # key that produced the score (audit trail)
    tier: Literal["exact", "family"]


def _key(name: str) -> str:
    """Aggressive lookup key: lowercase, alphanumerics only.

    "NVIDIA GeForce RTX 3050 Laptop" -> "nvidiageforcertx3050laptop"
    "i5-8250U"                       -> "i58250u"
    """
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _model_key(name: str) -> str:
    """Vendor-stripped alphanumeric key — the canonical form for exact lookups.

    "Intel Core i5-8250U"            -> "corei58250u" (family preserved!)
    "NVIDIA GeForce RTX 3050 Laptop" -> "rtx3050laptop"
    """
    stripped = re.sub(
        r"\b(intel|nvidia|geforce|amd)\b", " ", name.lower()
    )
    # For discrete-GPU style names ("Radeon RX 6600M", "RTX 3050"), drop the
    # family word so the compact key is model-only ("rx6600m", "rtx3050").
    if re.search(r"\b(rtx|gtx|mx\d|rx\s*\d)", stripped):
        stripped = re.sub(r"\b(radeon|ryzen)\b", " ", stripped)
    return re.sub(r"[^a-z0-9]", "", stripped)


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
    "m2": 78.0,
    "apple-m1": 66.0,
    "apple-m2": 78.0,
}

# --------------------------------------------------------------------------- #
# GPU exact scores (0-100 relative gaming/graphics performance)
# Integrated parts sit low by design — never misclassify them as dedicated.
# --------------------------------------------------------------------------- #
GPU_EXACT_SCORES: dict[str, float] = {
    # --- Intel integrated ---
    "hd-graphics-620": 5.0,
    "uhd-graphics": 4.0,
    "uhd-graphics-600": 4.0,
    "uhd-graphics-620": 5.0,
    "intel-uhd": 4.0,
    "intel-uhd-620": 5.0,
    "intel-uhd-630": 6.0,
    "iris-plus": 9.0,
    "iris-xe": 14.0,
    "intel-iris-xe": 14.0,
    "arc": 30.0,
    "intel-arc": 30.0,
    # --- AMD integrated ---
    "radeon-vega-8": 12.0,
    "radeon-vega-10": 14.0,
    "amd-radeon-graphics": 12.0,
    "radeon-graphics": 12.0,
    "radeon-610m": 16.0,
    "radeon-660m": 20.0,
    "radeon-680m": 26.0,
    "radeon-760m": 28.0,
    "radeon-780m": 32.0,
    # --- NVIDIA GTX (dedicated) ---
    "gtx-1050": 22.0,
    "gtx-1050-ti": 27.0,
    "mx250": 18.0,
    "mx350": 20.0,
    "mx450": 26.0,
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
    "rtx-3080": 84.0,
    # --- NVIDIA RTX 40 (dedicated) ---
    "rtx-4050": 55.0,
    "rtx-4060": 68.0,
    "rtx-4070": 78.0,
    "rtx-4080": 88.0,
    "rtx-4090": 96.0,
    # --- AMD Radeon RX (dedicated) ---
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
# Family baselines — tier-2 heuristic (PRD §6.6 "family/generation heuristics")
# Each entry: (regex pattern, base score, per-generation slope).
# Score = base + slope * max(0, generation - first_gen), clamped to [0, 100].
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _FamilyRule:
    pattern: re.Pattern[str]
    base: float
    slope_per_gen: float
    first_gen: int


CPU_FAMILY_BASELINES: tuple[_FamilyRule, ...] = (
    # Core Ultra first — more specific than plain "core i*" rules.
    _FamilyRule(re.compile(r"\bcore[\s-]?ultra[\s-]?i?(3|5|7|9)\b"), 46.0, 6.0, 1),
    _FamilyRule(re.compile(r"\bcore[\s-]?i?3\b"), 20.0, 4.0, 8),
    _FamilyRule(re.compile(r"\bcore[\s-]?i?5\b"), 32.0, 5.0, 8),
    _FamilyRule(re.compile(r"\bcore[\s-]?i?7\b"), 38.0, 6.0, 8),
    _FamilyRule(re.compile(r"\bcore[\s-]?i?9\b"), 50.0, 7.0, 8),
    _FamilyRule(re.compile(r"\bceleron\b|\bpentium\b"), 10.0, 1.0, 0),
    _FamilyRule(re.compile(r"\bryzen[\s-]?3\b"), 22.0, 6.0, 3),
    _FamilyRule(re.compile(r"\bryzen[\s-]?5\b"), 30.0, 7.0, 3),
    _FamilyRule(re.compile(r"\bryzen[\s-]?7\b"), 40.0, 7.0, 3),
    _FamilyRule(re.compile(r"\bryzen[\s-]?9\b"), 55.0, 8.0, 3),
    _FamilyRule(re.compile(r"\bapple[\s-]?m[1-4]\b|\bm[1-4]\b"), 60.0, 10.0, 1),
)

GPU_FAMILY_BASELINES: tuple[_FamilyRule, ...] = (
    # Integrated families stay low — explicit anti-misclassification guard.
    _FamilyRule(re.compile(r"iris\s*xe"), 14.0, 0.0, 0),
    _FamilyRule(re.compile(r"\buhd\b|\bhd\s*graphics\b"), 4.0, 0.5, 0),
    _FamilyRule(re.compile(r"\biris\b"), 9.0, 1.0, 0),
    _FamilyRule(re.compile(r"\bvega\b"), 12.0, 0.5, 0),
    _FamilyRule(re.compile(r"\bgtx\s*10\b"), 22.0, 3.0, 0),
    _FamilyRule(re.compile(r"\bgtx\s*16\b"), 38.0, 2.0, 0),
    _FamilyRule(re.compile(r"\brtx\s*20\b"), 55.0, 4.0, 0),
    _FamilyRule(re.compile(r"\brtx\s*30\b"), 48.0, 8.0, 0),
    _FamilyRule(re.compile(r"\brtx\s*40\b"), 58.0, 8.0, 0),
    _FamilyRule(re.compile(r"\bradeon\s*rx\s*5\d{3}\b"), 30.0, 3.0, 0),
    _FamilyRule(re.compile(r"\bradeon\s*rx\s*6\d{3}\b"), 45.0, 5.0, 0),
    _FamilyRule(re.compile(r"\bradeon\s*rx\s*7\d{3}\b"), 58.0, 5.0, 0),
)


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


def _exact_candidates(name: str) -> list[str]:
    """Ordered candidate keys for exact-table lookup (most specific first)."""
    cands: list[str] = []
    mk = _model_key(name)                      # e.g. "rtx3050laptop", "corei58250u"
    cands.append(mk)
    # Trim trailing laptop/mobile/suffix words baked into the compact key.
    trimmed = re.sub(r"(laptop|mobile|max|qhd|plus)$", "", mk)
    if trimmed and trimmed != mk:
        cands.append(trimmed)
    # Dash form of the raw name ("i5-8250u") as a last exact resort.
    dash = re.sub(r"\s+", "-", name.lower().strip())
    cands.append(dash)
    # Generic fallback: every dashed prefix split of the compact model key,
    # so "corei58250u" tries "core-i58250u", "core-i5-8250u", ... which hits
    # table entries like "i5-8250u" via suffix matching below.
    base = trimmed or mk
    for cut in range(1, len(base)):
        cands.append(base[:cut] + "-" + base[cut:])
    return [c for c in dict.fromkeys(cands) if c]


def lookup_internal_score(kind: HardwareKind, name: str | None) -> FallbackMatch | None:
    """Look up an approximate 0-100 score for ``name`` in the offline table.

    Tier 1: exact model match (vendor-prefix/space/dash/case-insensitive,
            laptop-suffix tolerant — "RTX 3050 Laptop" hits "rtx-3050").
    Tier 2: family regex + generation modifier (if a series digit is found).
    Returns ``None`` when nothing matches — caller must then flag
    ``confidence="low"`` / ``unavailable`` per PRD §6.6. Never raises.
    """
    if not name or not name.strip():
        return None
    cleaned = name.strip().lower()

    exact = CPU_EXACT_SCORES if kind == "cpu" else GPU_EXACT_SCORES
    for cand in _exact_candidates(cleaned):
        score = exact.get(cand)
        if score is not None:
            return FallbackMatch(score=_clamp(score), matched_key=cand, tier="exact")
        # Compact-vs-dashed bridge: "corei58250u" should hit "i5-8250u".
        compact = cand.replace("-", "")
        for tkey, tscore in exact.items():
            if "-" in tkey and tkey.replace("-", "") == compact.split("core", 1)[-1].lstrip("-"):
                pass  # handled below by explicit tails
        # Try each dashed-candidate tail after leading family token(s).
        if "-" in cand:
            head, _, tail = cand.partition("-")
            score = exact.get(tail)
            if score is not None:
                return FallbackMatch(score=_clamp(score), matched_key=tail, tier="exact")
            # "i58250u" -> try "i5-8250u": insert dash after i\d token.
            m2 = re.match(r"^(i\d)(\d.*)$", tail)
            if m2:
                alt = f"{m2.group(1)}-{m2.group(2)}"
                score = exact.get(alt)
                if score is not None:
                    return FallbackMatch(score=_clamp(score), matched_key=alt, tier="exact")

    rules = CPU_FAMILY_BASELINES if kind == "cpu" else GPU_FAMILY_BASELINES
    for rule in rules:
        m = rule.pattern.search(cleaned)
        if m:
            gen_match = re.search(r"(?:^|[\s-])(\d{1,4})(?=$|[\s\-a-z])", cleaned[m.end():])
            generation: int | None = None
            if gen_match:
                digits = gen_match.group(1)
                # Leading digit = series for Ryzen ("5500u" -> 5) and Intel
                # mobile SKUs ("8250u" -> 8); shorter tokens used verbatim.
                generation = int(digits[0]) if len(digits) >= 4 else int(digits)
            gen = max(0, (generation if generation is not None else rule.first_gen) - rule.first_gen)
            score = _clamp(rule.base + rule.slope_per_gen * gen)
            return FallbackMatch(score=score, matched_key=rule.pattern.pattern, tier="family")
    return None
