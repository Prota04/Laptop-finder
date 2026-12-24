"""What ads for the same laptop ask: the market side of the price score.

Where a price sits in the profile's budget says little: within any budget the
cheapest ads would win, as ads in one budget differ much less in their hardware
scores than in their price.

:class:`MarketPrices` compares the price with what the market asks instead. It
learns from every ad of the last weeks, still for sale or not, in two steps:

1. A least-squares fit of the log of the asking price on what the ad says of
   the laptop: the CPU and GPU scores, how old the CPU is, the RAM (size and
   type), the storage, the screen, the condition, a private seller or a shop, a
   budget or business line, Apple, and for new ads slopes of their own.
2. What ads for the same brand, then series, model and exact code ask above or
   below that fit: the median, counted more the more ads there are. An ad is
   never compared with itself or its own reposts.

Ads far off the first fit (parts, typos, placeholder prices) are left out of
a second one, and damaged laptops, lots and old laptops ticked "new" of both.
With fewer than :data:`MIN_ADS` ads to learn from there is no guide, and the
price is judged by the budget alone.

Measured on 4,696 ads of December 2026, each predicted from the others with
reposts kept together: half of the ads are off by more than 11.4% (new ones
9.4%, used ones 16.9%), and by 7.7% when the ad names an exact code. With the
hardware, condition and line alone it was 16.5, 14.5, 21.4 and 13.9%. Boosted
trees did no better, so there is no library for this.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import NamedTuple

from src.models.domain import Listing
from src.services.condition import judged_condition
from src.services.cpu_age import launch_year
from src.services.family_cpu import CpuGuess, FamilyCpus
from src.services.laptop_models import price_groups
from src.utils.pacing import Steps, finish

__all__ = [
    "Defaults",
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
#: What ads share, widest first (:func:`~src.services.laptop_models.price_groups`):
#: brand, series, model, exact code. With as many ads as this number, half of what
#: they ask above or below the fit counts; with more, more of it.
GROUP_WEIGHTS = (5.0, 3.0, 1.0, 0.3)
#: Two ads for one laptop in one city are the same seller's when their prices
#: differ by less than this (log): one voice, and no evidence about each other.
_SAME_PRICE = 0.02
#: In a group of more ads than this, one ad and its reposts change nothing.
_LARGE_GROUP = 60


class PriceJudgement(NamedTuple):
    """How an ad's price compares with what ads with its hardware ask."""

    #: 0–100: 50 is what similar ads ask, more is cheaper.
    points: float
    #: What ads for such a laptop ask, in EUR.
    expected_eur: float
    #: How many other ads for the same exact code that takes into account.
    same_laptop: int = 0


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


class Defaults(NamedTuple):
    """Stand-ins for what an ad leaves unstated: the medians of the ads learnt from."""

    gpu: float
    ram_gb: float
    storage_gb: float
    #: The year of the newest CPU: ages are counted from it.
    newest: int


def _row(listing: Listing, cpu: float, gpu: float | None, defaults: Defaults) -> list[float]:
    specs = listing.parsed_specs
    condition = judged_condition(listing)
    new = 1.0 if condition == "new" else 0.0
    shop = 1.0 if listing.seller_type == "business" else 0.0
    budget, business = _lines(listing)
    gpu = defaults.gpu if gpu is None else gpu
    year = launch_year(specs.cpu.normalized_name) or specs.year
    age = 0.0 if year is None else float(min(max(defaults.newest - year, 0), 18))
    undated = 1.0 if year is None else 0.0
    ram_type = specs.ram_type or ""
    screen = specs.screen
    return [
        1.0,
        cpu,
        math.log(max(cpu, 3.0)),
        gpu,
        math.log2(max(specs.ram_gb or defaults.ram_gb, 1.0)),
        math.log2(max(specs.storage_gb or defaults.storage_gb, 16.0)),
        new,
        1.0 if condition == "refurbished" else 0.0,
        1.0 if _is_apple(listing) else 0.0,
        budget,
        business,
        new * cpu,
        new * gpu,
        new * budget,
        new * business,
        age,
        age * age / 10.0,
        new * age,
        undated,
        new * undated,
        1.0 if "5" in ram_type else 0.0,
        1.0 if "3" in ram_type else 0.0,
        0.0 if ram_type else 1.0,
        shop,
        new * shop,
        1.0 if screen is not None and screen.panel == "OLED" else 0.0,
        1.0 if screen is not None and (screen.width_px or 0) >= 2500 else 0.0,
    ]


def _least_squares_steps(rows: list[list[float]], targets: list[float]) -> Steps[list[float]]:
    """Coefficients minimising the squared error (normal equations).

    A tiny ridge on every coefficient but the constant keeps a column the
    data never sets (no new ads, say) solvable: its coefficient comes out 0.
    """
    k = len(rows[0])
    a = [[0.0] * k for _ in range(k)]
    b = [0.0] * k
    for row, t in zip(rows, targets):
        said = [(i, x) for i, x in enumerate(row) if x]
        for at, (i, ri) in enumerate(said):
            b[i] += ri * t
            ai = a[i]
            for j, rj in said[at:]:
                ai[j] += ri * rj
        yield
    for i in range(k):
        for j in range(i):
            a[i][j] = a[j][i]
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


class LeftOut(NamedTuple):
    """An ad learnt from, and the price expected of it without it."""

    source: str
    listing_id: str
    price_eur: float
    expected_eur: float


class _Ask(NamedTuple):
    """An ad's price next to the fit, as evidence for others of its group."""

    title: str
    place: str | None
    log_price: float
    #: How far (log) it asks above the fit and its wider groups.
    above: float


def _title_key(title: str) -> str:
    return re.sub(r"\W+", "", title.lower())[:60]


def _same_seller(a: _Ask, b: _Ask) -> bool:
    return a.title == b.title or (a.place == b.place and abs(a.log_price - b.log_price) < _SAME_PRICE)


def _groups(listing: Listing) -> tuple[tuple[str, ...], ...]:
    return price_groups(listing.title, listing.description)


class _Offset(NamedTuple):
    """How far a group's ads ask above the fit, and how many different ones say so."""

    above: float
    ads: int


class _Group(NamedTuple):
    asks: tuple[_Ask, ...]
    offset: _Offset

    def without(self, own: _Ask, weight: float) -> _Offset | None:
        """The offset with ``own`` and its reposts left out; None when no ad remains."""
        return self.offset if len(self.asks) > _LARGE_GROUP else _offset(self.asks, weight, own)


def _offset(asks: Iterable[_Ask], weight: float, own: _Ask | None = None) -> _Offset | None:
    voices: dict[object, float] = {}
    for ask in asks:
        if own is None or not _same_seller(ask, own):
            voices.setdefault((ask.place, round(ask.log_price / _SAME_PRICE)), ask.above)
    if not voices:
        return None
    n = len(voices)
    return _Offset(statistics.median(voices.values()) * n / (n + weight), n)


@dataclass(frozen=True)
class MarketPrices:
    """What ads ask for a given laptop, learnt from the stored ads."""

    coefficients: tuple[float, ...]
    #: Standard deviation of the log-price misses: ±20% is about 0.18.
    typical_miss: float
    #: Ads the final fit learnt from.
    ads: int
    defaults: Defaults
    #: For brand, series, model and code: the asks of each group's ads.
    groups: tuple[dict[str, _Group], ...] = ()
    #: How each ad's price compares with what the others say of it.
    left_out: tuple[LeftOut, ...] = ()
    #: Which CPUs the ads name in full, to score the ones named only by family.
    families: FamilyCpus | None = None

    def guess_cpu(self, listing: Listing, price_eur: float | None) -> CpuGuess | None:
        """The score of a CPU the ad names only by family, from similar ads."""
        return self.families.guess(listing, price_eur) if self.families is not None else None

    @classmethod
    def fit(cls, samples: Iterable[Sample]) -> MarketPrices | None:
        """Learn from ``samples``; None with fewer than :data:`MIN_ADS` usable."""
        return finish(cls.fit_steps(samples))

    @classmethod
    def fit_steps(cls, samples: Iterable[Sample]) -> Steps[MarketPrices | None]:
        usable = [s for s in samples if _usable(s)]
        if len(usable) < MIN_ADS:
            return None
        specs = [s.listing.parsed_specs for s in usable]

        def median(values: Iterable[float | None], default: float) -> float:
            known = [v for v in values if v]
            return float(statistics.median(known)) if known else default

        defaults = Defaults(
            gpu=median((s.gpu for s in usable), 0.0),
            ram_gb=median((x.ram_gb for x in specs), 8.0),
            storage_gb=median((x.storage_gb for x in specs), 256.0),
            newest=max((launch_year(x.cpu.normalized_name) or 0 for x in specs)) or 2026,
        )
        rows = []
        for s in usable:
            rows.append(_row(s.listing, s.cpu, s.gpu, defaults))
            yield
        targets = [math.log(s.price_eur) for s in usable]
        misses = _misses((yield from _least_squares_steps(rows, targets)), rows, targets)
        yield
        spread = statistics.pstdev(misses)
        if not spread > 1e-9:  # every price explained exactly: no misses to judge by
            return None
        kept = [i for i, e in enumerate(misses) if abs(e) <= OUTLIER_MISSES * spread]
        coefficients = yield from _least_squares_steps([rows[i] for i in kept], [targets[i] for i in kept])

        # What each group asks above or below the fit, then the narrower ones
        # above or below that.
        above = _misses(coefficients, rows, targets)
        keys = []
        for s in usable:
            keys.append(_groups(s.listing))
            yield
        levels: list[dict[str, _Group]] = []
        for level, weight in enumerate(GROUP_WEIGHTS):
            asks: dict[str, list[_Ask]] = {}
            for s, target, a, k in zip(usable, targets, above, keys):
                for key in k[level]:
                    asks.setdefault(key, []).append(
                        _Ask(_title_key(s.listing.title), s.listing.location, target, a))
            groups = {}
            for key, group in asks.items():
                groups[key] = _Group(tuple(group), _offset(group, weight))
                yield
            above = [
                a - (statistics.fmean(groups[key].offset.above for key in k[level]) if k[level] else 0.0)
                for a, k in zip(above, keys)
            ]
            levels.append(groups)

        market = cls(
            coefficients=tuple(coefficients), typical_miss=spread, ads=len(kept),
            defaults=defaults, groups=tuple(levels),
        )
        # Each ad judged as it will be: without itself.
        left_out = []
        for s, row, target in zip(usable, rows, targets):
            expected_eur = market._expected(s.listing, row, target)[0]
            left_out.append(LeftOut(s.listing.source, s.listing.listing_id, s.price_eur, expected_eur))
            yield
        left = [math.log(ad.expected_eur / ad.price_eur) for ad in left_out]
        limit = OUTLIER_MISSES * statistics.pstdev(left)
        spread = statistics.pstdev([e for e in left if abs(e) <= limit])
        if not math.isfinite(spread) or not spread > 1e-9:
            return None
        return replace(market, typical_miss=spread, left_out=tuple(left_out))

    def _expected(self, listing: Listing, row: list[float], log_price: float | None) -> tuple[float, int]:
        """The price expected in EUR, and how many ads for the same code tell."""
        log_expected = sum(c * x for c, x in zip(self.coefficients, row))
        own = _Ask(_title_key(listing.title), listing.location, log_price or 0.0, 0.0)
        same = 0
        for keys, groups, weight in zip(_groups(listing), self.groups, GROUP_WEIGHTS):
            found = [o for key in keys if key in groups and (o := groups[key].without(own, weight))]
            if found:
                log_expected += statistics.fmean(o.above for o in found)
            same = max((o.ads for o in found), default=0)  # of the last level, the exact codes
        return math.exp(log_expected), same

    def expected_eur(
        self, listing: Listing, cpu: float | None, gpu: float | None, price_eur: float | None = None
    ) -> float | None:
        """What ads for such a laptop ask; None without a CPU score.

        Unstated GPU, RAM and storage count as the medians of the ads learnt
        from (the confidence score already marks them as unknown).
        """
        if cpu is None:
            return None
        log_price = math.log(price_eur) if price_eur else None
        return self._expected(listing, _row(listing, cpu, gpu, self.defaults), log_price)[0]

    def judge(
        self, listing: Listing, price_eur: float | None, cpu: float | None, gpu: float | None
    ) -> PriceJudgement | None:
        """How ``price_eur`` compares with what ads for such a laptop ask."""
        if price_eur is None or price_eur <= 0 or cpu is None:
            return None
        log_price = math.log(price_eur)
        expected, same = self._expected(listing, _row(listing, cpu, gpu, self.defaults), log_price)
        points = 50.0 + POINTS_PER_MISS * (math.log(expected) - log_price) / self.typical_miss
        return PriceJudgement(round(min(max(points, 0.0), 100.0), 1), expected, same)


def _usable(s: Sample) -> bool:
    lo, hi = PRICE_RANGE_EUR
    listing = s.listing
    condition = judged_condition(listing)
    return (
        s.price_eur is not None and lo <= s.price_eur <= hi
        and s.cpu is not None and not listing.is_accessory_or_parts
        and condition != "damaged" and "lot" not in listing.parsed_specs.faults
        # An old laptop ticked "new" asks far more than others like it.
        and not (condition == "refurbished" and listing.condition == "new")
    )
