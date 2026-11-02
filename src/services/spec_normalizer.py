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
from dataclasses import dataclass, field
from datetime import datetime, timedelta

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


def clean_text(text: str | None) -> str:
    """Collapse whitespace, drop empty parentheses, trim."""
    if not text:
        return ""
    t = _WS_RE.sub(" ", text.replace("\u00a0", " ")).strip()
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


_CPU_TOKEN_RE = re.compile(
    r"\b(?:"
    r"(?P<intel_ultra>core[\- ]+ultra[\- ]+[579][\- ]?\d{3}[a-z]{0,2})"
    r"|(?P<xeon>xeon[\- ]?[a-z]?\d*[a-z0-9]*)"
    r"|(?P<pentium>pentium[\- ]?\d*[a-z0-9]*)"
    r"|(?P<celeron>celeron[\- ]?\d*[a-z0-9]*)"
    r"|(?P<atom>atom[\- ]?\d*[a-z0-9]*)"
    r"|(?P<ryzen>ryzen[\- ]?[3579][\- ]?\d{4}[a-z]{0,3})"
    r"|(?P<athl>athlon(?:[\- ]+(?:silver|gold|black))?(?:[\- ]?\d{3,4})?)"
    r"|(?P<epyc>epyc[\- ]?\d*[a-z0-9]*)"
    r"|(?P<corei>(?:core[\- ]?)?i[3579][\- ]?\d{4}[a-z]{0,2})"
    r"|(?P<ryshort>[ry]([3579])[\- ]\d{4}[a-z]{0,3})"
    r")\b",
    re.IGNORECASE,
)


def normalize_cpu(text: str | None) -> CpuNorm:
    """Extract & canonicalize a CPU name from free text.

    Returns recognized=False with a raw candidate when something CPU-like was
    seen but didn't match known patterns (PRD §8.3 "flag as unknown hardware").
    """
    t = clean_text(text)
    if not t:
        return CpuNorm(None, False)

    low = t.lower()

    # Apple silicon first — never confusable with PC parts.
    m = re.search(r"\bm([1-4])(?:[\- ](pro|max|ultra))?\b", low)
    if m and ("macbook" in low or "mac" in low or "apple" in low or m.group(2)):
        tier = f"-{m.group(2).title()}" if m.group(2) else ""
        return CpuNorm(f"Apple M{m.group(1)}{tier}", True, "Apple Silicon", None)

    # Core 2 Duo legacy
    if re.search(r"\bcore\s*2\s*duo\b", low):
        return CpuNorm("Intel Core 2 Duo", True, "Intel Core 2 Duo", None)

    for m in _CPU_TOKEN_RE.finditer(t):
        kind = m.lastgroup
        tok = m.group().lower()

        if kind == "intel_ultra":
            mm = re.match(r"core[\- ]+ultra[\- ]+([579])[\- ]?(\d{3})([a-z]{0,2})", tok)
            tier, num, suf = mm.group(1), mm.group(2), mm.group(3)
            canon = f"Intel Core Ultra {tier} {num}{suf.upper()}"
            return CpuNorm(canon, True, f"Intel Core Ultra {tier}", None)

        if kind == "corei":
            mm = re.search(r"i([3579])[\- ]?(\d{4})([a-z]{0,2})", tok)
            tier, num, suf = mm.groups()
            if num.startswith(("10", "11", "12", "13", "14")):
                gen: int | None = int(num[:2])
            elif num[0] in "6789":
                gen = int(num[0])
            else:
                gen = None
            canon = f"Intel Core i{tier}-{num}{suf.upper()}"
            return CpuNorm(canon, True, f"Intel Core i{tier}", gen)

        if kind == "ryzen":
            mm = re.search(r"ryzen[\- ]?([3579])[\- ]?(\d{4})([a-z]{0,3})", tok)
            tier, num, suf = mm.groups()
            canon = f"AMD Ryzen {tier} {num}{suf.upper()}"
            return CpuNorm(canon, True, f"AMD Ryzen {tier}", int(num[0]))

        if kind == "ryshort":
            mm = re.search(r"[ry]([3579])[\- ](\d{4})([a-z]{0,3})", tok)
            tier, num, suf = mm.groups()
            canon = f"AMD Ryzen {tier} {num}{suf.upper()}"
            return CpuNorm(canon, True, f"AMD Ryzen {tier}", int(num[0]))

        if kind in ("pentium", "celeron", "atom", "xeon", "epyc"):
            word = {"xeon": "Intel Xeon", "epyc": "AMD EPYC",
                    "pentium": "Intel Pentium", "celeron": "Intel Celeron",
                    "atom": "Intel Atom"}[kind]
            rest = re.sub(r"^(?:" + kind + r")[\- ]*", "", tok).strip()
            rest = re.sub(r"(?i)\b(n|g|i)?(\d{2,4}[a-z]{0,2})\b", lambda mm: (mm.group(1) or "").upper() + mm.group(2), rest)
            return CpuNorm(f"{word} {rest}".strip(), True, word, None)

        if kind == "athl":
            mm = re.search(r"athlon(?:[\- ]+(silver|gold|black))?(?:[\- ]?(\d{3,4}))?", tok)
            tier_word = (mm.group(1) or "").title()
            num = mm.group(2) or ""
            canon = " ".join(x for x in ["AMD Athlon", tier_word, num] if x)
            return CpuNorm(canon, True, "AMD Athlon", None)

    # Bare series mention without a model number ("Intel i5", "Ryzen 7").
    bare = [
        (r"\bcore[\- ]?ultra[\- ]?([579])\b", "Intel Core Ultra \1", "Intel Core Ultra"),
        (r"\bi([3579])\b", "Intel Core i\1", "Intel Core i"),
        (r"\b(?:amd[\- ]+)?ryzen[\- ]?([3579])\b", "AMD Ryzen \1", "AMD Ryzen"),
        (r"\bpentium\b", "Intel Pentium", "Intel Pentium"),
        (r"\bceleron\b", "Intel Celeron", "Intel Celeron"),
        (r"\bathlon\b", "AMD Athlon", "AMD Athlon"),
        (r"\bxeon\b", "Intel Xeon", "Intel Xeon"),
    ]
    for rx, tmpl, family in bare:
        m = re.search(rx, low)
        if m:
            groups = [g for g in m.groups()]
            canon = re.sub(
                r"\\(\d)",
                lambda mm: groups[int(mm.group(1)) - 1] or "",
                tmpl,
            )
            canon = re.sub(r"\s+", " ", canon).strip()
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
# GPU normalization
# --------------------------------------------------------------------------- #

_RADEON_RX_RE = re.compile(r"\bradeon\s+rx\s*(\d{3,4})\s*(xt|m|laptop)?\b", re.IGNORECASE)
_RADEON_VEGA_RE = re.compile(r"\bvega\s*(\d{2,3})\b", re.IGNORECASE)
_INTEGRADED_RE = re.compile(
    r"\b(intel\s+(?:hd|uhd|iris(?:\s?xe)?|arc)\s*[a-z0-9]*|"
    r"uhd\s+graphics|hd\s+graphics\s*\d*|iris\s+xe(?:\s+graphics)?|"
    r"radeon\s+(?:vega|r\d{2,3})\s*graphics|asus\s+nvidia)\b",
    re.IGNORECASE,
)


def normalize_gpu(text: str | None) -> GpuNorm:
    """Canonicalize a GPU name; distinguish integrated vs dedicated vs absent.

    Absence of any GPU mention → (None, recognized=False, is_dedicated=None):
    the caller must treat this as *unknown*, not as "no GPU" (PRD §8.3).
    """
    t = clean_text(text)
    if not t:
        return GpuNorm(None, False, None)

    # Dedicated NVIDIA RTX/GTX (normalize spacing: "RTX3050" → RTX 3050)
    squished = re.sub(r"(?i)\b(rtx|gtx)\s*(\d{3,4})", r"\1 \2", t)
    m = re.search(r"\brtx\s*(\d{3,4})\s*(ti|super)?\b", squished, re.IGNORECASE)
    if m:
        model = m.group(1)
        variant = (m.group(2) or "").title()
        suffix = " Laptop" if "laptop" not in squished.lower() and "mobile" not in squished.lower() else ""
        canonical = f"NVIDIA GeForce RTX {model}{' ' + variant if variant else ''}{suffix}"
        return GpuNorm(canonical, True, True, f"RTX {model[:2]}0")

    m = re.search(r"\bgtx\s*(\d{3,4})\s*(ti|max)?\b", squished, re.IGNORECASE)
    if m:
        model, variant = m.group(1), (m.group(2) or "").title()
        canonical = f"NVIDIA GeForce GTX {model}{' ' + variant if variant else ''} Laptop"
        return GpuNorm(canonical, True, True, f"GTX {model}")

    m = _RADEON_RX_RE.search(squished)
    if m:
        model, variant = m.group(1), (m.group(2) or "")
        canonical = f"AMD Radeon RX {model}{' ' + variant.upper() if variant else ''}"
        return GpuNorm(canonical, True, True, f"RX {model}")

    m = re.search(r"\bquadro\s+([a-z0-9 ]{2,12})\b", squished, re.IGNORECASE)
    if m:
        return GpuNorm(f"NVIDIA Quadro {m.group(1).strip().upper()}", True, True, "Quadro")

    # Integrated graphics explicitly named
    m = _INTEGRADED_RE.search(t)
    if m:
        raw = clean_text(m.group(0)).title().replace("Iris Xe", "Iris Xe")
        canonical = raw if raw.lower().startswith("intel") else f"Intel {raw}" if "hd " in raw.lower() or "uhd" in raw.lower() else raw
        return GpuNorm(canonical, True, False, canonical)

    m = _RADEON_VEGA_RE.search(t)
    if m:
        return GpuNorm(f"AMD Vega {m.group(1)} (integrated)", True, False, "Vega")

    # "dedicated gpu"/"dual graphics" hints without a model
    low = t.lower()
    if re.search(r"\bdedicirana|dedicated\s+gpu\b|\beksterna\s+grafika\b", low):
        return GpuNorm(None, True, True)
    if re.search(r"\bintegr(i|is)ran(a|o)\b|integrated\s+graphics", low):
        return GpuNorm(None, True, False)

    return GpuNorm(None, False, None)


# --------------------------------------------------------------------------- #
# RAM / storage (PRD §8.2 examples: "16GB DDR4" → ram_gb=16)
# --------------------------------------------------------------------------- #

_RAM_RE = re.compile(
    r"\b(\d{1,3})\s*(?:gb|g)\b(?![b/s])[^,.;)]{0,14}?\b(ddr[345]lp?|ddr[345]|lpddr[345]x?)?\b",
    re.IGNORECASE,
)
_RAM_WORD_RE = re.compile(r"\b(?:ram|memori[jy]e?)\s*[:\-]?\s*(\d{1,3})\s*(?:gb|g)?\b", re.IGNORECASE)
_STORAGE_CAPACITY_RE = re.compile(
    r"\b(\d{2,4})\s*(tb|gb|terabajta?|gigabajta?)?\b(?!\s*(?:ram|ddr))", re.IGNORECASE
)
_SSD_RE = re.compile(r"\b(ssd|nvme|m[.\-]?2|sata\s*ssd|pcie)\b", re.IGNORECASE)
_HDD_RE = re.compile(r"\b(hdd|seagate|toshiba\s*(?:laptop)?\s*h[dk]?d|hard\s*(?:drive|disk)|mecani[sš]ki)\b", re.IGNORECASE)


def normalize_ram(text: str | None) -> int | None:
    """Return RAM size in GB, or None. Ignores storage numbers via heuristics."""
    t = clean_text(text)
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
        # Skip matches glued to storage words ("512GB SSD")
        tail = t[m.end(): m.end() + 12].lower()
        head = t[max(0, m.start() - 12): m.start()].lower()
        if "ssd" in tail or "hdd" in tail or "nvme" in tail or "storage" in tail:
            continue
        if "ssd" in head or "hdd" in head:
            continue
        val = int(m.group(1))
        # Plausible RAM sizes are powers of two between 1 and 192.
        if val in (1, 2, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192):
            best = max(best or 0, val)
    return best


def normalize_storage(text: str | None) -> StorageNorm:
    """Extract capacity (GB) + type from messy text.

    Handles "512SSD", "1TB NVMe", "256 gb m.2 ssd + 1TB HDD" (hybrid → takes
    the SSD side for scoring, notes the combo), "1000gigabajta".
    """
    t = clean_text(text)
    if not t:
        return StorageNorm(None, None)

    has_ssd = bool(_SSD_RE.search(t))
    has_hdd = bool(_HDD_RE.search(t))
    stype = "hybrid" if (has_ssd and has_hdd) else ("SSD" if has_ssd else ("HDD" if has_hdd else None))

    candidates: list[tuple[int, bool]] = []  # (gb, is_ssd_side)
    for m in _STORAGE_CAPACITY_RE.finditer(t):
        num = int(m.group(1))
        unit = (m.group(2) or "").lower()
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
        # "512SSD" with no space
        m = re.search(r"\b(\d{2,4})\s*(ssd|hdd|nvme)\b", t, re.IGNORECASE)
        if m:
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


_UTC = __import__("datetime").timezone.utc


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
