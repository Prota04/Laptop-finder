"""Spec Normalizer (PRD §8.2, §8.3, §7) — Module 3 of the implementation order.

Pure function module: turns messy listing text into normalized values *before*
any NanoReview lookup happens. No I/O, no database, no network — trivially
testable and safe to call from the Parser (Module 6).

What it normalizes:
* CPU names      → canonical vendor-prefixed form ("i5 1240p" → "Intel Core i5-1240P",
                   "r5 5500u" → "AMD Ryzen 5 5500U") with unknown-but-plausible
                   passthrough flagged for low confidence (PRD §8.3).
* GPU names      → "rtx3050" → "NVIDIA GeForce RTX 3050 Laptop"; integrated
                   graphics detected explicitly (PRD §9.1: never assume a GPU
                   exists just because the title mentions one loosely).
* RAM / storage  → "16GB DDR4" → 16; "512 ssd m.2" → (512, "SSD"); TB handling;
                   soldered/dual-channel notes preserved as flags.
* Prices         → "900 KM", "1.200KM", "950 BAM", "Cijena po dogovoru" → None +
                   negotiable flag, "Gratis" → 0.0 (PRD §6.2, §17.1).
* Conditions     → Bosnian/English vocabulary → Condition literal; damage words
                   ("oštećen ekran", "napuklo kućište") force 'damaged'
                   (PRD §6.2, §17.2).
* OS             → Win 10/11, Linux, DOS, "bez OS-a"…
* Screen/battery/date-time strings incl. Bosnian relative dates ("Danas u 14:32",
  "Jučer", "Prije 2 sata") (PRD §6.1).

Every normalizer returns ``None``/neutral value on failure rather than raising:
malformed listings must never crash the pipeline (PRD §18).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from src.models.domain import Condition

# --------------------------------------------------------------------------- #
# Result containers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CpuNorm:
    canonical: str | None          # normalized name, None if nothing found
    recognized: bool               # matched our known-pattern vocabulary
    family: str | None = None      # e.g. "Intel Core i5", "AMD Ryzen 7"
    generation: int | None = None  # Intel gen / Ryzen series number when derivable
    integrated_only: bool = False  # e.g. chips where we should not assume dGPU


@dataclass(frozen=True)
class GpuNorm:
    canonical: str | None
    recognized: bool
    is_dedicated: bool | None      # None = unknown/not stated
    family: str | None = None      # "RTX 30", "GTX 16", "Radeon RX 6", "Iris Xe"


@dataclass(frozen=True)
class StorageNorm:
    capacity_gb: int | None
    type: str | None               # "SSD" | "HDD" | "hybrid" | None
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
#: C0/C1 control chars, DEL, and the Unicode "control/format/surrogate/private"
# families that OLX scrapes pick up from HTML entities or mojibake. Kept \t\n\r
# out of the removal set because \s+ collapsing below handles them uniformly.
_CTRL_RE = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]")
#: Replacement chars / mojibake artifacts commonly seen in scraped Bosnian text.
_MOJIBAKE_RE = re.compile(r"[\ufffd\u00a0\u200b\u200e\u200f\ufeff]")


def clean_text(text: str | None) -> str:
    """Normalize *text* for safe regex matching (PRD §9, §17).

    Steps: accept bytes/None gracefully → NFKC Unicode normalization (so
    fullwidth digits, ligatures and compatibility decompositions fold to a
    canonical form) → strip control characters, zero-width joiners and
    replacement glyphs → map typographic dashes/quotes to ASCII equivalents →
    collapse whitespace → drop empty parentheses → trim separators.
    """
    if text is None:
        return ""
    if isinstance(text, bytes):  # tolerate raw bytes from an adapter layer
        try:
            text = text.decode("utf-8", errors="replace")
        except Exception:
            return ""
    t = unicodedata.normalize("NFKC", text)
    t = _MOJIBAKE_RE.sub(" ", t)
    t = _CTRL_RE.sub("", t)
    # Bosnian/EU typography → ASCII so word-boundary regexes behave.
    t = t.replace("\u2013", "-").replace("\u2014", "-").replace("\u2019", "'")
    t = t.replace("\u201c", '"').replace("\u201d", '"')
    t = _WS_RE.sub(" ", t).strip()
    t = _PAREN_RE.sub(lambda m: m.group(1).strip(), t)
    return t.strip(" ,;|/-\t")


def _norm_key(name: str) -> str:
    """Aggressive key for matching: lowercase, alnum only ('i5-1240p'→'i51240p')."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


# --------------------------------------------------------------------------- #
# CPU normalization (PRD §8.2, §9.1: "i7" is NOT automatically better)
# --------------------------------------------------------------------------- #

_INTEL_SERIES = {
    "core i3": "Intel Core i3",
    "core i5": "Intel Core i5",
    "core i7": "Intel Core i7",
    "core i9": "Intel Core i9",
    "pentium": "Intel Pentium",
    "celeron": "Intel Celeron",
    "atom": "Intel Atom",
    "core ultra 5": "Intel Core Ultra 5",
    "core ultra 7": "Intel Core Ultra 7",
    "core ultra 9": "Intel Core Ultra 9",
    "xeon": "Intel Xeon",
}

_AMD_SERIES = {
    "ryzen 3": "AMD Ryzen 3",
    "ryzen 5": "AMD Ryzen 5",
    "ryzen 7": "AMD Ryzen 7",
    "ryzen 9": "AMD Ryzen 9",
    "athlon": "AMD Athlon",
    "epyc": "AMD EPYC",
}

#: Shorthand people write: "i5", "r7" (no space), "u7" etc.
_CPU_SHORTHAND = [
    (re.compile(r"\bi([3579])\b"), "core i\\1"),
    (re.compile(r"\br([3579])\b"), "ryzen \\1"),
    (re.compile(r"\bry([3579])\b"), "ryzen \\1"),
]

#: Model-number patterns applied after series expansion.
_INTEL_MODEL_RE = re.compile(
    r"\bcore\s+i([3579])\s*(?:ultra\s+)?[\- ]?(\d{4,5})\s*([a-z]{0,2})\b", re.IGNORECASE
)
_INTEL_ULTRA_RE = re.compile(
    r"\bcore\s+ultra\s+([579])[\- ]?(\d{3,4})\s*([a-z]{0,2})\b", re.IGNORECASE
)
_INTEL_LEGACY_RE = re.compile(r"\bcore\s+2\s+duo\b", re.IGNORECASE)
_AMD_MODEL_RE = re.compile(
    r"\bryzen\s+([3579])[\- ](\d{4})([a-z]{0,3})\b", re.IGNORECASE
)
_AMD_ATHLON_RE = re.compile(r"\bathlon\s+(silver|gold|black)?[\- ]?(\d{3,4})?\b", re.IGNORECASE)

#: Suffixes that indicate laptop/mobile parts (helps NanoReview query later).
_MOBILE_SUFFIXES = {"u", "y", "h", "hx", "hs", "p", "g7", "g6"}


#: Master tokenizer for CPU mentions. Notes on the patterns:
#:  * Intel model numbers are 4-5 digits ("i5-8250U", "i7-12700H") — the old
#:    `\d{4}` silently failed every 5-digit part and pushed those listings
#:    into the bare-series fallback, which then corrupted output (§9 rescue).
#:  * The trailing suffix group must never eat a digit ([a-z]{0,2} after
#:    \d{4,5} is safe because the quantifier is greedy over letters only).
#:  * Xeon/Pentium/Celeron/Atom accept letter-led SKU numbers ("E5-2670",
#:    "N3540", "G6950", "J1900").
_CPU_TOKEN_RE = re.compile(
    r"\b(?:"
    r"(?P<intel_ultra>core[\- ]+ultra[\- ]+[579][\- ]?\d{3}[a-z]{0,2})"
    r"|(?P<xeon>xeon[\- ]+[a-z]\d(?:[\- ]?\d{3,4}[a-z]{0,3})?)"
    r"|(?P<pentium>pentium[\- ]+(?:[a-z]\d{3,4}|n\d{3,4}|g\d{3,4}|j\d{3,4})\b)"
    r"|(?P<celeron>celeron[\- ]+(?:[a-z]?\d{3,4}[a-z]{0,2})\b)"
    r"|(?P<atom>atom[\- ]+(?:[a-z]\d{3,4}|\d{3,4})\b)"
    r"|(?P<ryzen>ryzen[\- ]?[3579][\- ]?\d{4}[a-z]{0,3})"
    r"|(?P<athl>athlon(?:[\- ]+(?:silver|gold|black))?(?:[\- ]?\d{3,4})?)"
    r"|(?P<epyc>epyc[\- ]+[a-z]?\d{3,4}[a-z0-9]*)"
    r"|(?P<corei>(?:core[\- ]?)?i[3579][\s\-]?\d{4,5}[a-z0-9]{0,2}(?![a-z0-9]))"
    r"|(?P<ryshort>[ry]([3579])[\- ]\d{4}[a-z]{0,3})"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)


def _intel_gen(num: str) -> int | None:
    """Derive Intel generation from the model number (PRD §9: best-effort)."""
    if num.startswith(("10", "11", "12", "13", "14")):
        return int(num[:2])
    if len(num) == 4 and num[0] in "6789":
        return int(num[0])
    return None


def normalize_cpu(text: str | None) -> CpuNorm:
    """Extract & canonicalize a CPU name from free text.

    Returns recognized=False with a raw candidate when something CPU-like was
    seen but didn't match known patterns (PRD §8.3 "flag as unknown hardware").
    Never raises: any internal failure degrades to an unrecognized result so
    malformed listings cannot crash the pipeline (PRD §18).
    """
    try:
        return _normalize_cpu_inner(text)
    except Exception:  # defensive: parsing must not take down a run (§18)
        return CpuNorm(None, False)


def _normalize_cpu_inner(text: str | None) -> CpuNorm:
    t = clean_text(text)
    if not t:
        return CpuNorm(None, False)

    low = t.lower()

    # Apple silicon first — never confusable with PC parts.
    m = re.search(r"\bm([1-4])(?:[\- ](pro|max|ultra))?\b", low)
    if m and ("macbook" in low or "mac" in low or "apple" in low or m.group(2)):
        tier = f" {m.group(2).title()}" if m.group(2) else ""
        return CpuNorm(f"Apple M{m.group(1)}{tier}", True, "Apple Silicon", None)

    # Core 2 Duo legacy
    if re.search(r"\bcore\s*2\s*duo\b", low):
        return CpuNorm("Intel Core 2 Duo", True, "Intel Core 2 Duo", None)

    for m in _CPU_TOKEN_RE.finditer(t):
        kind = m.lastgroup
        tok = m.group().lower()

        if kind == "intel_ultra":
            mm = re.match(r"core[\- ]+ultra[\- ]+([579])[\- ]?(\d{3})([a-z]{0,2})", tok)
            if not mm:
                continue
            tier, num, suf = mm.group(1), mm.group(2), mm.group(3)
            canon = f"Intel Core Ultra {tier} {num}{suf.upper()}"
            return CpuNorm(canon, True, f"Intel Core Ultra {tier}", None)

        if kind == "corei":
            # Capture the FULL alphanumeric tail ("1005g1" → num='1005',
            # suf='G1'); the old 4-digit-only split silently dropped trailing
            # SKU digits. Generation is read from the leading digits only.
            mm = re.search(r"i([3579])[\s\-]?(\d{4,5})([a-z0-9]{0,2})", tok)
            if not mm:
                continue
            tier, num, suf = mm.groups()
            canon = f"Intel Core i{tier}-{num}{suf.upper()}"
            return CpuNorm(canon, True, f"Intel Core i{tier}", _intel_gen(num))

        if kind == "ryzen":
            mm = re.search(r"ryzen[\- ]?([3579])[\- ]?(\d{4})([a-z]{0,3})", tok)
            if not mm:
                continue
            tier, num, suf = mm.groups()
            canon = f"AMD Ryzen {tier} {num}{suf.upper()}"
            return CpuNorm(canon, True, f"AMD Ryzen {tier}", int(num[0]))

        if kind == "ryshort":
            mm = re.search(r"[ry]([3579])[\- ](\d{4})([a-z]{0,3})", tok)
            if not mm:
                continue
            tier, num, suf = mm.groups()
            canon = f"AMD Ryzen {tier} {num}{suf.upper()}"
            return CpuNorm(canon, True, f"AMD Ryzen {tier}", int(num[0]))

        if kind in ("pentium", "celeron", "atom", "xeon", "epyc"):
            word = {"xeon": "Intel Xeon", "epyc": "AMD EPYC",
                    "pentium": "Intel Pentium", "celeron": "Intel Celeron",
                    "atom": "Intel Atom"}[kind]
            rest = re.sub(r"^(?:" + kind + r")[\- ]*", "", tok).strip()
            # Uppercase the SKU letter prefix ("e5"/"n3540" → "E5"/"N3540"),
            # keep model digits as-is.
            rest = re.sub(
                r"^([a-z])(\d.*)$", lambda mm: mm.group(1).upper() + mm.group(2), rest
            )
            canon = f"{word} {rest}".strip() if rest else word
            return CpuNorm(canon, True, word, None)

        if kind == "athl":
            mm = re.search(r"athlon(?:[\- ]+(silver|gold|black))?(?:[\- ]?(\d{3,4}))?", tok)
            if not mm:
                continue
            tier_word = (mm.group(1) or "").title()
            num = mm.group(2) or ""
            canon = " ".join(x for x in ["AMD Athlon", tier_word, num] if x)
            return CpuNorm(canon, True, "AMD Athlon", None)

    # Bare series mention without a model number ("Intel i5", "Ryzen 7").
    # NOTE: plain string concatenation — the previous implementation used
    # re.sub backreferences against a template and injected literal \x01
    # control characters into the canonical name.
    bare = [
        (r"\bcore[\- ]?ultra[\- ]?([579])\b", "Intel Core Ultra ", "Intel Core Ultra"),
        (r"\bi([3579])\b", "Intel Core i", "Intel Core i"),
        (r"\b(?:amd[\- ]+)?ryzen[\- ]?([3579])\b", "AMD Ryzen ", "AMD Ryzen"),
        (r"\bpentium\b", "Intel Pentium", "Intel Pentium"),
        (r"\bceleron\b", "Intel Celeron", "Intel Celeron"),
        (r"\bathlon\b", "AMD Athlon", "AMD Athlon"),
        (r"\bxeon\b", "Intel Xeon", "Intel Xeon"),
    ]
    for rx, prefix, family in bare:
        m = re.search(rx, low)
        if m:
            captured = next((g for g in m.groups() if g), "")
            canon = re.sub(r"\s+", " ", prefix + captured).strip()
            return CpuNorm(canon, True, family, None)

    # Something Intel/AMD-ish but unrecognized → keep raw candidate, flag it.
    candidate = _guess_unknown_cpu(t)
    if candidate:
        return CpuNorm(candidate, False)

    return CpuNorm(None, False)



_UNKNOWN_CPU_RES = [
    re.compile(r"\b(?:intel|amd)\s+[a-z0-9][a-z0-9\- ]{2,25}?(?=[,;|(]|$)", re.IGNORECASE),
    re.compile(r"\b(?:apple\s+)?m[1-4]\s*(?:pro|max|ultra)?\b", re.IGNORECASE),
    re.compile(r"\b(?:snapdragon|x1e|krackan|z1? extreme|ryzen)\b[^\s,;|]*", re.IGNORECASE),
]


def _guess_unknown_cpu(text: str) -> str | None:
    m = re.search(r"\b(M[1-4](?:\s(?:Pro|Max|Ultra))?)\b", text, re.IGNORECASE)
    if m:
        return f"Apple {m.group(1).title()}"
    for rx in _UNKNOWN_CPU_RES:
        m = rx.search(text)
        if m:
            cand = clean_text(m.group(0))
            if len(cand) >= 4:
                return cand.title() if cand.islower() else cand
    return None


def cpu_is_apple_silicon(cpu: CpuNorm) -> bool:
    return bool(cpu.canonical and cpu.canonical.startswith("Apple"))


# --------------------------------------------------------------------------- #
# GPU normalization (PRD §9: GTX ≠ RTX ≠ "better just because NVIDIA")
# --------------------------------------------------------------------------- #

_RTX_RE = re.compile(r"\brtx[\s\-]*(\d{3,4})\s*(ti|super)?\b", re.IGNORECASE)
_GTX_RE = re.compile(r"\bgtx[\s\-]*(\d{3,4})\s*(ti|max)?\b", re.IGNORECASE)
_MX_RE = re.compile(r"\bmx[\s\-]*(\d{3})\b", re.IGNORECASE)
_QUADRO_RE = re.compile(r"\bquadro[\s\-]+([a-z]?\d{2,4}[a-z]?)\b", re.IGNORECASE)
_TESLA_RE = re.compile(r"\btesla[\s\-]+([a-z]?\d{2,4})\b", re.IGNORECASE)
_RADEON_RX_RE = re.compile(
    r"\bradeon[\s\-]+rx[\s\-]*(\d{3,4})\s*(xt\s*xx|xt|xe|m|laptop)?\b", re.IGNORECASE
)
#: AMD iGPUs: "Radeon Vega 8 Graphics", "AMD Radeon R5 Graphics",
#: "Radeon 610 Graphics", bare "Vega 10" / "Ryzen with Radeon Graphics".
#: (No trailing \b — the match legitimately ends inside the word "Graphics";
#: RX dGPUs are matched earlier so they never reach this pattern.)
_AMD_IGPU_RE = re.compile(
    r"\b(?:(?:radeon[\s\-]+)?vega[\s\-]*(\d{2,3})(?:[\s\-]+graphics)?"
    r"|radeon[\s\-]+r(\d{2})[\s\-]+graphics"
    r"|radeon[\s\-]+(\d{2,3}m?)[\s\-]+graphics)",
    re.IGNORECASE,
)
_INTEL_IGPU_RE = re.compile(
    r"\bintel[\s\-]+"
    r"(?:(hd|uhd|iris\s*xe|iris|arc)[\s\-]*(?:graphics[\s\-]*)?(\d{2,4}[a-z]{0,3})?"
    r"|(?:uhd|hd)\s+graphics)",
    re.IGNORECASE,
)
_IRIS_XE_RE = re.compile(r"\biris[\s\-]+xe(?:[\s\-]+graphics)?\b", re.IGNORECASE)
_ARC_RE = re.compile(r"\bintel[\s\-]*arc[\s\-]*(a\d{3})?\b", re.IGNORECASE)

#: Canonical spellings for bare integrated-graphics mentions.
_CANON_INTEL_GPU = {
    "hd": "Intel HD Graphics",
    "uhd": "Intel UHD Graphics",
    "iris": "Intel Iris Graphics",
    "iris xe": "Intel Iris Xe Graphics",
}


def _rtx_family(model: str) -> str:
    """RTX generation family: 3050→'RTX 30', 4060→'RTX 40', 2070→'RTX 20'.

    Bug fixed: the old code did f\"RTX {model[:2]}0\" which produced 'RTX 300'
    for a 3050 and mangled every 4-digit model.
    """
    if len(model) >= 3:
        return f"RTX {model[:-2]}" if len(model) == 4 else f"RTX {model[:2]}"
    return "RTX"


def normalize_gpu(text: str | None) -> GpuNorm:
    """Canonicalize a GPU name; distinguish integrated vs dedicated vs absent.

    Absence of any GPU mention → (None, recognized=False, is_dedicated=None):
    the caller must treat this as *unknown*, not as "no GPU" (PRD §8.3).
    Integrated parts are explicitly flagged ``is_dedicated=False`` so that no
    downstream heuristic mistakes Iris Xe/UHD/HD/Vega for a discrete card.
    Never raises (§18).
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
    # Normalize spacing so "RTX3050"/"RTX-3050" all match ("PRD §8.2").
    squished = re.sub(r"\b(rtx|gtx|mx)[\s\-]*(\d{3,4})", r"\1 \2", t, flags=re.IGNORECASE)
    is_laptop_ctx = "laptop" in low or "mobile" in low

    # --- Dedicated NVIDIA -------------------------------------------------- #
    m = _RTX_RE.search(squished)
    if m:
        model, variant = m.group(1), (m.group(2) or "").title()
        suffix = " Laptop" if not is_laptop_ctx else ""
        canonical = f"NVIDIA GeForce RTX {model}{' ' + variant if variant else ''}{suffix}"
        return GpuNorm(canonical, True, True, _rtx_family(model))

    m = _GTX_RE.search(squished)
    if m:
        model, variant = m.group(1), (m.group(2) or "").title()
        suffix = " Laptop" if not is_laptop_ctx else ""
        canonical = f"NVIDIA GeForce GTX {model}{' ' + variant if variant else ''}{suffix}"
        # GTX family = hundreds digit series ("GTX 16", "GTX 10"), not full model.
        return GpuNorm(canonical, True, True, f"GTX {model[:-2]}" if len(model) >= 3 else "GTX")

    m = _MX_RE.search(squished)
    if m:  # MX150/MX250/MX350/MX450 — entry-level but genuinely *dedicated*.
        return GpuNorm(f"NVIDIA GeForce MX{m.group(1)}", True, True, "GeForce MX")

    m = _QUADRO_RE.search(t)
    if m:
        return GpuNorm(f"NVIDIA Quadro {m.group(1).upper()}", True, True, "Quadro")

    m = _TESLA_RE.search(t)
    if m:
        return GpuNorm(f"NVIDIA Tesla {m.group(1).upper()}", True, True, "Tesla")

    # --- Dedicated AMD ----------------------------------------------------- #
    m = _RADEON_RX_RE.search(t)
    if m:
        model, variant = m.group(1), (m.group(2) or "")
        v = variant.upper().replace(" ", "")
        disp = f"{model}{variant.replace('xt xx', 'XTX').title() if 'xt' in variant.lower() else ''}"
        # rebuild cleanly: number + spaced capitalized suffix ("6600M", "6600 XT")
        canon_num = model
        canon = f"AMD Radeon RX {canon_num}{' ' + v.title().replace('Xtx', 'XTX') if v else ''}"
        return GpuNorm(canon, True, True, f"RX {canon_num[:2]}")

    # --- Integrated graphics (must be checked BEFORE generic word fallbacks) - #
    # Order matters: "iris xe" first so it isn't flattened to plain Iris.
    m = _IRIS_XE_RE.search(t)
    if m:
        return GpuNorm("Intel Iris Xe Graphics", True, False, "Intel Iris Xe")

    m = _INTEL_IGPU_RE.search(t)
    if m:
        kind = (m.group(1) or "").lower().replace("  ", " ").strip()
        num = (m.group(2) or "").upper()
        if kind.startswith("iris"):
            kind = "iris xe" if "xe" in kind else "iris"
        base = _CANON_INTEL_GPU.get(kind, "Intel Graphics")
        canonical = f"{base} {num}".strip() if num and base != "Intel Iris Xe Graphics" else base
        return GpuNorm(canonical, True, False, canonical)

    m = _ARC_RE.search(t)
    if m:  # Intel Arc A-series in laptops is a discrete dGPU.
        num = (m.group(1) or "").upper()
        canon = f"Intel Arc{' ' + num if num else ''}"
        return GpuNorm(canon, True, bool(num), canon)

    m = _AMD_IGPU_RE.search(t)
    if m:
        vega, rnum, plain = m.group(1), m.group(2), m.group(3)
        if rnum:
            return GpuNorm(f"AMD Radeon R{rnum} Graphics", True, False, f"Radeon R{rnum}")
        if vega and len(vega) <= 2:  # "Vega 8", "Vega 10" — AMD iGPU generation
            return GpuNorm(f"AMD Radeon Vega {vega} Graphics", True, False, "Radeon Vega")
        if vega:                     # "Radeon 610 Graphics"-style number
            return GpuNorm(f"AMD Radeon {vega} Graphics", True, False, "Radeon Graphics")
        if plain:
            return GpuNorm(f"AMD Radeon {plain.upper()} Graphics", True, False, "Radeon Graphics")

    # Bare "radeon graphics" with no model number → modern AMD iGPU branding.
    if re.search(r"\bradeon\s+graphics\b", low):
        return GpuNorm("AMD Radeon Graphics", True, False, "Radeon Graphics")

    # Any other bare "radeon" mention without a model → ambiguous family;
    # flag integrated-likely but unrecognized-model (never claim it's dGPU).
    if "radeon" in low and not _RADEON_RX_RE.search(t):
        return GpuNorm("AMD Radeon Graphics", False, False, "Radeon Graphics")

    # --- Language hints without a model ------------------------------------ #
    if re.search(r"\bdedicirana\b|\bdedicated\s+gpu\b|\beksterna\s+grafika\b|\bdiscrete\s+graphic", low):
        return GpuNorm(None, True, True)
    if re.search(r"\bintegr(i|is)ran(a|o)\b|integrated\s+graphics|\bintegrisana\b", low):
        return GpuNorm(None, True, False)

    return GpuNorm(None, False, None)


# --------------------------------------------------------------------------- #
# RAM / storage (PRD §8.2 examples: "16GB DDR4" → ram_gb=16)
# --------------------------------------------------------------------------- #

#: Unit is mandatory: a bare number ("… 512 SSD") is storage, never RAM.
_RAM_RE = re.compile(
    r"\b(\d{1,3})\s*(?:gb|g)(?![b/s])[^,.;)]{0,14}?\b(ddr[345]lp?|ddr[345]|lpddr[345]x?)?\b",
    re.IGNORECASE,
)
_RAM_WORD_RE = re.compile(r"\b(?:ram|memori[jy]e?)\s*[:\-]?\s*(\d{1,3})\s*(?:gb|g)?\b", re.IGNORECASE)
#: NOTE: the capacity group requires a word boundary *after* the digits so a
#  glued drive form ("512SSD") captures the FULL number (without it the regex
#  matched num='5' and the value died in the plausible-range check).
_STORAGE_CAPACITY_RE = re.compile(
    # NOTE: the capacity group requires a boundary *after* the digits —
    # without it "512SSD" matches as num='5' and dies in the range check.
    # The unit is captured through an optional single-space/separator
    # ("256 GB", "256GB", "512-GB") but never across multiple spaces; the
    # lookahead rejects RAM jargon ("16 GB RAM 512"). A "<N>GB" mention is
    # still seen here so the caller's attach rule can decide whether it is
    # memory or capacity. TB is listed first so "1TBHDD" captures the unit
    # instead of leaving a dangling "HDD".
    # IMPORTANT: the boundary after the digits is the custom negative
    # lookahead (?![0-9]) rather than \b.  \b between '2' and 'G' (both word
    # chars) NEVER holds, so with \b this regex matched NO explicit-unit
    # token at all ("512GB"/"512 GB" were invisible to normalize_storage).
    # Glued drive forms ("512SSD") are handled by requiring the unit group
    # itself to end at \b: digits + 'ssd' is allowed through here only as a
    # unit-less number whose tail carries the drive word (the caller's
    # attach rule), while digit-truncation ("5" of "512") stays blocked by
    # (?![0-9]).
    r"\b(\d{2,4})(?![0-9])(?:([ \t\u00a0-]?)((?:tb|terabajta?|gb|gigabajta?)\b))?"
    r"(?!\s*(?:ram(?!\s*\d)|ddr))",
    re.IGNORECASE,
)
_SSD_RE = re.compile(r"\b(ssd|nvme|m[.\-]?2|sata\s*ssd|pcie)\b", re.IGNORECASE)
_HDD_RE = re.compile(r"\b(hdd|seagate|toshiba\s*(?:laptop)?\s*h[dk]?d|hard\s*(?:drive|disk)|mecani[sš]ki)\b", re.IGNORECASE)

# --------------------------------------------------------------------------- #
# Hardware-token masking (PRD §9 "don't confuse CPU/GPU numbers with RAM or
# storage"). OLX titles are dense: "i5-8350U 16GB 512SSD" — the model number
# digits (8350), GPU model digits (2060), and laptop model numbers (T480,
# Latitude 5520, ProBook 450) all look like plausible capacities to a plain
# numeric scan. Before RAM/storage extraction we replace every such token
# with an equal-length block of 'X' characters so regex positions stay stable
# but no hardware digit can be mistaken for a memory/storage size.
# --------------------------------------------------------------------------- #

_HARDWARE_TOKEN_RES: tuple[re.Pattern[str], ...] = (
    # Intel Core i3/i5/i7/i9 + optional suffix ("i5 8250U", "i7-10510u", "i5-1135G7")
    re.compile(r"\bi[3579][\- ]?\d{3,5}[a-z]{0,3}\b", re.IGNORECASE),
    # AMD Ryzen / Athlon / FX ("ryzen 5 5500u", "Ryzen R5 3500U", "athlon silver 3050u")
    re.compile(
        r"\b(?:amd\s+)?(?:ryzen|r\d|athl?on|fx)[\s\-]*(?:[a-z]+\s+\d{3,4}[a-z]{0,3}|\d{3,4}[a-z]{0,3})?",
        re.IGNORECASE,
    ),
    # Apple silicon ("m1", "M2 Pro", "apple m1")
    re.compile(r"\b(?:apple\s+)?m\d(?:[\s\-](?:pro|max|ultra))?\b", re.IGNORECASE),
    # NVIDIA GeForce GTX/RTX/MX/T series ("gtx 1650", "rtx3050ti", "mx350", "t500")
    re.compile(r"\b(?:nvidia\s+)?(?:geforce\s+)?(?:r|g)?tx\s*[- ]?\d{3,4}(?:ti|super|max|lap[t]?op)?\b", re.IGNORECASE),
    re.compile(r"\bmx\s*\d{3,4}\b", re.IGNORECASE),
    # AMD Radeon graphics ("rx 5600m", "radeon rx 6600s")
    re.compile(r"\b(?:amd\s+)?radeon(?:\s+rx)?\s*\d{3,4}[a-z]{0,2}\b", re.IGNORECASE),
    # Intel integrated graphics ("uhd 620", "hd graphics 620", "iris xe", "iris plus")
    re.compile(r"\b(?:intel\s+)?(?:uhd|hd)\s*(?:graphics\s*)?\d{3}\b", re.IGNORECASE),
    re.compile(r"\b(?:intel\s+)?iris(?:\s+(?:xe|plus))(?:\s*\d+)?\b", re.IGNORECASE),
    # Laptop/model family tokens ending in a 2–4 digit generation code
    # ("ThinkPad T480", "Latitude 5520", "EliteBook 840 G5", "ProBook 450 G7",
    #  "IdeaPad 3", "Aspire 5", "VivoBook 14", "Pavilion 15", "Acer TravelMate P2")
    re.compile(
        r"\b(?:thinkpad|latitude|elitebook|probook|vostro|ideapad|aspire|vivobook|"
        r"pavilion|inspiron|travelmate|chromebook|galaxy book|series|magicbook|"
        r"matebook|xps|yoga|legion|rog|predator|nitro|oxygen|envy|spectre|fabia)\b"
        r"[\s\-]*(?:[a-z]\s+)?\d{1,4}[a-z]{0,2}(?:\s*g\d+)?",
        re.IGNORECASE,
    ),
    # Screen sizes ("15.6\"", "14 inch", "13,3") — never a capacity
    re.compile(r"\b1[0-7][.,]\d\s*(?:inche?s?|\"|''|cm)?\b", re.IGNORECASE),
    # Battery health percentages ("90%", "bat 85 %")
    re.compile(r"\b(?:bat(?:tery)?\s*)?\d{1,3}\s*%\b", re.IGNORECASE),
    # Year mentions ("2019 model", "godina 2021")
    re.compile(r"\b(?:model\s+)?(19|20)\d{2}\b"),
)


def _strip_hardware_tokens(t: str) -> str:
    """Mask CPU/GPU/model-number tokens with ``X`` runs of identical length."""

    def _mask(m: re.Match[str]) -> str:
        return "X" * (m.end() - m.start())

    out = t
    for rx in _HARDWARE_TOKEN_RES:
        out = rx.sub(_mask, out)
    return out


#: OLX shorthand for the RAM/storage combo — "16/512" means 16 GB RAM + 512 GB
#  disk (PRD §9 messy-title handling). Rewritten into explicit-unit form so the
#  unit-based regexes below see unambiguous values.
_RAM_STORAGE_PAIR_RE = re.compile(r"(?<![\w/.-])(\d{1,3})\s*/\s*(\d{2,4})(?![\w/-])")


def _expand_spec_pairs(t: str) -> str:
    return _RAM_STORAGE_PAIR_RE.sub(lambda m: f"{m.group(1)}GB RAM {m.group(2)}GB SSD", t)


def normalize_ram(text: str | None) -> int | None:
    """Return RAM size in GB, or None. Ignores storage numbers via heuristics."""
    t = _expand_spec_pairs(_strip_hardware_tokens(clean_text(text)))
    if not t:
        return None
    # Prefer explicit "RAM: 16" / "16GB DDR4" forms.
    m = _RAM_WORD_RE.search(t)
    if m:
        val = int(m.group(1))
        if 1 <= val <= 192:
            return val
    best: int | None = None
    for m in _RAM_RE.finditer(t):
        val = int(m.group(1))
        tail = t[m.end():]
        # Skip a "<N>GB" mention only when a drive word attaches DIRECTLY to
        # this very number — glued with no separator ("512GBSSD") or one
        # space/hyphen away ("512GB SSD"). The old heuristic scanned a fixed
        # 12-char tail window for any drive word, which silently discarded
        # valid RAM values in titles like "i5 8250U 8GB 256 SSD" where "SSD"
        # merely happens to appear near "8GB" but belongs to the separate
        # "256" storage token.
        if re.match(r"(?:[ \t\u00a0-]?)(?:ssd|hdd|nvme|m[.\-]?2|pcie)\b", tail, re.IGNORECASE):
            continue
        # Glued digit form of a storage token ("8GB256 SSD": the "256" run is
        # what actually carries the drive word… unless a unit follows it, as
        # in "8GB256GB SSD" where 256 *is* the storage and 8 must not win).
        gm = re.match(
            r"\d{1,4}((?:[ \t\u00a0-])?(?:tb|terabajta?|gb|gigabajta?))?"
            r"(?:[ \t\u00a0-]?)(?:ssd|hdd|nvme|m[.\-]?2|pcie)\b",
            tail, re.IGNORECASE)
        if gm:
            # Glued run WITHOUT a unit ("8GB256 SSD") is the drive's own
            # capacity → this "<N>GB" is not RAM. WITH a unit ("8GB256GB
            # SSD") the run is a separate storage token → keep evaluating.
            if not gm.group(1):
                continue
        # Plausible RAM sizes are powers of two between 1 and 192.
        if val in (1, 2, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192):
            best = max(best or 0, val)
    return best


def normalize_storage(text: str | None) -> StorageNorm:
    """Extract capacity (GB) + type from messy text.

    Handles "512SSD", "1TB NVMe", "256 gb m.2 ssd + 1TB HDD" (hybrid → takes
    the SSD side for scoring, notes the combo), "1000gigabajta". CPU/GPU/model
    tokens are masked first so "i5-8350U … 512SSD" never yields 8350 GB.
    """
    t = _expand_spec_pairs(_strip_hardware_tokens(clean_text(text)))
    if not t:
        return StorageNorm(None, None)

    has_ssd = bool(_SSD_RE.search(t))
    has_hdd = bool(_HDD_RE.search(t))
    stype = "hybrid" if (has_ssd and has_hdd) else ("SSD" if has_ssd else ("HDD" if has_hdd else None))

    candidates: list[tuple[int, bool]] = []  # (gb, is_ssd_side)
    for m in _STORAGE_CAPACITY_RE.finditer(t):
        num = int(m.group(1))
        unit = (m.group(3) or "").lower()
        # a captured unit must not sit behind real whitespace ("16 GB RAM")
        if m.group(2) and m.group(2).strip():
            unit = ""
        tail = t[m.end():].lower()
        if not unit:
            # Unit-less number: accept it only when a drive-type word sits
            # immediately after ("512 ssd", "256 nvme m.2") — otherwise the
            # bare number is RAM ("16GB RAM 512"), a screen size, or noise.
            if not re.match(
                r"(?:\s|-)?(?:(?:ssd|hdd|nvme|m[.\-]?2|pcie)\b"
                r"|(?:tb|terabajta?)\s*(?:h[dk]d)?(?:\b|$))",
                tail,
            ):
                continue
        elif re.fullmatch(r"gb|gigabajta?", unit):
            # Same attach rule as normalize_ram: a drive word glued to the
            # number ("512GBSSD") or one space/hyphen away ("512GB SSD")
            # unambiguously marks this token as capacity.
            attached = bool(re.match(
                r"(?:[ \t\u00a0-]?)(?:ssd|hdd|nvme|m[.\-]?2|pcie)\b",
                tail,
                re.IGNORECASE,
            ))
            if not attached:
                # Not attached (e.g. "RTX 3060 16GB 512GB").  The old code
                # discarded every such token as "a memory mention", which
                # silently lost the storage half of explicit-unit pairs.
                # Accept it instead when BOTH:
                #   * the value is a plausible disk size — a power of two in
                #     [128, 2048] (128/256/512/1024/2048), so RAM-sized tokens
                #     like 16GB stay RAM and GPU/model numbers like 2060 can
                #     never qualify here anyway (they are masked upstream); and
                #   * another GB token in the same text is clearly RAM: either
                #     an explicit "RAM"/memory-word mention, or a smaller RAM-
                #     sized power-of-two GB token ("16GB … 512GB").
                # Without such corroboration a bare "512GB" stays ambiguous
                # and is skipped, preserving the false-positive guards.
                is_disk_size = num in (128, 256, 512, 1024, 2048)
                has_ram_word = bool(
                    re.search(
                        r"\b\d{1,3}\s*(?:gb|g)\b[^,.;)]{0,14}?\b(?:ram|memori[jy]e?)\b",
                        t, re.IGNORECASE,
                    )
                )
                has_smaller_ram_gb = any(
                    other.group(1) != m.group(1)
                    and int(other.group(1)) < num
                    and int(other.group(1)) in (1, 2, 4, 8, 16, 32, 64)
                    for other in _STORAGE_CAPACITY_RE.finditer(t)
                    if (other.group(3) or "").lower() in ("gb", "gigabajta", "gigabajt")
                )
                if not (is_disk_size and (has_ram_word or has_smaller_ram_gb)):
                    continue
        surrounding = t[m.start(): m.end() + 14].lower()
        is_tb = unit.startswith("tb") or unit.startswith("tera") or num in (1, 2, 4) and not unit and "tb" in surrounding
        gb = num * 1000 if is_tb else num
        if not (16 <= gb <= 8192):
            continue
        # classify which drive this number belongs to
        near = t[m.end(): m.end() + 18].lower() + t[max(0, m.start() - 10): m.start()].lower()
        side_ssd = bool(_SSD_RE.search(near))
        candidates.append((gb, side_ssd if (has_ssd or has_hdd) else False))

    if not candidates:
        # Safety net for exotic glued spellings the main regex missed.
        for m in re.finditer(r"(?<![\w.])(\d{2,4})\s*(ssd|hdd|nvme)\b", t, re.IGNORECASE):
            candidates.append((int(m.group(1)), m.group(2).lower() != "hdd"))

    if not candidates:
        return StorageNorm(None, stype, ["capacity not stated"])

    notes: list[str] = []
    if stype == "hybrid":
        ssd_side = [c for c in candidates if c[1]]
        chosen = max(ssd_side or candidates)[0]
        notes.append("dual-drive system; using largest same-side capacity for scoring")
    else:
        chosen = max(c[0] for c in candidates)
    return StorageNorm(chosen, stype, notes)


# --------------------------------------------------------------------------- #
# Price parsing (PRD §6.2 "cijena po dogovoru", §17.1 "1.200 KM")
# --------------------------------------------------------------------------- #

_NEGOTIABLE_RE = re.compile(
    r"po\s+dogovoru|negotiable|code\s+dogovora|min\.?\s*cijena|od\s+\d", re.IGNORECASE
)
_FREE_RE = re.compile(r"\b(gratis|besplatno|poklanjam|free)\b", re.IGNORECASE)
_PRICE_NUM_RE = re.compile(r"(\d{1,2}(?:[.\s]\d{3})+|\d{1,6})(?:[.,]\d{1,2})?\s*(km|bam|dem|€|eur|\$)?", re.IGNORECASE)


def normalize_price(text: str | None) -> PriceNorm:
    """Parse a price string into BAM.

    Rules:
      * "1.200 KM" / "1 200KM" / "950 BAM" / "900" → numeric value.
      * "Cijena po dogovoru" → (None, negotiable=True).
      * "Gratis/poklanjam" → (0.0).
      * Values < 20 or > 20000 treated as implausible → invalid_reason set
        (PRD §6.2 unrealistic prices).
    """
    t = clean_text(text)
    if not t:
        return PriceNorm(None, invalid_reason="empty")

    if _FREE_RE.search(t):
        return PriceNorm(0.0)

    if _NEGOTIABLE_RE.search(t) and not re.search(r"\d", _NEGOTIABLE_RE.sub("", t)):
        return PriceNorm(None, negotiable=True)

    m = _PRICE_NUM_RE.search(t)
    if not m:
        return PriceNorm(None, negotiable=bool(_NEGOTIABLE_RE.search(t)),
                         invalid_reason="no number found")

    raw = m.group(1)
    digits = re.sub(r"[^\d]", "", raw)
    # Thousands separators: "1.200" or "1 200" mean 1200, not 1.2 or 1200→ambiguous
    if re.fullmatch(r"\d{1,2}[.\s]\d{3}", raw):
        value = float(digits)
    else:
        value = float(digits)
        # "90,000 KM" style decimal comma already stripped; guard tiny values
        if "." in raw and len(raw.split(".")[-1]) <= 2 and int(digits) > 20000:
            value = float(raw.replace(" ", ""))

    if value < 20:
        return PriceNorm(None, invalid_reason=f"implausibly low ({value})")
    if value > 20000:
        return PriceNorm(None, invalid_reason=f"implausibly high ({value})")
    return PriceNorm(value, negotiable=bool(_NEGOTIABLE_RE.search(t)))


# --------------------------------------------------------------------------- #
# Condition (PRD §6.2 damage keywords, §7 condition field)
# --------------------------------------------------------------------------- #

_DAMAGE_RE = re.compile(
    r"o[šs]te[ćt]|napukl|slomljen|ne\s+radi|neupotrebljiv|polomlj|fali\s+"
    r"|rezervni\s+dijelovi?|za\s+di(el|j)elove|broken|damaged|cracked|not\s+working",
    re.IGNORECASE,
)
_NEW_RE = re.compile(r"\b(novo|nov\s+|new|neo[šs]eno|neraspakirano|sealed)\b", re.IGNORECASE)
_REFURB_RE = re.compile(r"\b(refurbished|renovirano|servisirano|osve[žz]eno|second\s+life)\b", re.IGNORECASE)
_USED_RE = re.compile(r"\b(polo[vw]no|rabljeno|korenjeno|used|preowned|2\s+god|polovan)\b", re.IGNORECASE)


def normalize_condition(*texts: str | None) -> tuple[Condition, bool]:
    """Return (condition, damage_flagged).

    Damage keywords win over everything (PRD §6.2: exclude-damaged profiles
    must catch "kao nov, ali oštećen ekran").
    """
    joined = " ".join(filter(None, (clean_text(x) for x in texts)))
    if not joined:
        return "unknown", False
    if _DAMAGE_RE.search(joined):
        return "damaged", True
    if _REFURB_RE.search(joined):
        return "refurbished", False
    if _NEW_RE.search(joined):
        return "new", False
    if _USED_RE.search(joined):
        return "used", False
    return "unknown", False


# --------------------------------------------------------------------------- #
# OS / screen / battery
# --------------------------------------------------------------------------- #

_OS_RES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"windows?\s*(11|10|8|7|vista)?", re.IGNORECASE), "Windows"),
    (re.compile(r"\bwin\s*(11|10|7)?\b", re.IGNORECASE), "Windows"),
    (re.compile(r"\b(linux|ubuntu|fedora|debian|mint)\b", re.IGNORECASE), "Linux"),
    (re.compile(r"\bmacos\b|\bmac\s+os\b|\bsequoia|sonoma|ventura\b", re.IGNORECASE), "macOS"),
    (re.compile(r"\bdos\b|freedos", re.IGNORECASE), "DOS"),
    (re.compile(r"bez\s+os|no\s+os\b", re.IGNORECASE), "none"),
    (re.compile(r"\bchrome\s*os\b", re.IGNORECASE), "ChromeOS"),
]


def normalize_os(text: str | None) -> str | None:
    t = clean_text(text)
    if not t:
        return None
    for rx, canon in _OS_RES:
        m = rx.search(t)
        if m:
            if canon == "Windows":
                ver = next((g for g in m.groups() if g), None)
                return f"Windows {ver}" if ver else "Windows"
            if canon == "Linux":
                dist = m.group(1)
                return "Linux" if dist.lower() == "linux" else dist.title()
            return canon
    return None


def normalize_screen_inches(text: str | None) -> float | None:
    t = clean_text(text)
    m = re.search(r'\b(\d{2}(?:[.,]\d)?)\s*(?:["”′]|incha?|in\b)', t, re.IGNORECASE)
    if not m:
        m = re.search(r"\b(1[1-8])(?:[.,](\d))?\s*(?:cm)?\s*(?:inca?|inch)\b", t, re.IGNORECASE)
        if not m:
            return None
        val = float(f"{m.group(1)}.{m.group(2)}" if m.group(2) else m.group(1))
    else:
        val = float(m.group(1).replace(",", "."))
    return val if 10.0 <= val <= 20.0 else None


_BATTERY_RE = re.compile(
    r"\bbater[ij]a\b[^.]{0,40}?(\d{1,3})\s*%|"
    r"(\d{1,3})\s*%\s*bateri|baterija\s+(nova|dobro|slabo|loš|los|iživen|izdržava|slab)",
    re.IGNORECASE,
)


def normalize_battery(text: str | None) -> str | None:
    t = clean_text(text)
    if not t:
        return None
    m = _BATTERY_RE.search(t)
    if not m:
        return None
    pct = next((g for g in m.groups() if g and g.isdigit()), None)
    word = next((g for g in m.groups() if g and not g.isdigit()), None)
    if pct:
        p = int(pct)
        if 0 <= p <= 100:
            return f"{p}%"
    if word:
        return word.lower()
    return None


# --------------------------------------------------------------------------- #
# Relative date/time text (PRD §6.1 "posted date"; Bosnian phrasing)
# --------------------------------------------------------------------------- #

_RELATIVE_RES: list[tuple[re.Pattern[str], timedelta]] = [
    (re.compile(r"\bsada\b|\bnow\b", re.IGNORECASE), timedelta(minutes=0)),
    (re.compile(r"\bmaloprije\b|\balittle\s+while\s+ago\b", re.IGNORECASE), timedelta(minutes=15)),
    (re.compile(r"\bdanas\b|\btoday\b", re.IGNORECASE), timedelta(hours=1)),
    (re.compile(r"\bjuc(er|e)\b|\byesterday\b", re.IGNORECASE), timedelta(days=1)),
]

_UNIT_DAYS = {
    "min": 1 / 1440, "minuta": 1 / 1440, "minute": 1 / 1440,
    "sat": 1 / 24, "sati": 1 / 24, "h": 1 / 24, "hour": 1 / 24, "hours": 1 / 24,
    "dan": 1.0, "dana": 1.0, "days": 1.0,
    "sedmica": 7.0, "sedmice": 7.0, "nedjelja": 7.0, "weeks": 7.0,
    "mjesec": 30.0, "mjeseca": 30.0, "month": 30.0,
}

_ABS_DATE_RES = [
    (re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](\d{2,4})\b"), "dmy"),
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "ymd"),
]


def parse_posted_datetime(text: str | None, *, now: datetime | None = None) -> datetime | None:
    """Best-effort conversion of listing date text to a tz-aware UTC datetime.

    Returns None when unparseable — callers then fall back to first_seen_at
    (never crash; PRD §18).
    """
    t = clean_text(text)
    if not t:
        return None
    now = now or _utcnow()

    # Absolute dates
    for rx, order in _ABS_DATE_RES:
        m = rx.search(t)
        if m:
            try:
                a, b, c = (int(g) for g in m.groups())
                if order == "ymd":
                    y, mo, d = a, b, c
                else:
                    y, mo, d = (c if c > 31 else 2000 + c), b, a
                dt = datetime(y, mo, d, tzinfo=_UTC)
                hhmm = re.search(r"\b(\d{1,2}):(\d{2})\b", t)
                if hhmm and int(hhmm.group(1)) < 24:
                    dt = dt.replace(hour=int(hhmm.group(1)), minute=int(hhmm.group(2)))
                return min(dt, _utcnow())  # clock skew guard
            except ValueError:
                continue

    # "prije N <unit>"
    m = re.search(
        r"prije\s+(\d+)\s*(minuta?|min|sati?|sat|dana?|dan|sedmice?|sedmica|nedjelja?|mjeseca?|mjesec)",
        t, re.IGNORECASE,
    )
    if m:
        n = int(m.group(1))
        unit = _UNIT_DAYS.get(m.group(2).lower().rstrip("a"), None)
        if unit:
            return _utcnow() - timedelta(days=n * unit)

    for rx, delta in _RELATIVE_RES:
        if isinstance(delta, timedelta) and rx.search(t):
            return _utcnow() - delta

    # Bare time "Danas 14:32" already handled; ISO fallback
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_UTC)
        return dt
    except ValueError:
        return None


_UTC = timezone.utc  # module-level constant (was defined *after* its uses via a
                     # runtime __import__ hack — NameError-class bug, PRD §18)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


__all__ = [
    "CpuNorm",
    "GpuNorm",
    "PriceNorm",
    "StorageNorm",
    "clean_text",
    "cpu_is_apple_silicon",
    "normalize_battery",
    "normalize_condition",
    "normalize_cpu",
    "normalize_gpu",
    "normalize_os",
    "normalize_price",
    "normalize_ram",
    "normalize_screen_inches",
    "normalize_storage",
    "parse_posted_datetime",
]
