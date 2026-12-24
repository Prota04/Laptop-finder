"""How well the app reads ads and predicts prices, measured on its own data.

Once a day a check takes these figures and keeps them (:func:`measure`):

* the share of ads for sale whose CPU, graphics, memory and storage are known;
* how often two places in one ad that name the same part agree: the title, the
  characteristics and the description, each read on its own; and how often the
  ad agrees with the maker's specs;
* how far off the price model is for an ad left out of it (half of the ads are
  closer), and the ads furthest off, which are often ads read wrong.

None says that an ad was read right, but a change for the worse in the code or
on the site moves them: :func:`what_got_worse` compares a day with the week
before. The ads checked by hand (``tests/fixtures/checked_ads.json``) tell the
rest. Pure functions, no I/O.
"""

from __future__ import annotations

import hashlib
import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from itertools import combinations
from typing import Any

from src.models.domain import Listing, ParsedSpecs
from src.services.listing_parser import hardware_attributes, parse_specs
from src.services.market_price import MarketPrices
from src.utils.pacing import Steps, finish

__all__ = ["FIGURES", "FURTHEST", "furthest_from_expected", "measure", "measure_steps", "what_got_worse"]

#: Figure -> (its name on the Logs page, whether more is better).
FIGURES: dict[str, tuple[str, bool]] = {
    "cpu": ("Ads whose CPU is known", True),
    "gpu": ("Ads whose graphics are known", True),
    "ram": ("Ads whose memory is known", True),
    "storage": ("Ads whose storage is known", True),
    "agree_cpu": ("Title, characteristics and description agree on the CPU", True),
    "agree_ram": ("Title, characteristics and description agree on the memory", True),
    "agree_storage": ("Title, characteristics and description agree on the storage", True),
    "agree_maker": ("The ad agrees with the maker's specs", True),
    "price_miss": ("Typical miss of the expected price", False),
}
#: Ads read place by place for the agreement figures: enough for ±2 points, and
#: a few seconds' work.
AGREEMENT_ADS = 800
#: Ads listed as the furthest from their expected price.
FURTHEST = 20
#: A share is clearly worse when it falls by this many points ...
_SHARE_DROP = 3.0
#: ... and the price miss when it grows by this part of itself.
_MISS_GROWTH = 0.15


def measure(listings: Sequence[Listing], market: MarketPrices | None) -> dict[str, float]:
    """:func:`measure_steps` in one go."""
    return finish(measure_steps(listings, market))


def measure_steps(listings: Sequence[Listing], market: MarketPrices | None) -> Steps[dict[str, float]]:
    """Today's :data:`FIGURES`, in percent; one that cannot be told is left out."""
    ads = [l for l in listings if not l.is_accessory_or_parts]
    figures: dict[str, float | None] = {
        "cpu": _share(bool(l.parsed_specs.cpu.model) for l in ads),
        "gpu": _share(bool(l.parsed_specs.gpu.normalized_name) for l in ads),
        "ram": _share(l.parsed_specs.ram_gb is not None for l in ads),
        "storage": _share(l.parsed_specs.storage_gb is not None for l in ads),
        "agree_maker": _share(
            part not in l.parsed_specs.catalog.disagreed
            for l in ads if l.parsed_specs.catalog for part in l.parsed_specs.catalog.checked
        ),
        **(yield from _agreement_steps(ads)),
    }
    if market is not None and market.left_out:
        misses = [abs(math.log(ad.expected_eur / ad.price_eur)) for ad in market.left_out]
        figures["price_miss"] = 100.0 * (math.exp(statistics.median(misses)) - 1.0)
    return {name: round(value, 1) for name, value in figures.items() if value is not None}


def _share(those: Iterable[bool]) -> float | None:
    all_of_them = list(those)
    return 100.0 * sum(all_of_them) / len(all_of_them) if all_of_them else None


def _agreement_steps(ads: Sequence[Listing]) -> Steps[dict[str, float | None]]:
    # The same ads every day, as long as they are for sale: chosen by their number.
    said_twice = [l for l in ads if l.description or hardware_attributes(l)]
    chosen = sorted(said_twice, key=lambda l: hashlib.md5(l.listing_id.encode()).digest())[:AGREEMENT_ADS]
    pairs: dict[str, list[bool]] = {"cpu": [], "ram": [], "storage": []}
    for listing in chosen:
        places = [
            parse_specs(listing.title, None, {}),
            parse_specs("", None, hardware_attributes(listing)),
            parse_specs("", listing.description, {}),
        ]
        for part, said in pairs.items():
            named = [v for v in (_part(specs, part) for specs in places) if v is not None]
            said.extend(a == b for a, b in combinations(named, 2))
        yield
    return {f"agree_{part}": _share(said) for part, said in pairs.items()}


def _part(specs: ParsedSpecs, part: str) -> Any:
    if part == "cpu":
        return specs.cpu.normalized_name if specs.cpu.model else None
    if part == "ram":
        return specs.ram_gb
    # 1000 and 1024 GB are both "1 TB".
    return round(math.log2(specs.storage_gb), 1) if specs.storage_gb else None


def furthest_from_expected(market: MarketPrices | None, listings: Iterable[Listing]) -> list[dict[str, Any]]:
    """The ads for sale whose price is furthest from the expected one, one per
    title: worth a look, as the app may have read them wrong."""
    if market is None:
        return []
    for_sale = {(l.source, l.listing_id): l for l in listings}
    out: dict[str, dict[str, Any]] = {}
    for ad in sorted(market.left_out, key=lambda ad: -abs(math.log(ad.expected_eur / ad.price_eur))):
        listing = for_sale.get((ad.source, ad.listing_id))
        if listing is None or listing.title.lower() in out:
            continue
        out[listing.title.lower()] = {
            "source": ad.source, "listing_id": ad.listing_id, "title": listing.title,
            "price_eur": round(ad.price_eur), "expected_eur": round(ad.expected_eur),
        }
        if len(out) == FURTHEST:
            break
    return list(out.values())


def what_got_worse(today: Mapping[str, float], before: Sequence[Mapping[str, float]]) -> dict[str, tuple[float, float]]:
    """Figure -> (usual value, today's) for those clearly worse than the median
    of ``before``, the figures of the last days; none without three of them."""
    worse: dict[str, tuple[float, float]] = {}
    for name, (_, more_is_better) in FIGURES.items():
        past = [day[name] for day in before if name in day]
        if name not in today or len(past) < 3:
            continue
        usual, now = statistics.median(past), today[name]
        if (usual - now >= _SHARE_DROP) if more_is_better else (now >= usual * (1 + _MISS_GROWTH)):
            worse[name] = (usual, now)
    return worse
