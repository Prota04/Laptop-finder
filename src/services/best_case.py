"""Whether reading an ad's own page could make it a deal.

Reading an ad's page is the slowest part of a check: one paced request per
ad. It is worth it only when what the page could add might change the
outcome. So each ad is scored as if everything its title and search result
leave open came out as well as possible:

* the CPU and the GPU at the top of the benchmark scale, except that a CPU the
  ad names in part ("i5", "Ryzen 7", "i7 11th gen") is at most the best laptop
  CPU of that name, and a GPU the ad calls integrated scores at most
  :data:`INTEGRATED_GPU_CEILING` (Apple's are left uncapped);
* unknown RAM and storage large, of the fastest type and solid-state;
* the screen's unknown parts at their best (a 3840 x 2400 OLED, 240 Hz,
  600 nits, all of DCI-P3), and a 100 Wh battery when its capacity is unknown;
* full confidence, as if the page named every part;
* the price compared with what ads with that best hardware ask.

What the ad does state stays as it is: the price, the CPU, graphics card, RAM
and storage it names, the condition, the age, the seller. If even this best
case is excluded by every active profile, or stays under each profile's alert
score, the page cannot make the ad a deal and is not read.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from src.config import SearchProfile
from src.models.domain import CpuSpecs, GpuSpecs, Listing, ScreenSpecs
from src.services.hardware_benchmarks import HardwareKind, benchmark_score, laptop_cpu_ceilings
from src.services.market_price import MarketPrices
from src.services.memory_power import TWO_CHANNELS
from src.services.scoring_engine import ScoringEngine
from src.utils.pacing import Steps, finish

__all__ = ["INTEGRATED_GPU_CEILING", "ProfileBar", "best_case", "could_be_a_deal"]

#: The most an integrated GPU scores here: the best the app names (AMD
#: Radeon 890M) scores 35.7 in data/benchmarks.json; the rest is room for
#: newer parts.
INTEGRATED_GPU_CEILING = 50.0
TOP_SCORE = 100.0

#: Stands in for a profile's missing price ceiling: next to it every ad is cheap,
#: as next to the dearest ad on offer, which the ads looked at here may leave out.
_NO_PRICE_CEILING_BAM = 1_000_000.0

#: Unknown memory and storage, at their best.
_BEST_RAM_GB, _BEST_RAM_TYPE, _BEST_RAM_SPEED = 64, "LPDDR5X", 8533
_BEST_STORAGE_GB = 4096
_BEST_SCREEN = ScreenSpecs(
    width_px=3840, height_px=2400, panel="OLED", refresh_hz=240, nits=600, gamut_p3_pct=100
)
_BEST_BATTERY_WH = 100.0
#: Later than any CPU: an ad for the newest laptop asks the most.
_BEST_YEAR = 9999


@dataclass(frozen=True)
class ProfileBar:
    """An active profile, the mode it is scored in and its alert score."""

    profile: SearchProfile
    mode: str
    alert_score: float


def _at_most(score: float) -> str:
    """The name of a stand-in part, which :class:`_Ceilings` scores ``score``."""
    return f"at most {score}"


class _Ceilings:
    """Hardware scores for the stand-in parts :func:`best_case` puts in: plain
    numbers, which count as measured (no estimate penalty)."""

    def get_cpu_score(self, name: str) -> float:
        return float(name.rsplit(" ", 1)[1])

    get_gpu_score = get_cpu_score


def _is_apple(listing: Listing) -> bool:
    title = listing.title.lower()
    return "apple" in title or "macbook" in title


def _named(kind: HardwareKind, name: str | None) -> float:
    match = benchmark_score(kind, name)
    return match.score if match is not None else TOP_SCORE


def _cpu_ceiling(listing: Listing, partly_named: Mapping[str, float]) -> float:
    """The most the ad's CPU can turn out to score."""
    cpu = listing.parsed_specs.cpu
    # One taken from other ads may be wrong; an Apple M3 may be an M3 Max.
    if not cpu.normalized_name or cpu.inferred_from or cpu.brand == "Apple":
        return TOP_SCORE
    if cpu.model:
        return _named("cpu", cpu.normalized_name)
    return partly_named.get(cpu.normalized_name.lower(), TOP_SCORE)


def _gpu_ceiling(listing: Listing) -> float:
    """The most the ad's GPU can turn out to score."""
    gpu = listing.parsed_specs.gpu
    if _is_apple(listing):
        return TOP_SCORE  # Apple's integrated GPUs score far higher than others
    if gpu.is_dedicated is False or gpu.gpu_type == "integrated":
        return INTEGRATED_GPU_CEILING
    if gpu.normalized_name and gpu.is_dedicated and not gpu.inferred_from:
        return _named("gpu", gpu.normalized_name)
    return TOP_SCORE


def best_case(
    listing: Listing,
    profile: SearchProfile | None = None,
    partly_named: Mapping[str, float] = MappingProxyType({}),
) -> Listing:
    """``listing`` with every part its ad leaves open at its best.

    ``partly_named``: the most a CPU without a model number can score, by
    name (:func:`~src.services.hardware_benchmarks.laptop_cpu_ceilings`).
    """
    specs = listing.parsed_specs
    gpu_ceiling = _gpu_ceiling(listing)
    integrated = gpu_ceiling == INTEGRATED_GPU_CEILING
    os_name = specs.operating_system
    required = profile.filters.required_os if profile is not None else None
    if not os_name and required:
        os_name = required[0]
    best = specs.model_copy(update={
        "cpu": CpuSpecs(normalized_name=_at_most(_cpu_ceiling(listing, partly_named))),
        "gpu": GpuSpecs(
            # The ceiling is what they score with their memory at its best.
            normalized_name=_at_most(round(gpu_ceiling / TWO_CHANNELS, 1) if integrated else gpu_ceiling),
            gpu_type="integrated" if integrated else "dedicated",
            is_dedicated=not integrated,
        ),
        "year": _BEST_YEAR,
        "ram_channels": 2,
        "card_watts": specs.card_watts or 0,  # known: nothing is left unsaid
        "ram_gb": specs.ram_gb or _BEST_RAM_GB,
        "ram_type": specs.ram_type or _BEST_RAM_TYPE,
        "ram_speed_mts": specs.ram_speed_mts or _BEST_RAM_SPEED,
        "storage_gb": specs.storage_gb or _BEST_STORAGE_GB,
        "storage_type": specs.storage_type if specs.storage_type not in (None, "unknown") else "SSD",
        "operating_system": os_name,
        "screen": specs.screen.merged_over(_BEST_SCREEN) if specs.screen else _BEST_SCREEN,
        "battery_wh": specs.battery_wh or _BEST_BATTERY_WH,
    })
    return listing.model_copy(update={"parsed_specs": best, "confidence": 1.0})


def could_be_a_deal(
    listings: Sequence[Listing],
    bars: Sequence[ProfileBar],
    app_config: Any,
    *,
    market: MarketPrices | None,
    now: datetime,
) -> set[tuple[str, str]]:
    """:func:`could_be_a_deal_steps` in one go."""
    return finish(could_be_a_deal_steps(listings, bars, app_config, market=market, now=now))


def could_be_a_deal_steps(
    listings: Sequence[Listing],
    bars: Sequence[ProfileBar],
    app_config: Any,
    *,
    market: MarketPrices | None,
    now: datetime,
) -> Steps[set[tuple[str, str]]]:
    """The (source, listing id) of each listing that could reach some
    profile's alert score once its page is read. ``market`` judges prices as
    it will when the ads are scored."""
    keep: set[tuple[str, str]] = set()
    partly_named = laptop_cpu_ceilings()
    for bar in bars:
        profile = bar.profile
        if profile.filters.price_max is None:
            filters = profile.filters.model_copy(update={"price_max": _NO_PRICE_CEILING_BAM})
            profile = profile.model_copy(update={"filters": filters})
        best = []
        for listing in listings:
            best.append(best_case(listing, profile, partly_named))
            yield
        engine = ScoringEngine(profile, _Ceilings(), app_config, market=market)
        result = yield from engine.score_steps(best, mode=bar.mode, now=now)
        keep.update(
            (sl.listing.source, sl.listing.listing_id)
            for sl in result.scored_listings
            if sl.final_score >= bar.alert_score
        )
    return keep
