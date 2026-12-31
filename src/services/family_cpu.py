"""How fast a CPU is that an ad names only by its family ("i5", "Ryzen 7").

The benchmark table can only answer with one figure per family, and a low one:
an "i5" is anything from 2010 to 2024. The other ads know better. The CPUs of
one family that ads name in full, in laptops of the same brand and condition
and with or without a dedicated card, tell what the unnamed one most likely
is, and those at nearly the same price tell it best.

Tried on 3,575 ads that do name their CPU (December 2026), with the name
hidden: the fixed figure misses the real score by 9.2 points in the median,
the median of the group by 1.8, and that of its nine nearest prices by 0.4.

A guess that comes from the price must not make the same price look good or
bad, so :meth:`FamilyCpus.guess` also gives the group's median, which the
price is judged with.
"""

from __future__ import annotations

import math
import re
import statistics
from typing import Iterable, NamedTuple

from src.models.domain import CpuSpecs, Listing
from src.services.condition import judged_condition
from src.services.laptop_models import brand_of

__all__ = ["CpuGuess", "FamilyCpus"]

#: Ads a group needs before its CPUs say anything.
MIN_ADS = 5
#: The ads nearest in price whose median is the guess.
NEAREST = 9

_GENERATION_RE = re.compile(r" \d+(?:st|nd|rd|th) gen$", re.I)


class CpuGuess(NamedTuple):
    #: 0-100, from the ads nearest in price.
    score: float
    #: The same from every ad of its kind, whatever its price.
    whatever_the_price: float


class _Known(NamedTuple):
    name: str
    generation: int | None
    brand: str | None
    new: bool
    dedicated: bool
    log_price: float
    score: float


def names_only_a_family(cpu: CpuSpecs) -> bool:
    """Whether the ad names a CPU, but not which model it is."""
    return bool(cpu.normalized_name) and not cpu.model


class FamilyCpus:
    """The CPUs that ads name in full, to tell the ones they do not."""

    def __init__(self, ads: Iterable[tuple[Listing, float | None, float | None]]) -> None:
        """``ads``: listings with their price in EUR and their CPU's score."""
        known: dict[tuple[str, float], _Known] = {}
        for listing, price_eur, score in ads:
            cpu = listing.parsed_specs.cpu
            if score is None or not price_eur or price_eur <= 0 or listing.is_accessory_or_parts:
                continue
            if not cpu.normalized_name or not cpu.model or cpu.inferred_from:
                continue
            # The same laptop posted twice counts once.
            known[listing.title.lower()[:40], price_eur] = _Known(
                cpu.normalized_name.lower(), cpu.generation, brand_of(listing.title),
                judged_condition(listing) == "new", listing.parsed_specs.gpu.is_dedicated is True,
                math.log(price_eur), score,
            )
        self._known = list(known.values())
        self._families: dict[tuple[str, int | None, bool], list[_Known]] = {}

    def _family(self, name: str, generation: int | None, apple: bool) -> list[_Known]:
        """The ads whose CPU is of the family ``name``, and of ``generation`` if given."""
        key = name, generation, apple
        if key not in self._families:
            self._families[key] = [
                k for k in self._known
                if k.name.startswith((name + " ", name + "-")) and generation in (None, k.generation)
                # Macs keep their price, so an old chip costs what a newer one does elsewhere.
                and (k.brand == "apple") == apple
            ]
        return self._families[key]

    def guess(self, listing: Listing, price_eur: float | None) -> CpuGuess | None:
        """The score of the CPU ``listing`` names only by family; None when it
        names a model or none at all, or when too few ads tell."""
        cpu = listing.parsed_specs.cpu
        if not names_only_a_family(cpu):
            return None
        family = _GENERATION_RE.sub("", cpu.normalized_name.lower())
        brand = brand_of(listing.title)
        ads = self._family(family, cpu.generation, brand == "apple")
        new, dedicated = judged_condition(listing) == "new", listing.parsed_specs.gpu.is_dedicated is True
        same_condition = [k for k in ads if k.new == new]
        same_kind = [k for k in same_condition if k.dedicated == dedicated]
        for group in ([k for k in same_kind if k.brand == brand], same_kind, same_condition, ads):
            if len(group) >= MIN_ADS:
                break
        else:
            return None
        median = statistics.median(k.score for k in group)
        if not price_eur or price_eur <= 0:
            return CpuGuess(round(median, 1), round(median, 1))
        near = sorted(group, key=lambda k: abs(k.log_price - math.log(price_eur)))[:NEAREST]
        return CpuGuess(round(statistics.median(k.score for k in near), 1), round(median, 1))
