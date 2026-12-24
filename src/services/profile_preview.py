"""What a profile would find among the ads stored now: the "Help me choose"
page's results, before anything is saved.

:func:`preview_steps` scores the ads as a check does and says how many fit and
which are best, which condition costs the most ads when few fit, which ads
might fit but leave something out, and what the budget usually buys.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Sequence

from src.config import AppConfig, ProfileFilters, SearchProfile
from src.models.domain import Listing
from src.services.condition import judged_condition
from src.services.cpu_age import launch_year
from src.services.laptop_models import brand_of
from src.services.market_price import MarketPrices
from src.services.profile_builder import Answers, answers_like, build, changes_like, limit_text, minimums
from src.services.scoring_engine import (
    ExcludedListing,
    ScoredListing,
    ScoringEngine,
    ScoringResult,
    market_prices_steps,
    score_listings_steps,
    size_class,
)
from src.utils.i18n import _
from src.utils.pacing import Steps

__all__ = ["FEW_ADS", "Market", "Preview", "Usual", "like_steps", "market_steps", "preview_steps"]

#: Fewer ads than this, and the page says which condition costs the most.
FEW_ADS = 20
BEST = 3
#: A condition is loosened up to this much of the budget.
_BUDGET_STEPS = (1.1, 1.25, 1.5)
_MOST_LOOSENED = 4
_MOST_UNSAID = 5
#: Ads near the budget needed to say what it usually buys.
_USUAL_ADS = 15


@dataclass(frozen=True)
class Market:
    """The ads for sale, and what scoring them needs."""

    ads: Sequence[Listing]
    prices: MarketPrices | None
    provider: Any


@dataclass(frozen=True)
class Loosened:
    """A condition set less strictly: what that brings."""

    text: str
    more: int
    answers: Answers


@dataclass(frozen=True)
class Unsaid:
    """An ad that may fit, but leaves something out."""

    listing: Listing
    missing: str


@dataclass(frozen=True)
class Usual:
    """What laptops at about this price are like."""

    low: float
    high: float
    cpu: str | None
    ram_gb: int | None
    year: int | None
    #: "new", "used", or None when neither prevails.
    condition: str | None


@dataclass(frozen=True)
class Change:
    """"Like this one, but…": answers that ask for something better."""

    key: str
    answers: Answers
    #: Ads that fit them; None where as many do as before, in another order.
    finds: int | None


@dataclass(frozen=True)
class Example:
    ad: ScoredListing
    changes: tuple[Change, ...]


@dataclass(frozen=True)
class Preview:
    profile: SearchProfile
    fits: int
    best: Sequence[Example]
    loosened: Sequence[Loosened]
    unsaid: Sequence[Unsaid]
    unsaid_count: int
    usual: Usual | None


def market_steps(storage: Any, provider: Any, *, gone_since: datetime) -> Steps[Market]:
    """The ads now for sale and their prices, as a check has them."""
    ads = yield from storage.active_listings_steps()
    gone = yield from storage.gone_listings_steps(seen_since=gone_since)
    prices = yield from market_prices_steps([*ads, *gone], provider)
    return Market(ads, prices, provider)


def _judged(listing: Listing, market: Market, config: AppConfig) -> tuple[float | None, float | None, float | None]:
    """The CPU and graphics score a check would give ``listing``, and what such
    laptops usually cost in BAM."""
    everything = SearchProfile(name="any", weights={"cpu_score": 50, "gpu_score": 50})
    engine = ScoringEngine(everything, market.provider, config, market=market.prices)
    result = engine.score(
        [listing.model_copy(update={"status": "active"})], allow_sponsored=True, allow_missing_price=True
    )
    if not result.scored_listings:
        return None, None, None
    ad = result.scored_listings[0]
    cpu, gpu = ad.component_scores["cpu_score"], ad.component_scores["gpu_score"]
    usual, rate = None, config.exchange_rates.to_eur(1, "BAM")
    if market.prices is not None and rate:
        expected = market.prices.expected_eur(listing, cpu, gpu, price_eur=ad.effective_price_eur)
        usual = expected and expected / rate
    return cpu, gpu, usual


def like_steps(
    listing: Listing, but: str | None, market: Market, config: AppConfig, *, now: datetime
) -> Steps[tuple[Answers, Answers | None] | None]:
    """The answers that ask for laptops like an ad's, and those for ones that
    are "cheaper", "faster" and so on; None for an ad without a price."""
    cpu, gpu, usual = _judged(listing, market, config)
    answers = answers_like(listing, cpu, gpu, usual)
    if answers is None or not but:
        return answers and (answers, None)
    found = yield from score_listings_steps(
        market.ads, build(answers), market.provider, config, now=now, market=market.prices
    )
    offers = [changed for key, changed in changes_like(answers, listing, cpu, gpu) if key == but]
    best = next((changed for changed in offers if _finds(changed, found, config)), None)
    return answers, best or next(iter(offers), None)


def _finds(answers: Answers, found: ScoringResult, config: AppConfig) -> int:
    """How many of the ads ``found`` still fit ``answers`` that ask for more; 0
    if none is sure to be of the sizes asked for."""
    least = {m.limit.key: m.value or 0 for m in minimums(answers)}
    budget = config.exchange_rates.to_eur(answers.budget, "BAM")
    fits, sized = 0, False
    for sl in found.scored_listings:
        size = size_class(sl.listing.parsed_specs.screen_size_inches)
        if (
            (budget is None or sl.effective_price_eur is None or sl.effective_price_eur <= budget)
            and (sl.component_scores["cpu_score"] or 0) >= least["cpu_min_score"]
            and (sl.component_scores["gpu_score"] or 0) >= least["gpu_min_score"]
            and (not answers.size_must or size is None or size in answers.sizes)
        ):
            fits += 1
            sized = sized or size in answers.sizes
    return fits if sized or not answers.size_must else 0


def _example(sl: ScoredListing, answers: Answers, found: ScoringResult, config: AppConfig) -> Example:
    """An ad that fits, with the changes that would find another."""
    changes: dict[str, Change] = {}
    for key, changed in changes_like(
        answers, sl.listing, sl.component_scores["cpu_score"], sl.component_scores["gpu_score"]
    ):
        if key in changes:
            continue
        # A better screen only counts for more: as many ads fit as before.
        finds = None if key == "screen" else _finds(changed, found, config)
        if finds != 0:
            changes[key] = Change(key, changed, finds)
    return Example(sl, tuple(changes.values()))


def preview_steps(answers: Answers, market: Market, config: AppConfig, *, now: datetime) -> Steps[Preview]:
    profile = build(answers)

    def score(ads: Sequence[Listing], wanted: SearchProfile = profile) -> Steps[ScoringResult]:
        return score_listings_steps(ads, wanted, market.provider, config, now=now, market=market.prices)

    found = yield from score(market.ads)
    loosened: list[Loosened] = []
    if found.scored_count < FEW_ADS:
        loosened = yield from _loosened(answers, found.excluded_listings, score)
    unsaid = yield from _unsaid(profile, found.excluded_listings, score)
    return Preview(
        profile=profile,
        fits=found.scored_count,
        best=[_example(sl, answers, found, config) for sl in _different(found.scored_listings, BEST)],
        loosened=loosened,
        unsaid=unsaid[:_MOST_UNSAID],
        unsaid_count=len(unsaid),
        usual=_usual(answers, market),
    )


def _different(scored: Sequence[ScoredListing], count: int) -> list[ScoredListing]:
    """The first ``count``, each laptop once: shops post the same one often."""
    out: list[ScoredListing] = []
    seen: set[tuple[Any, ...]] = set()
    for sl in scored:
        key = (sl.listing.title.lower(), sl.listing.price)
        if key not in seen:
            seen.add(key)
            out.append(sl)
            if len(out) == count:
                break
    return out


# --------------------------------------------------------------------------- #
# Which condition costs the most
# --------------------------------------------------------------------------- #


def _looser(answers: Answers, limit: str) -> list[tuple[str, Answers]]:
    """Ways to ask less of ``limit``, from the smallest step on."""
    own = {m.limit.key: m for m in minimums(answers)}
    if limit in own and own[limit].value is not None:
        row = own[limit]
        lower = [least for least, _text in reversed(row.limit.choices) if least < row.value]
        return [
            (
                _("{what}: {less} instead of {now}", what=_(row.limit.label), less=limit_text(limit, least), now=row.text)
                if least is not None else _("{what}: any, instead of {now}", what=_(row.limit.label), now=row.text),
                replace(answers, limits={**answers.limits, limit: least}),
            )
            for least in [*lower, None]
        ]
    if limit == "price_max" and answers.budget:
        budgets = [float(round(answers.budget * more, -1)) for more in _BUDGET_STEPS]
        return [(_("Up to {budget} BAM", budget=f"{b:g}"), replace(answers, budget=b)) for b in budgets]
    if limit == "price_min":
        return [(_("No lowest price"), replace(answers, price_min=None))]
    if limit == "max_listing_age_hours":
        return [(_("Older ads too"), replace(answers, max_age_days=None))]
    if limit == "storage_type_required":
        return [(_("Any drive, also a hard disk"), replace(answers, any_drive=True))]
    if limit == "sizes":
        return [(_("Any size"), replace(answers, size_must=False))]
    if limit == "makes":
        return [(_("Any make"), replace(answers, make_must=False))]
    return []


def _loosened(answers: Answers, excluded: Sequence[ExcludedListing], score: Any) -> Steps[list[Loosened]]:
    """The conditions that alone keep ads out, by how many a smaller demand brings."""
    alone: dict[str, list[Listing]] = defaultdict(list)
    for ad in excluded:
        limits = {u.limit for u in ad.unmet}
        if len(limits) == 1:
            alone[limits.pop()].append(ad.listing)
    out: list[Loosened] = []
    for limit, ads in alone.items():
        for text, less in _looser(answers, limit):
            result = yield from score(ads, build(less))
            if result.scored_count:
                out.append(Loosened(text, result.scored_count, less))
                break
    return sorted(out, key=lambda x: -x.more)[:_MOST_LOOSENED]


# --------------------------------------------------------------------------- #
# Ads that leave something out
# --------------------------------------------------------------------------- #

_UNSAID = {
    "ram_min_gb": "the memory",
    "storage_min_gb": "the drive's size",
    "storage_type_required": "the kind of drive",
    "cpu_min_score": "the processor",
    "gpu_min_score": "the graphics",
}


def _unsaid(profile: SearchProfile, excluded: Sequence[ExcludedListing], score: Any) -> Steps[list[Unsaid]]:
    """The ads kept out only by what they don't say, likeliest first."""
    open_ads = {
        (ad.listing.source, ad.listing.listing_id): ad for ad in excluded
        if ad.unmet and all(u.unsaid and u.limit in _UNSAID for u in ad.unmet)
    }
    if not open_ads:
        return []
    # The hardware is judged only once the rest fits, so look at it without the rest.
    filters = ProfileFilters.model_validate({
        k: v for k, v in profile.filters.model_dump(exclude_none=True).items()
        if k not in ("ram_min_gb", "storage_min_gb", "storage_type_required")
    })
    result = yield from score(
        [ad.listing for ad in open_ads.values()], profile.model_copy(update={"filters": filters})
    )
    likely = [sl.listing for sl in result.scored_listings]
    likely += [ad.listing for ad in result.excluded_listings if all(u.unsaid for u in ad.unmet)]
    slow = {(ad.listing.source, ad.listing.listing_id): ad.unmet for ad in result.excluded_listings}
    out: list[Unsaid] = []
    for listing in likely:
        key = (listing.source, listing.listing_id)
        limits = dict.fromkeys(u.limit for u in (*open_ads[key].unmet, *slow.get(key, ())))
        out.append(Unsaid(listing, ", ".join(_(_UNSAID[limit]) for limit in limits)))
    return out


# --------------------------------------------------------------------------- #
# What the budget buys
# --------------------------------------------------------------------------- #


def _usual(answers: Answers, market: Market) -> Usual | None:
    """What laptops a little under the budget are like, MacBooks and others apart."""
    if answers.budget is None:
        return None
    high = answers.budget
    mac = "mac" in answers.uses
    for share in (0.9, 0.8, 0.7):
        low = high * share
        near = [
            ad for ad in market.ads
            if ad.price_bam is not None and low <= ad.price_bam <= high and not ad.is_accessory_or_parts
            and (brand_of(ad.title) == "apple") == mac
        ]
        if len(near) >= _USUAL_ADS:
            break
    else:
        return None
    named = []
    for ad in near:
        cpu = ad.parsed_specs.cpu
        found = market.provider.get_cpu_score(cpu.normalized_name) if cpu.model and cpu.normalized_name else None
        if found is not None:
            named.append((getattr(found, "score", found), cpu.normalized_name))
    named.sort()
    rams = [ad.parsed_specs.ram_gb for ad in near if ad.parsed_specs.ram_gb]
    years = [year for _score, name in named if (year := launch_year(name))]
    new = sum(judged_condition(ad) == "new" for ad in near) / len(near)
    return Usual(
        low=low,
        high=high,
        cpu=named[len(named) // 2][1] if named else None,
        ram_gb=statistics.mode(rams) if rams else None,
        year=round(statistics.median(years)) if years else None,
        condition="new" if new >= 0.6 else "used" if new <= 0.4 else None,
    )
