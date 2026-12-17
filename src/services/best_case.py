"""Whether reading an ad's own page could make it a deal.

Reading an ad's page is the slowest part of a check: one paced request per
ad. It is worth it only when what the page could add might change the
outcome. So each ad is scored as if everything its title and search result
leave open came out as well as possible:

* the CPU at the top of the benchmark scale, and the GPU too, except that a
  GPU the ad calls integrated scores at most :data:`INTEGRATED_GPU_CEILING`
  (Apple's are left uncapped);
* unknown RAM and storage large, of the fastest type and solid-state;
* the screen's unknown parts at their best (a 3840 x 2400 OLED, 240 Hz,
  600 nits, all of DCI-P3), and a 100 Wh battery when its capacity is unknown;
* full confidence, as if the page named every part;
* the price as low as can be for what the page may reveal: the market side
  of the price score (what ads with the same hardware ask) at its best.

What the ad does state stays as it is: the price, the RAM and storage it
names, the condition, the age, the seller. So the budget side of the price
score stays as it is too. If even this best case is
excluded by every active profile, or stays under each profile's alert
score, the page cannot make the ad a deal and is not read.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from src.config import SearchProfile
from src.models.domain import CpuSpecs, GpuSpecs, Listing, ScreenSpecs
from src.services.market_price import PriceJudgement
from src.services.scoring_engine import ScoringEngine

__all__ = ["INTEGRATED_GPU_CEILING", "ProfileBar", "best_case", "could_be_a_deal"]

#: The most an integrated GPU scores here: the best the app names (AMD
#: Radeon 890M) scores 35.7 in data/benchmarks.json; the rest is room for
#: newer parts.
INTEGRATED_GPU_CEILING = 50.0
TOP_SCORE = 100.0

_BEST_CPU = "best possible CPU"
_BEST_GPU = "best possible GPU"
_BEST_INTEGRATED_GPU = "best possible integrated GPU"
_CEILINGS = {_BEST_CPU: TOP_SCORE, _BEST_GPU: TOP_SCORE, _BEST_INTEGRATED_GPU: INTEGRATED_GPU_CEILING}

#: Unknown memory and storage, at their best.
_BEST_RAM_GB, _BEST_RAM_TYPE, _BEST_RAM_SPEED = 64, "LPDDR5X", 8533
_BEST_STORAGE_GB = 4096
_BEST_SCREEN = ScreenSpecs(
    width_px=3840, height_px=2400, panel="OLED", refresh_hz=240, nits=600, gamut_p3_pct=100
)
_BEST_BATTERY_WH = 100.0


@dataclass(frozen=True)
class ProfileBar:
    """An active profile, the mode it is scored in and its alert score."""

    profile: SearchProfile
    mode: str
    alert_score: float


class _Ceilings:
    """Hardware scores for the stand-in parts :func:`best_case` puts in: plain
    numbers, which count as measured (no estimate penalty)."""

    def get_cpu_score(self, name: str) -> float:
        return _CEILINGS.get(name, TOP_SCORE)

    def get_gpu_score(self, name: str) -> float:
        return _CEILINGS.get(name, TOP_SCORE)


class _AnyPriceABargain:
    """The market side of the price score at its best: until the page names
    the hardware, the price may turn out low for what the ad has. (The best
    case's top CPU would make any real fit say so anyway.)"""

    def judge(self, listing: Listing, price_eur: float | None, cpu: Any, gpu: Any) -> PriceJudgement:
        return PriceJudgement(100.0, math.inf)


def _says_integrated(listing: Listing) -> bool:
    gpu = listing.parsed_specs.gpu
    if gpu.is_dedicated is not False and gpu.gpu_type != "integrated":
        return False
    title = listing.title.lower()
    return "apple" not in title and "macbook" not in title  # Apple's GPUs score far higher


def best_case(listing: Listing, profile: SearchProfile | None = None) -> Listing:
    """``listing`` with every part its ad leaves open at its best."""
    specs = listing.parsed_specs
    integrated = _says_integrated(listing)
    os_name = specs.operating_system
    required = profile.filters.required_os if profile is not None else None
    if not os_name and required:
        os_name = required[0]
    best = specs.model_copy(update={
        "cpu": CpuSpecs(normalized_name=_BEST_CPU, raw=_BEST_CPU),
        "gpu": GpuSpecs(
            normalized_name=_BEST_INTEGRATED_GPU if integrated else _BEST_GPU,
            gpu_type="integrated" if integrated else "dedicated",
            is_dedicated=not integrated,
        ),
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
    now: datetime,
) -> set[tuple[str, str]]:
    """The (source, listing id) of each listing that could reach some
    profile's alert score once its page is read."""
    keep: set[tuple[str, str]] = set()
    for bar in bars:
        optimistic = [best_case(l, bar.profile) for l in listings]
        result = ScoringEngine(
            bar.profile, _Ceilings(), app_config, market=_AnyPriceABargain()
        ).score(optimistic, mode=bar.mode, now=now)
        # Without a price ceiling, prices are ranked against the dearest ad in
        # the batch, which a batch of these ads alone cannot stand for: only
        # the filters can rule an ad out then.
        ranked_by_batch = bar.profile.filters.price_max is None
        for sl in result.scored_listings:
            if ranked_by_batch or sl.final_score >= bar.alert_score:
                keep.add((sl.listing.source, sl.listing.listing_id))
    return keep
