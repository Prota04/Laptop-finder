"""CPU and GPU benchmark scores: every hardware score comes from here.

Scores are on a 0-100 laptop scale: PassMark's CPU Mark and G3D Mark, scaled
against a top mobile flagship (see ``scripts/update_benchmarks.py``). They
are approximations by design, so the Scoring Engine lowers a deal's
confidence a little for each (PRD §6.6, §12): less for a listed model than
for an estimate.

Three sources per kind (cpu/gpu), tried in order:

  1. ``*_EXACT_SCORES`` — figures set by hand (tier ``exact``). They win over
     the dataset, so a wrong or missing figure is fixed here. Today they
     cover parts PassMark lists no figure for (Apple's GPUs, Radeon Vega 7).
  2. ``data/benchmarks.json`` — thousands of PassMark figures, read once per
     process (tier ``exact``). Without the file, scoring carries on with the
     other two sources.
  3. an estimate (tier ``family``). A CPU's is the figure of the listed chip
     its name most likely means, or else of the closest one (see
     :func:`_closest_cpu`); without one, and for a GPU, it comes from the
     family, generation and power class ("core i5", 11th gen, H-series …).
     An old i7 must come out below a newer i5 (PRD §3.2, §10).

Both lists use one spelling of a part's name, :func:`benchmark_key`, for
PassMark's names and the app's alike. No network, no scoring logic.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping

__all__ = [
    "HardwareKind",
    "BenchmarkMatch",
    "BenchmarkDataset",
    "NameKey",
    "CPU_EXACT_SCORES",
    "GPU_EXACT_SCORES",
    "DEFAULT_DATASET_PATH",
    "benchmark_key",
    "benchmark_score",
    "dataset",
    "laptop_cpu_ceilings",
    "load_dataset",
    "lookup_keys",
    "misnamed_keys",
    "name_key",
    "use_dataset",
]

log = logging.getLogger(__name__)

HardwareKind = Literal["cpu", "gpu"]

#: The PassMark dataset written by ``scripts/update_benchmarks.py``.
DEFAULT_DATASET_PATH = Path(__file__).resolve().parents[2] / "data" / "benchmarks.json"


@dataclass(frozen=True)
class BenchmarkMatch:
    """A hit in the benchmark lists."""

    score: float                 # internal 0-100 performance scale
    matched_key: str             # key that produced the score (audit trail)
    tier: Literal["exact", "family"]


# --------------------------------------------------------------------------- #
# Lookup keys: one spelling for PassMark's names and the app's own
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class NameKey:
    """A hardware name reduced to its lookup key.

    ``laptop_build``: PassMark's entry for a chip's laptop build ("Apple A18
    Pro (MacBook Neo)"). ``qualified``: a qualifier the app's names never carry
    was dropped (PRO, core count, memory size), so the entry is one variant
    of the model. The sync script prefers laptop builds, then plain entries.
    """

    key: str
    laptop_build: bool = False
    qualified: bool = False


_MARKS_RE = re.compile(r"\((?:r|tm|c)\)|[®™©]", re.IGNORECASE)
_LAPTOP_WORDS_RE = re.compile(r"\blaptop gpu\b|\(mobile\)|\bmobile\b|\blaptop\b|\bnotebook\b")
_MAX_Q_RE = re.compile(r"\bwith max-q design\b|\bmax-q(?: design)?\b")
_GPU_VENDOR_WORDS = frozenset({"nvidia", "amd", "ati", "intel"})
_GPU_VENDOR_BY_FAMILY: tuple[tuple[str, str], ...] = (
    (r"^(?:geforce|quadro|rtx|gtx|titan|tesla|grid|nvs|mx\d|t\d{3,4}\b)", "nvidia"),
    (r"^(?:radeon|firepro|vega\b|rx\b)", "amd"),
    (r"^(?:iris|u?hd\b|arc\b)", "intel"),
)
LAPTOP_GPU = "laptop gpu"
MAX_Q = "max-q"


def _clean(name: str) -> str:
    return re.sub(r"\s+", " ", _MARKS_RE.sub(" ", name).lower()).strip()


def _cpu_name_key(s: str) -> NameKey:
    laptop = qualified = False
    s = re.sub(r"@.*$", " ", s)                      # "@ 1.60GHz"
    for inner in re.findall(r"\(([^)]*)\)", s):
        if re.search(r"macbook|laptop|notebook|mobile", inner):
            laptop = True
        else:
            qualified = True
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\s(?:with|w/)\s.*$", " ", s)         # "w/ Radeon 780M Graphics": its built-in GPU
    s = re.sub(r"^arm\s+", "", s)
    if s.startswith("apple"):                         # "Apple M1 8 Core 3200 MHz"
        s, n = re.subn(r"\b\d+[\s-]core\b|\b\d+\s?mhz\b", " ", s)
        qualified |= n > 0
    if s.startswith("amd"):                           # "Ryzen 5 PRO 5650U" is a 5650U to the app
        s, n = re.subn(r"\bpro\b", " ", s)
        qualified |= n > 0
        s = s.replace("max+", "max")
    s = re.sub(r"\bintel pentium (?:silver|gold)\b", "intel pentium", s)
    s = re.sub(r"\b(?:cpu|apu|processor)\b", " ", s)
    # Ads say "Intel N4500" for the Celeron N4500, "Intel N305" for the Core i3-N305.
    s = re.sub(r"^\s*intel (?:celeron|pentium|core i3-?)\s*(n\d{3,4}[a-z]?)\b", r"intel \1", s)
    s = re.sub(r"\s+-\s+qualcomm\s+\w*\s*$|\bqualcomm oryon\b", " ", s)
    s = re.sub(r"\s+-\s+", " ", s)                    # "Snapdragon X Elite - X1E-78-100"
    s = re.sub(r"\b(x[12][a-z]?)-(\d{2})-(\d{3})\b", r"\1\2\3", s)  # X1E-78-100 = X1E78100
    s = re.sub(r"^\s*snapdragon\b", "qualcomm snapdragon", s)
    s = re.sub(r"\bcore2\b", "core 2", s)
    s = re.sub(r"\s+(v\d)\b", r"\1", s)               # "Xeon E3-1505M v5"
    return NameKey(re.sub(r"\s+", " ", s).strip(), laptop, qualified)


def _gpu_name_key(s: str) -> NameKey:
    laptop = bool(_LAPTOP_WORDS_RE.search(s))
    s = _LAPTOP_WORDS_RE.sub(" ", s)
    max_q = bool(_MAX_Q_RE.search(s))
    s = _MAX_Q_RE.sub(" ", s)
    s, parens = re.subn(r"\([^)]*\)", " ", s)
    s, sizes = re.subn(r"\b\d{1,2}\s?gb\b", " ", s)  # "RTX 3050 6GB Laptop GPU"
    s = re.sub(r"\bada generation\b", "ada", s)
    s, gpu_word = re.subn(r"\bgpu\b", " ", s)        # "Intel Arc GPU" beside "Intel Arc"
    words = s.split()
    vendor = ""
    while words and words[0] in _GPU_VENDOR_WORDS:
        vendor = words.pop(0)
    words = [w for w in words if w != "graphics"] or words
    s = " ".join(words)
    s, rx_vega = re.subn(r"\brx vega\b", "vega", s)  # "Radeon RX Vega 8" is the Vega 8
    vendor = next((v for pattern, v in _GPU_VENDOR_BY_FAMILY if re.match(pattern, s)), vendor)
    suffix = MAX_Q if max_q else LAPTOP_GPU if laptop else ""
    key = " ".join(x for x in (vendor, s, suffix) if x)
    return NameKey(key, qualified=bool(parens or sizes or gpu_word or rx_vega))


def name_key(kind: HardwareKind, name: str | None) -> NameKey | None:
    """``name`` (a PassMark entry or the app's own name for a part) reduced to
    its lookup key, e.g. "Intel Core i5-1235U @ 1.30GHz" -> "intel core
    i5-1235u", "GeForce RTX 4060 Laptop GPU" and "NVIDIA GeForce RTX 4060
    Laptop" -> "nvidia geforce rtx 4060 laptop gpu". ``None`` for an empty name."""
    if not name or not name.strip():
        return None
    s = _clean(name)
    found = _cpu_name_key(s) if kind == "cpu" else _gpu_name_key(s)
    return found if found.key else None


def benchmark_key(kind: HardwareKind, name: str | None) -> str | None:
    """The key ``name`` is looked up under, in ``data/benchmarks.json`` and in
    the ``*_EXACT_SCORES`` overrides alike."""
    found = name_key(kind, name)
    return found.key if found else None


_NO_ENDING_RE = re.compile(
    r"intel core i[3579]-\d{4,5}|intel core [3579] [12]\d0|amd ryzen [3579] \d{4}|intel (?:celeron|pentium) \d{4}"
)
_LAPTOP_ENDINGS = ("u", "m", "g7", "g4", "g1", "h", "hs", "hq", "mq", "hx", "p", "y")


def lookup_keys(kind: HardwareKind, key: str) -> tuple[str, ...]:
    """Keys tried for ``key``, best first. Every GPU in a laptop ad is a laptop
    part, so its laptop entry comes first. Then the plain entry: usually a GPU
    sold only for laptops (GTX 1650 Ti, MX450), else the desktop card, a little
    faster. The low-power Max-Q build comes last.
    A "Quadro T1200" is also tried as the "NVIDIA T1200" it was sold as, and a
    "Radeon RX 540X" as the RX 540 it renames. "RTX 2000" is the RTX 2000 Ada.
    A CPU named without its ending ("Core 5 120", "Ryzen 5 5500", "i5-1235") is
    the laptop chip of that number, the commonest first, not the desktop one.
    A Snapdragon X code differs from the listed one in its last digit only.
    The list has "GeForce GT 750M", "Core Ultra 9 290HX Plus" and "RTX PRO 1000
    Blackwell Generation" for names ads and the app shorten."""
    if kind == "cpu":
        if re.fullmatch(r"intel core ultra \d \d{2}0hx", key):
            return key, f"{key} plus"
        if _NO_ENDING_RE.fullmatch(key):
            return (*(key + ending for ending in _LAPTOP_ENDINGS), key)
        m = re.fullmatch(r"(qualcomm snapdragon x\d? .*\d{2})1\d{2}", key)
        return (key, f"{m.group(1)}100") if m else (key,)
    base = key.removesuffix(f" {LAPTOP_GPU}").removesuffix(f" {MAX_Q}")
    bases = [base]
    m = re.fullmatch(r"nvidia quadro (t\d{3,4})", base)
    if m:
        bases.append(f"nvidia {m.group(1)}")
    m = re.fullmatch(r"nvidia quadro rtx (500|1000|2000|3500)", base)  # there is no such Quadro
    if m:
        bases = [f"nvidia rtx {m.group(1)} ada"]
    m = re.fullmatch(r"(amd radeon rx 5[4-8]0)x", base)
    if m:
        bases.append(m.group(1))
    m = re.fullmatch(r"nvidia geforce (\d{3}m)", base)
    if m:
        bases.append(f"nvidia geforce gt {m.group(1)}")
    if re.fullmatch(r"nvidia rtx pro \d{3,4}", base):
        bases.append(f"{base} blackwell generation")
    return tuple(k for b in bases for k in (f"{b} {LAPTOP_GPU}", b, f"{b} {MAX_Q}"))


_ENDING_RE = re.compile(r"(?<=\d)[a-z]+\d?$")
_TIER_RE = re.compile(r"(intel core (?:ultra )?i?|amd ryzen (?:ai )?)[3579]([ -].+)")
#: Numbers that name a desktop chip when they stand alone.
_DESKTOP_RE = re.compile(r"intel core i\d-\d+|intel core (?:ultra )?\d [12]\d\d|amd ryzen \d \d{4}")


def misnamed_keys(key: str) -> tuple[list[str], list[str]]:
    """Keys of the laptop chips a CPU name in no list may stand for, best
    first: those of its number with another ending ("i7-7700QH", "Ultra 7
    355U"), and those of its number in another tier ("i7-7200U" for the
    i5-7200U)."""
    number = [
        k for k in lookup_keys("cpu", _ENDING_RE.sub("", key)) if k != key and not _DESKTOP_RE.fullmatch(k)
    ]
    tiers = [
        f"{m.group(1)}{tier}{m.group(2)}"
        for m in map(_TIER_RE.fullmatch, (key, *number)) if m for tier in "5739"
    ]
    return number, [k for k in tiers if k != key and k not in number]


# --------------------------------------------------------------------------- #
# Figures set by hand: they win over data/benchmarks.json
#
# Keys are benchmark_key() of the name the deal page shows, e.g.
# "Apple M1 GPU" -> "apple m1", "AMD Radeon Graphics" -> "amd radeon".
# --------------------------------------------------------------------------- #

CPU_EXACT_SCORES: dict[str, float] = {}

#: PassMark lists none of these. They are the figures of the earlier built-in
#: table, moved onto the PassMark scale by the fit over the 120 GPUs both
#: list (new = 1.04 x old^0.95). Integrated parts sit low by design.
GPU_EXACT_SCORES: dict[str, float] = {
    # --- Apple silicon (base chips per their usual core count) ---
    "apple m1": 22.8,
    "apple m1 pro": 38.3,
    "apple m1 max": 50.3,
    "apple m2": 27.7,
    "apple m2 pro": 43.9,
    "apple m2 max": 55.0,
    "apple m3": 32.6,
    "apple m3 pro": 43.9,
    "apple m3 max": 61.3,
    "apple m4": 35.9,
    "apple m4 pro": 50.3,
    "apple m4 max": 66.0,
    "apple m5": 40.7,
    "apple m5 pro": 56.6,
    "apple m5 max": 70.7,
    # The M5's figure x (Geekbench Metal M6 89,357 / M5 72,805) ^ 0.85, the scale's exponent.
    "apple m6": 48.4,
    # The MacBook Neo's: the M1's figure x (Metal 31,300 / 31,800) ^ 0.85.
    "apple a18 pro": 22.5,
    # --- integrated graphics named without a model, and Vega 7 ---
    "amd radeon": 10.9,
    "amd radeon vega": 10.1,
    "amd radeon vega 7": 10.1,
    "intel hd": 3.9,
    "intel iris": 7.4,
    "intel iris pro": 8.3,
    # --- Intel's shared names, by the number of graphics units ---
    # PassMark lists the same design by size for desktops: 16, 24 and 32 units
    # (UHD 710, 730, 750) score 6.3, 8.1 and 9.4, and the 80 or 96 of an Iris
    # Xe 13.6. The laptop parts between them lie on the line through those.
    "intel uhd 16eu": 6.3,
    "intel uhd 32eu": 9.4,
    "intel uhd 48eu": 10.9,
    "intel uhd 64eu": 12.1,
    # The previous design, 32 units: from the 48 and 64 of an Iris Plus (9.9).
    "intel uhd g1": 7.2,
    # Low-power chips: 16 or 24 units at about half the clock, and 32 at full
    # clock on one memory channel. Rough figures.
    "intel uhd n-series": 4.9,
    "intel uhd n-series 32eu": 7.0,
    # Four Xe cores are PassMark's "Intel Graphics", and eight its "Intel Arc
    # Graphics" (25.8); the others follow the same step per core, those of the
    # third generation from the Arc B390's 12 (39.3).
    "intel 3xe": 13.8,
    "intel 4xe": 16.6,
    "intel 1xe3": 8.1,
    "intel 2xe3": 12.6,
    "intel 4xe3": 19.5,
    # --- where PassMark's order contradicts Blender's benchmark and the parts' own specs ---
    # (medians from opendata.blender.org, Blender 4.5, December 2026)
    # An RTX 3050 renders 14% slower than the 3050 Ti (43.2), not faster.
    "nvidia geforce rtx 3050 laptop gpu": 40.4,
    # An Arc 140T is a 130T (28.0) with one more core. PassMark's "Arc Pro"
    # entries of the same two chips have them 6% apart, the right way round.
    "intel arc 140t": 29.8,
    # The 680M's 12 cores are not a mere 20% faster than the 660M's six: across
    # versions Blender has it at 76% of the 780M (30.6).
    "amd radeon 680m": 24.7,
    # --- Intel Arc (dedicated) ---
    "intel arc a350m": 29.4,
    "intel arc a550m": 40.7,
}


# --------------------------------------------------------------------------- #
# data/benchmarks.json
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class BenchmarkDataset:
    """The PassMark figures, by :func:`benchmark_key`."""

    cpus: Mapping[str, float] = field(default_factory=dict)
    gpus: Mapping[str, float] = field(default_factory=dict)
    meta: Mapping[str, Any] = field(default_factory=dict)

    def table(self, kind: HardwareKind) -> Mapping[str, float]:
        return self.cpus if kind == "cpu" else self.gpus


def _valid_score(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0.0 <= value <= 100.0


def load_dataset(path: Path | str | None = None) -> BenchmarkDataset:
    """Read the dataset at ``path`` (default :data:`DEFAULT_DATASET_PATH`).

    Never raises: a missing or malformed file logs a warning and gives an
    empty dataset, so hardware is scored from the overrides and estimates
    alone. Entries that are not a 0-100 number are skipped.
    """
    path = Path(path) if path is not None else DEFAULT_DATASET_PATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        log.warning("benchmark dataset %s not found: hardware scores are estimates only "
                    "(run scripts/update_benchmarks.py)", path)
        return BenchmarkDataset()
    except (OSError, ValueError) as exc:
        log.warning("benchmark dataset %s unreadable (%s): hardware scores are estimates only", path, exc)
        return BenchmarkDataset()
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), dict) for k in ("cpus", "gpus")):
        log.warning("benchmark dataset %s has no \"cpus\" and \"gpus\" tables: "
                    "hardware scores are estimates only", path)
        return BenchmarkDataset()
    tables: list[Mapping[str, float]] = []
    skipped = 0
    for section in ("cpus", "gpus"):
        good = {k: float(v) for k, v in raw[section].items() if isinstance(k, str) and _valid_score(v)}
        skipped += len(raw[section]) - len(good)
        tables.append(MappingProxyType(good))
    if skipped:
        log.warning("benchmark dataset %s: skipped %d entries that are not a 0-100 score", path, skipped)
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    return BenchmarkDataset(tables[0], tables[1], MappingProxyType(dict(meta)))


_dataset: BenchmarkDataset | None = None
_dataset_path: Path | None = None
_dataset_lock = threading.Lock()


def dataset() -> BenchmarkDataset:
    """The dataset in use, read on first use and kept for the process."""
    global _dataset
    if _dataset is None:
        with _dataset_lock:
            if _dataset is None:
                _dataset = load_dataset(_dataset_path)
    return _dataset


def use_dataset(source: BenchmarkDataset | Path | str | None) -> None:
    """Score from ``source`` from now on: a dataset, a file (read on next use),
    or ``None`` for the default file. For tests and tools."""
    global _dataset, _dataset_path
    with _dataset_lock:
        if isinstance(source, BenchmarkDataset):
            _dataset, _dataset_path = source, None
        else:
            _dataset, _dataset_path = None, (Path(source) if source is not None else None)


# --------------------------------------------------------------------------- #
# Estimates for models missing from both lists
#
# Medians of PassMark's figures (Dec 2026 lists) for each family, on the same
# 0-100 scale.
# --------------------------------------------------------------------------- #

#: A mid-range low-power i5 of each generation; other tiers are scaled from it.
_INTEL_I5_U_BY_GEN = {1: 4.5, 2: 7.0, 3: 9.5, 4: 10.5, 5: 11.0, 6: 13.0, 7: 15.0, 8: 22.5,
                      9: 23.0, 10: 24.0, 11: 32.0, 12: 41.5, 13: 42.0, 14: 43.0}
_INTEL_TIER = {"3": 0.70, "5": 1.0, "7": 1.10, "9": 1.30}
#: H-class chips draw (and deliver) more than the U-class baseline; Intel's
#: H parts add more cores than AMD's.
_INTEL_POWER = {"hx": 2.0, "h": 1.5, "p": 1.4, "y": 0.7}
_RYZEN_5_U_BY_SERIES = {1: 20.0, 2: 24.0, 3: 26.0, 4: 40.0, 5: 46.0, 6: 52.0, 7: 51.0, 8: 60.0, 9: 62.0}
_RYZEN_TIER = {"3": 0.70, "5": 1.0, "7": 1.20, "9": 1.30}
_RYZEN_POWER = {"hx": 1.5, "h": 1.1}
#: Up to the 6000 series an HX is an H; from the 7045HX on, a desktop chip.
_RYZEN_DESKTOP_HX_FROM = 7
#: Generation assumed when the ad names only the family ("Intel Core i5").
_ASSUMED_INTEL_GEN = 8
_ASSUMED_RYZEN_SERIES = 4
#: Core Ultra: the series 1 H part of each tier, then by series and power
#: class. From series 3 on, the U-class parts have no letter ("Ultra 5 325").
_ULTRA = {"5": 64.0, "7": 75.0, "9": 85.0}
_ULTRA_SERIES = {1: 1.0, 2: 1.25, 3: 1.30}
_ULTRA_SUFFIX = {"u": 0.69, "v": 0.65, "hx": 1.20}
_ULTRA_NO_SUFFIX = 0.66
#: Plain Core 3/5/7/9 (100U, 120U, 210H): the U-class part.
_CORE_SERIES = {"3": 41.0, "5": 45.0, "7": 47.0, "9": 53.5}
_RYZEN_AI = {"5": 59.0, "7": 68.0, "9": 97.0}
_RYZEN_AI_MAX = 97.0

_CPU_WORDS: tuple[tuple[str, float], ...] = (
    (r"core 2 (?:duo|quad)", 4.0),
    (r"atom", 3.7),
    (r"celeron n5", 15.5),
    (r"celeron", 5.2),
    (r"pentium (?:silver )?n[56]", 12.0),
    (r"pentium", 6.3),
    (r"athlon gold", 15.0),
    (r"athlon", 13.0),
    (r"xeon w", 51.0),
    (r"xeon", 27.0),
    (r"amd a(?:4|6)\b", 6.0),
    (r"amd a(?:8|9|10|12)\b", 10.5),
    (r"amd e[12]\b", 3.5),
    (r"core m[357]?", 9.5),
    (r"snapdragon x2", 79.0),
    (r"snapdragon x elite", 67.0),
    (r"snapdragon x plus", 61.0),
    (r"snapdragon x", 52.5),
    (r"snapdragon c", 23.5),
    (r"snapdragon", 19.0),
)


#: A CPU name apart: its family and tier, its number, its ending.
_CPU_PARTS_RE = re.compile(
    r"(intel core (?:ultra x?|i?)[3579][ -]|intel core m\d?-|intel (?:celeron |pentium |n)"
    r"|amd ryzen (?:ai )?[3579] (?:hx )?|amd (?:a\d+|e\d)-)(\d{3,5})([a-z]*(?:(?<=g)\d)?)"
)


def _closest_cpu(key: str, listed: Mapping[str, float]) -> str | None:
    """The listed laptop chip closest to CPU ``key``, which is in no list: the
    one its name is a slip for (:func:`misnamed_keys`), or the one of its
    family, tier, generation and power class with the nearest number. A
    different ending counts first when the ad's is none laptop chips have,
    and last when it is a real one: a "250H" is not a slow 250U.

    Tried on the listed laptop chips, each left out in turn, it halves the
    median miss of :func:`_estimate_cpu`'s formula.
    """
    number, tiers = misnamed_keys(key)
    m = _CPU_PARTS_RE.fullmatch(key)
    near = _nearest_number(*m.groups(), listed) if m else []
    real_ending = m is not None and bool(m.group(3)) and bool(_LAPTOP_ENDING_RE.fullmatch(m.group(3)))
    order = (*tiers, *near, *number) if real_ending else (*number, *tiers, *near)
    return next((k for k in order if k in listed), None)


def _nearest_number(start: str, digits: str, ending: str, listed: Mapping[str, float]) -> list[str]:
    """The keys in ``listed`` of one kind with this CPU, the nearest number first."""

    def series(number: str) -> tuple[int, Any]:
        return len(number), _intel_generation(number) if start.startswith("intel core i") else number[0]

    def power(letters: str) -> str:
        return next((p for p in ("hx", "h") if letters.startswith(p)), letters[:1])

    # "i7-8566": a laptop chip that lost its ending, most likely a low-power one.
    any_ending = not ending and bool(_DESKTOP_RE.fullmatch(start + digits))
    found = []
    for k in listed:
        if not k.startswith(start) or _DESKTOP_RE.fullmatch(k):
            continue
        o = _CPU_PARTS_RE.fullmatch(k)
        if o is None or o.group(1) != start or not _LAPTOP_ENDING_RE.fullmatch(o.group(3)):
            continue
        theirs = power(o.group(3))
        if series(o.group(2)) == series(digits) and (theirs not in ("h", "hx") if any_ending else theirs == power(ending)):
            found.append((abs(int(o.group(2)) - int(digits)), k))
    return [k for _, k in sorted(found)]


def _power_factor(suffix: str, table: Mapping[str, float]) -> float:
    s = suffix.lower()
    return next((factor for prefix, factor in table.items() if s.startswith(prefix)), 1.0)


def _intel_generation(num: str) -> int | None:
    if len(num) == 3:
        return 1
    if len(num) == 5 or num[:2] in ("10", "11", "12", "13", "14"):
        return int(num[:2])
    return int(num[0])


def _estimate_cpu(low: str) -> tuple[float, str] | None:
    m = re.search(r"\bcore ultra ([579])(?: (\d)\d{2}([a-z]*))?", low)
    if m:
        score = _ULTRA[m.group(1)]
        if m.group(2):
            series, suffix = int(m.group(2)), m.group(3)
            score *= _ULTRA_SERIES.get(series, _ULTRA_SERIES[3])
            score *= _ULTRA_NO_SUFFIX if series >= 3 and not suffix else _ULTRA_SUFFIX.get(suffix, 1.0)
        return score, f"core ultra {m.group(1)}"
    m = re.search(r"\bcore i([3579])(?:[\s-](\d{3,5})([a-z]*)\w*| (\d{1,2})(?:st|nd|rd|th) gen)?", low)
    if m:
        num, suffix, stated = m.group(2), m.group(3) or "", m.group(4)
        gen = _intel_generation(num) if num else int(stated) if stated else _ASSUMED_INTEL_GEN
        base = _INTEL_I5_U_BY_GEN[max(1, min(gen or _ASSUMED_INTEL_GEN, 14))]
        return (base * _INTEL_TIER[m.group(1)] * _power_factor(suffix, _INTEL_POWER),
                f"core i{m.group(1)} gen {gen}")
    m = re.search(r"\bcore ([3579]) (\d)\d{2}([a-z]*)", low)
    if m:
        return _CORE_SERIES[m.group(1)] * _power_factor(m.group(3), _INTEL_POWER), f"core {m.group(1)}"
    m = re.search(r"\bintel core ([357])$", low)
    if m:  # no model number: assume the common low-power U part
        return _CORE_SERIES[m.group(1)], f"core {m.group(1)}"
    if "ryzen ai max" in low:
        return _RYZEN_AI_MAX, "ryzen ai max"
    m = re.search(r"\bryzen ai(?: ([579]))?", low)
    if m:
        return _RYZEN_AI[m.group(1) or "7"], "ryzen ai"
    m = re.search(r"\bryzen(?: ([3579]))?(?: (\d)(\d{2,3})([a-z]*))?", low)
    if m:
        tier = m.group(1) or "5"
        series = int(m.group(2)) if m.group(2) else _ASSUMED_RYZEN_SERIES
        if m.group(3) and len(m.group(3)) == 2:  # "Ryzen 7 250": 2025 names for the 8000 series
            series = 8
        base = _RYZEN_5_U_BY_SERIES[max(1, min(series, 9))]
        suffix = m.group(4) or ""
        if suffix.startswith("hx") and series < _RYZEN_DESKTOP_HX_FROM:
            suffix = "h"
        return (base * _RYZEN_TIER[tier] * _power_factor(suffix, _RYZEN_POWER),
                f"ryzen {tier} series {series}")
    for pattern, score in _CPU_WORDS:
        if re.search(rf"\b{pattern}", low):
            return score, pattern
    return None


_LAPTOP_CPU_SUFFIX = r"(?:u|y|h|hs|hx|hk|hq|hl|p|v|c|m|mq|mx|qm|xm|g[1-7])"
_LAPTOP_ENDING_RE = re.compile(rf"{_LAPTOP_CPU_SUFFIX}?")
_LAPTOP_CORE_I_RE = re.compile(rf"intel core i([3579])-(\d{{3,5}}){_LAPTOP_CPU_SUFFIX}")
#: "core 5 120u", "core ultra 7 355", "ryzen 5 7535hs", "ryzen 7 250", "ryzen ai 9 hx 370".
#: A four-digit Ryzen without a letter is a desktop part.
_LAPTOP_TIER_RE = re.compile(
    rf"(intel core ultra|intel core|amd ryzen)(?: ai)? ([3579]) (?:hx? )?(?:\d{{3}}|\d{{3,4}}{_LAPTOP_CPU_SUFFIX})"
)


def laptop_cpu_ceilings() -> dict[str, float]:
    """The best score of any listed laptop CPU that a name without a model
    number can stand for, by that name in lower case: "intel core i5", "intel
    core i5 11th gen", "intel core ultra 7", "amd ryzen 5".

    Ads call a Core 5 an "i5" and the other way round, so those two share a
    ceiling unless the generation is stated.
    """
    best: dict[str, float] = {}

    def add(name: str, score: float) -> None:
        best[name] = max(score, best.get(name, 0.0))

    for key, score in dataset().cpus.items():
        if m := _LAPTOP_CORE_I_RE.fullmatch(key):
            tier, gen = m.group(1), _intel_generation(m.group(2))
            ending = {1: "st", 2: "nd", 3: "rd"}.get(gen, "th")
            add(f"intel core i{tier} {gen}{ending} gen", score)
            add(f"intel core i{tier}", score)
            add(f"intel core {tier}", score)
        elif m := _LAPTOP_TIER_RE.fullmatch(key):
            add(f"{m.group(1)} {m.group(2)}", score)
            if " ai " in key:
                add(f"{m.group(1)} ai {m.group(2)}", score)
            if m.group(1) == "intel core":
                add(f"intel core i{m.group(2)}", score)
    return best


#: GeForce RTX: the xx50-xx90 tier of the 20 series, then by generation.
_RTX_TIER = {"5": 40.0, "6": 47.5, "7": 52.0, "8": 62.0, "9": 69.0}
_RTX_GENERATION = {2: 1.0, 3: 1.12, 4: 1.45, 5: 1.45}
#: Radeon RX 5000-7000 by the model's second digit (RX 6600M -> "6").
_RX_TIER = {"3": 25.0, "4": 29.0, "5": 33.0, "6": 56.0, "7": 60.0, "8": 59.0, "9": 71.0}

_GPU_WORDS: tuple[tuple[str, float], ...] = (
    (r"\brtx", 47.0),
    (r"\bquadro (?:rtx)", 49.0),
    (r"\bquadro", 22.0),
    (r"\bnvidia t\d", 27.0),
    (r"\btesla", 34.0),
    (r"\bgeforce (?:gt )?\d{3}mx?", 6.5),
    (r"\bgeforce mx", 12.5),
    (r"\bradeon pro", 17.4),
    (r"\bradeon r\d m\d", 4.0),
    (r"\bradeon (?:5[2-5]\d|6[23]\d)", 7.3),
    (r"\bradeon hd", 3.2),
    (r"\bradeon r\d", 2.5),
    (r"\barc [ab]\d", 42.0),
    (r"\barc", 25.8),
    (r"\biris", 8.8),
    (r"\bu?hd\b", 5.3),
    (r"\bvega", 8.2),
    (r"\bradeon", 10.9),
)


def _estimate_gpu(low: str) -> tuple[float, str] | None:
    m = re.search(r"\brtx[\s-]?(\d)0([5-9])0(?:[\s-]?(ti|super))?", low)
    if m:
        generation = _RTX_GENERATION.get(int(m.group(1)), _RTX_GENERATION[5])
        return _RTX_TIER[m.group(2)] * generation + (7.0 if m.group(3) else 0.0), "rtx"
    if re.search(r"\bgtx[\s-]?16", low):
        return 34.0, "gtx 16"
    if re.search(r"\bgtx[\s-]?10", low):
        return 36.0, "gtx 10"
    if re.search(r"\bgtx[\s-]?[89]\d{2}", low):
        return 17.0, "gtx m"
    m = re.search(r"\brx[\s-]?([4-9])(\d{2,3})", low)
    if m:
        if len(m.group(2)) == 2:
            return 16.0, "rx 400/500"
        return _RX_TIER.get(m.group(2)[0], 38.0), "rx"
    for pattern, score in _GPU_WORDS:
        if re.search(pattern, low):
            return score, pattern
    return None


# --------------------------------------------------------------------------- #
# Lookup
# --------------------------------------------------------------------------- #


def benchmark_score(kind: HardwareKind, name: str | None) -> BenchmarkMatch | None:
    """An approximate 0-100 score for ``name``, or ``None`` when it is not
    recognized (the scoring engine then treats the part as unknown).

    Tier "exact": the model is listed, by hand or in the PassMark dataset.
    Tier "family": estimated, from the closest listed CPU or from its family,
    generation and power class. Never raises.
    """
    if not name or not name.strip():
        return None
    key = benchmark_key(kind, name)
    if key:
        keys = lookup_keys(kind, key)
        manual = CPU_EXACT_SCORES if kind == "cpu" else GPU_EXACT_SCORES
        for table in (manual, dataset().table(kind)):
            hit = next((k for k in keys if k in table), None)
            if hit is not None:
                return BenchmarkMatch(score=float(table[hit]), matched_key=hit, tier="exact")
        closest = _closest_cpu(key, dataset().cpus) if kind == "cpu" else None
        if closest is not None:
            return BenchmarkMatch(score=float(dataset().cpus[closest]), matched_key=closest, tier="family")

    low = re.sub(r"\s+", " ", re.sub(r"[()]", " ", _clean(name))).strip()
    estimate = _estimate_cpu(low) if kind == "cpu" else _estimate_gpu(low)
    if estimate is None:
        return None
    score, matched = estimate
    return BenchmarkMatch(score=round(max(0.0, min(score, 100.0)), 1), matched_key=matched, tier="family")
