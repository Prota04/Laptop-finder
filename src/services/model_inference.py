"""Hardware an ad leaves out, taken from other ads for the same laptop.

An ad that names the laptop (see :mod:`src.services.laptop_models`) but not
its CPU borrows it from ads for the same laptop that do name one:

* **The same exact code** (one configuration): the CPU those ads name, as
  long as they agree. This is as good as the ad naming it.
* **The same model line**: the CPU most of its ads name, among those that fit
  what the ad does say ("Core i5", "Ryzen 7", "11th gen"), when enough of
  them agree. This is an assumption, and is shown as one.

An ad whose GPU is not named borrows a dedicated GPU from ads for the same
exact code, when they all name the same one. Otherwise a borrowed CPU brings
its built-in graphics, as a named CPU does.

Before other ads, a maker's catalog speaks for an exact code (``catalog``,
looked up by :mod:`src.sources.spec_catalog`), as long as its CPU fits what
the ad says.

Only what ads themselves state counts as evidence: borrowed hardware never
does, so a guess cannot spread. Pure functions, no I/O.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

from src.models.domain import CpuSpecs, GpuSpecs, Listing
from src.services import spec_normalizer as sn
from src.services.laptop_models import LaptopModel, laptop_models
from src.services.listing_parser import cpu_brand, gpu_brand, spec_confidence

__all__ = ["LINE_CONFIDENCE_COST", "ModelEvidence", "borrow_hardware"]

#: A model line's CPU is assumed only when at least this many of its ads
#: name it ...
MIN_LINE_ADS = 2
#: ... and at least half of the ads that fit, and more than any other CPU.
MIN_LINE_SHARE = 0.5
#: Ads for one exact code that disagree still count when this share agrees.
MIN_EXACT_SHARE = 2 / 3
#: An assumed CPU (from the model line) costs this much confidence.
LINE_CONFIDENCE_COST = 0.1


@dataclass
class ModelEvidence:
    """What the ads that name their hardware say, per laptop model."""

    #: Model key → CPUs named by its ads.
    cpus: dict[str, Counter[str]] = field(default_factory=dict)
    #: Exact code → dedicated GPUs named by its ads.
    gpus: dict[str, Counter[str]] = field(default_factory=dict)
    #: Exact code → (CPU, dedicated GPU, which catalog says so) from a maker's catalog.
    catalog: dict[str, tuple[str | None, str | None, str]] = field(default_factory=dict)

    @classmethod
    def gather(cls, listings: Iterable[Listing]) -> "ModelEvidence":
        evidence = cls()
        for listing in listings:
            if listing.is_accessory_or_parts:
                continue
            specs = listing.parsed_specs
            cpu = specs.cpu if specs.cpu.model and not specs.cpu.inferred_from else None
            gpu = specs.gpu
            gpu_said = (
                gpu.normalized_name
                if gpu.is_dedicated and gpu.normalized_name and not gpu.inferred_from
                else None
            )
            if cpu is None and gpu_said is None:
                continue
            for model in laptop_models(listing.title, listing.description):
                if cpu is not None:
                    evidence.cpus.setdefault(model.key, Counter())[cpu.normalized_name] += 1
                if model.exact and gpu_said is not None:
                    evidence.gpus.setdefault(model.key, Counter())[gpu_said] += 1
        return evidence


def borrow_hardware(listing: Listing, evidence: ModelEvidence) -> Listing:
    """``listing`` with the CPU (and GPU) it leaves out taken from other ads
    for the same laptop; ``listing`` itself when there is nothing to take."""
    if listing.is_accessory_or_parts:
        return listing
    models = laptop_models(listing.title, listing.description)
    if not models:
        return listing
    specs = listing.parsed_specs
    cpu, gpu = specs.cpu, specs.gpu
    new_cpu = None if cpu.model else _borrow_cpu(cpu, models, evidence)
    gpu_unnamed = gpu.is_dedicated is not True and (
        gpu.from_cpu or not gpu.normalized_name or gpu.normalized_name in sn.GENERIC_IGPU_NAMES
    )
    new_gpu = _borrow_gpu(models, evidence) if gpu_unnamed else None
    if new_gpu is None and new_cpu is not None and gpu_unnamed:
        new_gpu = _built_in(new_cpu) or gpu
    if new_cpu is None and new_gpu is None:
        return listing

    new_specs = specs.model_copy(update={"cpu": new_cpu or cpu, "gpu": new_gpu or gpu})
    gain = spec_confidence(new_specs, listing.price) - spec_confidence(specs, listing.price)
    if new_cpu is not None and not new_cpu.inferred_exact:
        gain -= LINE_CONFIDENCE_COST
    confidence = round(max(0.0, min(1.0, listing.confidence + max(gain, 0.0))), 2)
    return listing.model_copy(update={"parsed_specs": new_specs, "confidence": confidence})


def _borrow_cpu(stated: CpuSpecs, models: list[LaptopModel], evidence: ModelEvidence) -> CpuSpecs | None:
    for model in models:
        if model.exact and model.key in evidence.catalog:
            cpu, _, catalog = evidence.catalog[model.key]
            if cpu and sn.normalize_cpu(cpu).model and _fits(stated, cpu):
                return _cpu(stated, cpu, f"{catalog} for the {model.name}", exact=True)
        said = evidence.cpus.get(model.key)
        if not said:
            continue
        picked = _pick(said, stated, model.exact)
        if picked is None:
            continue
        name, votes, total = picked
        if model.exact:
            source = f"{'another ad' if votes == 1 else f'{votes} other ads'} for the {model.name}"
        else:
            source = f"{votes} of {total} other ads for the {model.name}"
        return _cpu(stated, name, source, exact=model.exact)
    return None


def _cpu(stated: CpuSpecs, name: str, source: str, *, exact: bool) -> CpuSpecs:
    norm = sn.normalize_cpu(name)
    return CpuSpecs(
        raw=stated.raw,
        normalized_name=norm.canonical or name,
        brand=cpu_brand(norm.canonical or name),
        family=norm.family,
        generation=norm.generation,
        model=norm.model,
        inferred_from=source,
        inferred_exact=exact,
    )


def _pick(said: Counter[str], stated: CpuSpecs, exact: bool) -> tuple[str, int, int] | None:
    """The CPU to take from what a model's ads say: (name, its ads, ads that fit)."""
    fitting = Counter({name: n for name, n in said.items() if _fits(stated, name)})
    if stated.family:
        same_family = Counter({
            name: n for name, n in fitting.items() if sn.normalize_cpu(name).family == stated.family
        })
        fitting = same_family or fitting
    if not fitting:
        return None
    ranked = fitting.most_common()
    (best, votes), total = ranked[0], sum(fitting.values())
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    if exact:
        return (best, votes, total) if votes / total >= MIN_EXACT_SHARE else None
    if votes >= MIN_LINE_ADS and votes / total >= MIN_LINE_SHARE and votes > runner_up:
        return best, votes, total
    return None


def _fits(stated: CpuSpecs, name: str) -> bool:
    """Whether CPU ``name`` agrees with what the ad says about its CPU."""
    if not stated.normalized_name:
        return True
    candidate = sn.normalize_cpu(name)
    if cpu_brand(stated.normalized_name) != cpu_brand(candidate.canonical):
        return False
    tier, other = _tier(stated.family), _tier(candidate.family)
    if tier and other and tier != other:
        return False
    if stated.generation and candidate.generation and stated.generation != candidate.generation:
        return False
    return True


def _tier(family: str | None) -> str | None:
    """'5' for "Intel Core i5", "Intel Core Ultra 5", "AMD Ryzen 5"…"""
    last = (family or "")[-1:]
    return last if last and last in "3579" else None


def _borrow_gpu(models: list[LaptopModel], evidence: ModelEvidence) -> GpuSpecs | None:
    for model in models:
        if not model.exact:
            continue
        _, gpu, catalog = evidence.catalog.get(model.key, (None, None, ""))
        if gpu:
            return _gpu(gpu, f"{catalog} for the {model.name}")
        said = evidence.gpus.get(model.key)
        if not said or len(said) != 1:
            continue
        ((name, votes),) = said.items()
        return _gpu(name, f"{'another ad' if votes == 1 else f'{votes} other ads'} for the {model.name}")
    return None


def _gpu(name: str, source: str) -> GpuSpecs:
    norm = sn.normalize_gpu(name)
    return GpuSpecs(
        normalized_name=norm.canonical or name,
        brand=gpu_brand(norm.canonical or name),
        gpu_type="dedicated",
        vram_gb=norm.vram_gb,
        is_dedicated=True,
        inferred_from=source,
    )


def _built_in(cpu: CpuSpecs) -> GpuSpecs | None:
    """The graphics built into a borrowed CPU, as for a named one."""
    built_in = sn.integrated_gpu(sn.normalize_cpu(cpu.normalized_name))
    if built_in is None:
        return None
    return GpuSpecs(
        normalized_name=built_in.canonical,
        brand=gpu_brand(built_in.canonical),
        gpu_type="integrated",
        is_dedicated=False,
        from_cpu=True,
    )
