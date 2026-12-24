"""An ad checked against the maker's specs for its laptop.

An ad that names a laptop whose specs are known, an exact code a maker's
catalog knows (:mod:`src.sources.spec_catalog`) or a MacBook model
(:mod:`src.services.macbooks`), is compared with them part by part:

* a part the ad leaves out, or names only in part ("Core i5"), is completed
  from the specs;
* a part both name alike stays as the ad names it;
* more memory or storage than the specs give is an upgrade, which shops
  often make and say so ("C86LSET/1TB"): the ad's counts, and confidence
  drops slightly, as they still disagree (:data:`UPGRADE_SHARE`);
* any other part they name differently: the worse of the two counts, and
  confidence drops by half of what a missing part costs
  (:data:`DISAGREEMENT_SHARE`). When the worse cannot be told (a CPU or GPU
  the benchmarks do not know), the ad's stays.

The parts: the CPU, the graphics, the memory (size, type and speed), the
storage (size and type) and the screen size. A memory speed is only ever
completed, as a catalog gives a module's rated speed, not the one it runs
at. The screen size is not scored, so it has no worse and costs nothing: the
maker's counts (in a December 2026 sample every ad that disagreed had its
size misread). The screen's resolution, panel, refresh rate, brightness and
gamut, and the battery's capacity, are the maker's where the specs state
them, and are scored (``screen`` and ``battery`` weights). What the specs
say of the battery, screen, build and weight is also kept for people to read.

Pure functions, no I/O.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from src.models.domain import CatalogCheck, CpuSpecs, GpuSpecs, Listing, ParsedSpecs
from src.services import spec_normalizer as sn
from src.services.laptop_models import laptop_models
from src.services.listing_parser import CPU_CLOCK_KEY, spec_confidence
from src.services.macbooks import intel_macbook, macbook_specs
from src.services.model_inference import built_in, fits, gpu_unnamed_in, taken_cpu, taken_gpu
from src.sources.spec_catalog import CatalogAnswer

__all__ = ["CATALOG_NAMES", "DISAGREEMENT_SHARE", "UPGRADE_SHARE", "check_against_maker", "maker_specs"]

#: Of what a missing part costs, the share a disagreement costs.
DISAGREEMENT_SHARE = 0.5
#: ... and the share an upgrade costs (more memory or storage in the ad).
UPGRADE_SHARE = 0.25
#: How the deal page names each catalog.
CATALOG_NAMES = {"icecat": "Icecat's catalog", "partsurfer": "HP's parts list", "apple": "Apple's specs"}
#: Screen sizes this close are the same screen ("15.6" and HP's "15").
_SAME_SCREEN = 0.7


def maker_specs(listing: Listing, answers: Mapping[str, CatalogAnswer]) -> tuple[CatalogAnswer, str] | None:
    """The maker's specs for the laptop ``listing`` names, from ``answers``
    (exact code -> a catalog's answer) or the MacBook table, and whose they
    are ("HP's parts list for the HP B9YX4ET")."""
    for model in laptop_models(listing.title, listing.description):
        answer = answers.get(model.key) if model.exact else None
        if answer is not None and answer.found:
            return answer, f"{CATALOG_NAMES.get(answer.source, answer.source)} for the {model.name}"
    specs = listing.parsed_specs
    mac = macbook_specs(listing.title, specs.cpu, specs.screen_size_inches) or intel_macbook(
        listing.title, specs.cpu, specs.screen_size_inches,
        f"{listing.description or ''} {listing.raw_attributes.get(CPU_CLOCK_KEY) or ''} GHz", specs.year,
    )
    if mac is not None:
        return mac[0], f"{CATALOG_NAMES['apple']} for the {mac[1]}"
    return None


def check_against_maker(
    listing: Listing,
    answer: CatalogAnswer,
    source: str,
    *,
    scores: Any | None,
    missing_costs: Mapping[str, float],
) -> Listing:
    """``listing`` compared with ``answer``, the specs ``source`` gives for its laptop.

    ``scores`` answers ``get_cpu_score`` / ``get_gpu_score`` (the scoring
    engine's hardware provider) to tell the worse part; ``missing_costs`` is
    what a missing part costs in confidence ("cpu", "gpu", "ram", "storage").
    """
    if listing.is_accessory_or_parts:
        return listing
    specs = listing.parsed_specs
    check = _Check()
    cpu = _cpu(specs.cpu, answer, source, scores, check)
    gpu = specs.gpu
    if cpu is not specs.cpu and gpu.is_dedicated is not True and not answer.gpu:
        gpu = built_in(cpu, gpu.raw) or gpu  # the graphics of the CPU now known
    gpu = _gpu(gpu, cpu, answer, source, scores, check)
    update: dict[str, Any] = {"cpu": cpu, "gpu": gpu}
    update |= _ram(specs, answer, source, check)
    update |= _storage(specs, answer, check)
    update |= _screen(specs, answer, check)
    update |= _screen_and_battery(specs, answer)
    if not check.checked and not answer.facts:
        return listing

    new_specs = specs.model_copy(update={
        **update,
        "catalog": CatalogCheck(
            source=source, checked=check.checked, taken=check.taken,
            upgraded=check.upgraded, disagreed=check.disagreed, facts=dict(answer.facts),
        ),
        # Two figures in the ad are settled by the one the maker gives.
        "also_said": {
            part: said for part, said in specs.also_said.items()
            if not {"ram": answer.ram_gb, "storage": answer.storage_gb}.get(part)
        },
    })
    gain = spec_confidence(new_specs, listing.price) - spec_confidence(specs, listing.price)
    cost = sum(missing_costs.get(part, 0.0) * DISAGREEMENT_SHARE for part in check.disagreed)
    cost += sum(missing_costs.get(part, 0.0) * UPGRADE_SHARE for part in check.upgraded)
    confidence = round(max(0.0, min(1.0, listing.confidence + max(gain, 0.0) - cost)), 2)
    return listing.model_copy(update={"parsed_specs": new_specs, "confidence": confidence})


def _screen_and_battery(specs: ParsedSpecs, answer: CatalogAnswer) -> dict[str, Any]:
    """The screen's quality and the battery's capacity: the maker's first,
    then what the ad says of the parts the maker's specs leave out."""
    update: dict[str, Any] = {}
    screen = sn.normalize_screen(answer.facts.get("screen"))
    if screen is not None:
        update["screen"] = screen.merged_over(specs.screen)
    battery = sn.normalize_battery_wh(answer.facts.get("battery"))
    if battery is not None:
        update["battery_wh"] = battery
    return update


class _Check:
    def __init__(self) -> None:
        self.checked: list[str] = []
        self.taken: list[str] = []
        self.upgraded: dict[str, tuple[str, str]] = {}
        self.disagreed: dict[str, tuple[str, str]] = {}

    def record(self, part: str, said: str, theirs: str, *, differ: bool, upgraded: bool, filled: bool) -> None:
        if differ:
            self.disagreed[part] = (said, theirs)
        elif upgraded:
            self.upgraded[part] = (said, theirs)
        if filled and not differ:
            self.taken.append(part)


def _score(get: Callable[[str], Any] | None, name: str | None) -> float | None:
    match = get(name) if get is not None and name else None
    return getattr(match, "score", None)


def _theirs_is_worse(scores: Any | None, kind: str, ours: str | None, theirs: str | None) -> bool:
    """Whether ``theirs`` scores lower than ``ours``; False when either is unknown."""
    get = getattr(scores, f"get_{kind}_score", None) if scores is not None else None
    a, b = _score(get, ours), _score(get, theirs)
    return a is not None and b is not None and b < a


def _cpu(stated: CpuSpecs, answer: CatalogAnswer, source: str, scores: Any, check: _Check) -> CpuSpecs:
    norm = sn.normalize_cpu(answer.cpu) if answer.cpu else None
    if norm is None or not norm.model:
        return stated
    check.checked.append("cpu")
    name = norm.canonical or answer.cpu
    if not stated.model and fits(stated, name):
        check.taken.append("cpu")
        return taken_cpu(stated, name, source, exact=True)
    if stated.normalized_name == name:
        return stated
    check.disagreed["cpu"] = (stated.normalized_name or "", name)
    if _theirs_is_worse(scores, "cpu", stated.normalized_name, name):
        return taken_cpu(stated, name, None, exact=False)
    return stated


def _gpu(stated: GpuSpecs, cpu: CpuSpecs, answer: CatalogAnswer, source: str, scores: Any, check: _Check) -> GpuSpecs:
    if answer.gpu:
        theirs: GpuSpecs | None = taken_gpu(answer.gpu, source)
    elif answer.dedicated is False:
        theirs = built_in(cpu)
    else:
        return stated  # nothing said, or a dedicated GPU it does not name
    check.checked.append("gpu")
    if answer.gpu and gpu_unnamed_in(stated):
        # Unnamed, or only said to be dedicated ("gaming", "graphics card").
        check.taken.append("gpu")
        return theirs
    if not answer.gpu and stated.is_dedicated is not True:
        # Built-in graphics, as the specs say. Ads name them loosely (the same
        # chip shows as "UHD" or "Iris Xe" by how its memory is fitted).
        return stated
    if theirs is not None and stated.normalized_name == theirs.normalized_name:
        return stated
    their_name = theirs.normalized_name if theirs is not None else "built-in graphics"
    check.disagreed["gpu"] = (stated.normalized_name or "", their_name or "")
    if theirs is not None and _theirs_is_worse(scores, "gpu", stated.normalized_name, theirs.normalized_name):
        return theirs.model_copy(update={"inferred_from": None})
    return stated


def _ram(specs: ParsedSpecs, answer: CatalogAnswer, source: str, check: _Check) -> dict[str, Any]:
    if not (answer.ram_gb or answer.ram_type):
        return {}
    check.checked.append("ram")
    gb, kind, speed = specs.ram_gb, specs.ram_type, specs.ram_speed_mts
    differ = filled = upgraded = False
    if answer.ram_gb:
        if gb is None:
            gb, filled = answer.ram_gb, True
        elif gb != answer.ram_gb:
            upgraded, differ = gb > answer.ram_gb, gb < answer.ram_gb  # the ad's counts either way
    their_kind = answer.ram_type
    if their_kind:
        ours_gen, their_gen = sn.ram_generation(kind), sn.ram_generation(their_kind)
        if kind is None:
            kind, speed, filled = their_kind, speed if speed else answer.ram_speed_mts, True
        elif ours_gen != their_gen:
            differ = True
            if their_gen is not None and (ours_gen is None or their_gen < ours_gen):
                kind, speed = their_kind, answer.ram_speed_mts
    # A speed is only completed: catalogs give a module's rated speed, which
    # the laptop may run slower (HP's 5600 modules run at 5200 in some).
    if answer.ram_speed_mts and speed is None and sn.ram_generation(kind) == sn.ram_generation(their_kind):
        speed, filled = answer.ram_speed_mts, True
    check.record(
        "ram", _memory(specs.ram_gb, specs.ram_type, specs.ram_speed_mts),
        _memory(answer.ram_gb, answer.ram_type, answer.ram_speed_mts),
        differ=differ, upgraded=upgraded, filled=filled,
    )
    update: dict[str, Any] = {"ram_gb": gb, "ram_type": kind, "ram_speed_mts": speed}
    if specs.ram_channels is None and answer.ram_channels and not upgraded and not differ:
        update |= {"ram_channels": answer.ram_channels, "ram_channels_from": source}
    return update


def _memory(gb: int | None, kind: str | None, speed: int | None) -> str:
    return " ".join(x for x in (f"{gb} GB" if gb else "", kind or "", f"{speed} MT/s" if speed else "") if x)


#: How bad each drive type is, for the worse of two.
_DRIVE_RANK = {"HDD": 0, "hybrid": 1, "SSD": 1}


def _storage(specs: ParsedSpecs, answer: CatalogAnswer, check: _Check) -> dict[str, Any]:
    if not (answer.storage_gb or answer.storage_type):
        return {}
    check.checked.append("storage")
    gb, kind = specs.storage_gb, specs.storage_type if specs.storage_type in _DRIVE_RANK else None
    differ = filled = upgraded = False
    if answer.storage_gb:
        if gb is None:
            gb, filled = answer.storage_gb, True
        elif gb != answer.storage_gb:
            upgraded, differ = gb > answer.storage_gb, gb < answer.storage_gb  # the ad's counts either way
    if answer.storage_type in _DRIVE_RANK:
        if kind is None:
            kind, filled = answer.storage_type, True
        elif _DRIVE_RANK[kind] != _DRIVE_RANK[answer.storage_type]:
            differ = True
            kind = min(kind, answer.storage_type, key=_DRIVE_RANK.__getitem__)
    check.record(
        "storage", _drive(specs.storage_gb, specs.storage_type), _drive(answer.storage_gb, answer.storage_type),
        differ=differ, upgraded=upgraded, filled=filled,
    )
    return {"storage_gb": gb, "storage_type": kind or specs.storage_type}


def _drive(gb: int | None, kind: str | None) -> str:
    size = (f"{gb // 1024} TB" if gb % 1024 == 0 else f"{gb} GB") if gb else ""
    return " ".join(x for x in (size, kind if kind in _DRIVE_RANK else "") if x)


def _screen(specs: ParsedSpecs, answer: CatalogAnswer, check: _Check) -> dict[str, Any]:
    theirs = answer.screen_inches
    if not theirs:
        return {}
    check.checked.append("screen")
    ours = specs.screen_size_inches
    if ours is None:
        check.taken.append("screen")
    elif abs(ours - theirs) >= _SAME_SCREEN:
        check.disagreed["screen"] = (f"{ours:g}″", f"{theirs:g}″")
    else:
        return {}
    return {"screen_size_inches": theirs}
