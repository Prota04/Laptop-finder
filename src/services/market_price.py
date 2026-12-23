"""What ads with the same hardware ask: the market side of the price score.

The price score used to measure only where an ad's price sits in the
profile's budget, 100 at its minimum and 0 at its maximum. Within any budget
that made the cheapest ads win: ads in one budget differ much less in their
hardware scores than in their price, so a dearer ad with clearly better
hardware could not make up the difference.

:class:`MarketPrices` compares the price with what the market asks for the
same hardware instead. It is a least-squares fit, over the active ads with a
usable price and a known CPU, of the log of the asking price on:

* the CPU and GPU benchmark scores (0–100);
* log2 of the RAM and of the storage size;
* the condition: new, or refurbished, against used and the rest;
* whether it is an Apple laptop, which keeps a brand premium;
* whether the title names a budget line (Aspire, Vivobook, HP 250, V15...)
  or a business or premium one (ThinkPad, EliteBook, ProBook, Yoga...);
* for new ads, a slope of their own on CPU and GPU, and on the line: shops
  price hardware differently from private sellers.

Ads far off the first fit (parts, typos, placeholder prices) are left out of
a second one. With fewer than :data:`MIN_ADS` ads to learn from there is no
guide, and the price is judged by the budget alone.

On December 2026 data (2,396 ads) the fit explains about 80% of the spread
in log prices, every group of ads (new or used, budget, gaming, Apple) comes
out within a few percent of its market, and the typical miss is about ±24%.

Without the line, new budget-line ads came out 12% under their market and
new business ones 12% over it (3,943 ads, December 2026); with it, every
line is within 2% and the typical miss fell from ±22% to ±20%. New ads in a
low budget still rank high (12 of Programming's top 20): they ask well under
new laptops of the same line and hardware, as far as titles tell.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass
from typing import Iterable, NamedTuple

from src.models.domain import Listing
from src.services.condition import judged_condition
from src.services.family_cpu import CpuGuess, FamilyCpus

__all__ = [
    "MIN_ADS",
    "MarketPrices",
    "PriceJudgement",
    "Sample",
]

#: Ads needed to learn from; with fewer, the price is judged by the budget alone.
MIN_ADS = 200
#: Asking prices (effective EUR) taken as real; outside it, placeholders or typos.
PRICE_RANGE_EUR = (50.0, 10_000.0)
#: An ad more than this many typical misses off the first fit is left out of
#: the second.
OUTLIER_MISSES = 2.5
#: Points per typical miss below (or above) what similar ads ask: 50 is the
#: same price, 100 is two typical misses below it, 0 two above.
POINTS_PER_MISS = 25.0


class PriceJudgement(NamedTuple):
    """How an ad's price compares with what ads with its hardware ask."""

    #: 0–100: 50 is what similar ads ask, more is cheaper.
    points: float
    #: What ads with the same hardware ask, in EUR.
    expected_eur: float


class Sample(NamedTuple):
    """One ad to learn from: its price (effective EUR) and hardware scores."""

    listing: Listing
    price_eur: float | None
    cpu: float | None
    gpu: float | None


def _is_apple(listing: Listing) -> bool:
    cpu = (listing.parsed_specs.cpu.normalized_name or "").lower()
    return cpu.startswith("apple") or "macbook" in listing.title.lower()


_BUSINESS_RE = re.compile(
    r"\b(?:thinkpad|thinkbook|elitebook|probook|zbook|omnibook|latitude|precision|xps|yoga"
    r"|zenbook|spectre|surface)\b",
    re.I,
)
#: "HP 15" and "HP 250 G9" are lines, "HP 15.6" a screen size.
_BUDGET_RE = re.compile(
    r"\b(?:aspire|extensa|vivobook|2[45][05]\s?r?\s*g\d{1,2}|v1[457]|hp\s*1[457](?![.,]\d))\b", re.I
)


def _lines(listing: Listing) -> tuple[float, float]:
    """(budget line, business or premium line) named in the title, as 1.0 or 0.0."""
    if _BUSINESS_RE.search(listing.title):
        return 0.0, 1.0
    return (1.0 if _BUDGET_RE.search(listing.title) else 0.0), 0.0


def _row(listing: Listing, cpu: float, gpu: float, ram_gb: float, storage_gb: float) -> list[float]:
    condition = judged_condition(listing)
    new = 1.0 if condition == "new" else 0.0
    budget, business = _lines(listing)
    return [
        1.0,
        cpu,
        gpu,
        math.log2(max(ram_gb, 1.0)),
        math.log2(max(storage_gb, 16.0)),
        new,
        1.0 if condition == "refurbished" else 0.0,
        1.0 if _is_apple(listing) else 0.0,
        budget,
        business,
        new * cpu,
        new * gpu,
        new * budget,
        new * business,
    ]


def _least_squares(rows: list[list[float]], targets: list[float]) -> list[float]:
    """Coefficients minimising the squared error (normal equations).

    A tiny ridge on every coefficient but the constant keeps a column the
    data never sets (no new ads, say) solvable: its coefficient comes out 0.
    """
    k = len(rows[0])
    a = [[0.0] * k for _ in range(k)]
    b = [0.0] * k
    for row, t in zip(rows, targets):
        for i in range(k):
            ri = row[i]
            if ri == 0.0:
                continue
            b[i] += ri * t
            ai = a[i]
            for j in range(k):
                ai[j] += ri * row[j]
    for i in range(1, k):
        a[i][i] += 1e-6
    # Gaussian elimination with partial pivoting.
    m = [a[i] + [b[i]] for i in range(k)]
    for c in range(k):
        p = max(range(c, k), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        pivot = m[c][c]
        for r in range(k):
            if r != c and m[r][c] != 0.0:
                f = m[r][c] / pivot
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][k] / m[i][i] for i in range(k)]


def _misses(coefficients: list[float], rows: list[list[float]], targets: list[float]) -> list[float]:
    return [t - sum(c * x for c, x in zip(coefficients, row)) for row, t in zip(rows, targets)]


@dataclass(frozen=True)
class MarketPrices:
    """What ads ask for given hardware, learnt from the stored ads."""

    coefficients: tuple[float, ...]
    #: Standard deviation of the log-price misses: ±24% is about 0.215.
    typical_miss: float
    #: Ads the final fit learnt from.
    ads: int
    #: Stand-ins for what an ad leaves unstated: the medians of the ads learnt from.
    gpu_default: float
    ram_default_gb: float
    storage_default_gb: float
    #: Which CPUs the ads name in full, to score the ones named only by family.
    families: FamilyCpus | None = None

    def guess_cpu(self, listing: Listing, price_eur: float | None) -> CpuGuess | None:
        """The score of a CPU the ad names only by family, from similar ads."""
        return self.families.guess(listing, price_eur) if self.families is not None else None

    @classmethod
    def fit(cls, samples: Iterable[Sample]) -> MarketPrices | None:
        """Learn from ``samples``; None with fewer than :data:`MIN_ADS` usable."""
        lo, hi = PRICE_RANGE_EUR
        usable = [
            s for s in samples
            if s.price_eur is not None and lo <= s.price_eur <= hi
            and s.cpu is not None and not s.listing.is_accessory_or_parts
            and judged_condition(s.listing) != "damaged" and "lot" not in s.listing.parsed_specs.faults
        ]
        if len(usable) < MIN_ADS:
            return None
        gpus = [s.gpu for s in usable if s.gpu is not None]
        rams = [s.listing.parsed_specs.ram_gb for s in usable if s.listing.parsed_specs.ram_gb]
        disks = [s.listing.parsed_specs.storage_gb for s in usable if s.listing.parsed_specs.storage_gb]
        defaults = (
            float(statistics.median(gpus)) if gpus else 0.0,
            float(statistics.median(rams)) if rams else 8.0,
            float(statistics.median(disks)) if disks else 256.0,
        )

        def row(s: Sample) -> list[float]:
            specs = s.listing.parsed_specs
            return _row(
                s.listing, s.cpu, defaults[0] if s.gpu is None else s.gpu,
                specs.ram_gb or defaults[1], specs.storage_gb or defaults[2],
            )

        rows = [row(s) for s in usable]
        targets = [math.log(s.price_eur) for s in usable]
        coefficients = _least_squares(rows, targets)
        misses = _misses(coefficients, rows, targets)
        spread = statistics.pstdev(misses)
        if not spread > 0.0:  # every price explained exactly: no misses to judge by
            return None
        kept = [i for i, e in enumerate(misses) if abs(e) <= OUTLIER_MISSES * spread]
        rows = [rows[i] for i in kept]
        targets = [targets[i] for i in kept]
        coefficients = _least_squares(rows, targets)
        spread = statistics.pstdev(_misses(coefficients, rows, targets))
        if not math.isfinite(spread) or spread <= 0.0:
            return None
        return cls(
            coefficients=tuple(coefficients),
            typical_miss=spread,
            ads=len(rows),
            gpu_default=defaults[0],
            ram_default_gb=defaults[1],
            storage_default_gb=defaults[2],
        )

    def expected_eur(self, listing: Listing, cpu: float | None, gpu: float | None) -> float | None:
        """What ads with this hardware ask; None without a CPU score.

        Unstated GPU, RAM and storage count as the medians of the ads learnt
        from (the confidence score already marks them as unknown).
        """
        if cpu is None:
            return None
        specs = listing.parsed_specs
        row = _row(
            listing, cpu, self.gpu_default if gpu is None else gpu,
            specs.ram_gb or self.ram_default_gb, specs.storage_gb or self.storage_default_gb,
        )
        return math.exp(sum(c * x for c, x in zip(self.coefficients, row)))

    def judge(
        self, listing: Listing, price_eur: float | None, cpu: float | None, gpu: float | None
    ) -> PriceJudgement | None:
        """How ``price_eur`` compares with what ads with this hardware ask."""
        if price_eur is None or price_eur <= 0:
            return None
        expected = self.expected_eur(listing, cpu, gpu)
        if expected is None:
            return None
        misses = math.log(expected / price_eur) / self.typical_miss
        points = min(max(50.0 + POINTS_PER_MISS * misses, 0.0), 100.0)
        return PriceJudgement(round(points, 1), expected)
