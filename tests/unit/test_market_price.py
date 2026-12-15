"""What ads with the same hardware ask (``src/services/market_price.py``) and
how it feeds the price score. Offline: made-up ads priced by a known rule."""

from __future__ import annotations

import math
import random

import pytest

from src.config import ProfileFilters
from src.services import market_price as mp
from src.services.market_price import MIN_ADS, MarketPrices, PriceJudgement, Sample
from src.services.scoring_engine import MARKET_SHARE, market_prices
from tests.unit.test_scoring_engine import FakeProvider, make_listing, make_profile, score

EUR_PER_BAM = 1 / 1.95583


#: Titles of each laptop line, and what the made-up market adds to the log price.
LINES = {None: ("Lenovo IdeaPad", 0.0), "budget": ("Acer Aspire 3", -0.25),
         "business": ("Lenovo ThinkPad T14", 0.2)}


def rule_eur(cpu: float, gpu: float, ram: int, disk: int, *, new: bool = False, apple: bool = False,
             line: str | None = None) -> float:
    """The made-up market: what an ad with this hardware asks, in EUR."""
    log = 4.0 + 0.015 * cpu + 0.01 * gpu + 0.17 * math.log2(ram) + 0.065 * math.log2(disk)
    return math.exp(log + (0.5 if new else 0.0) + (0.3 if apple else 0.0) + LINES[line][1])


def ad(listing_id: str, cpu: float, gpu: float = 10, ram: int = 16, disk: int = 512, *,
       new: bool = False, apple: bool = False, line: str | None = None,
       price_eur: float | None = None, **kw):
    """An ad with this hardware (its CPU and GPU named after their scores), at
    ``price_eur`` or, by default, the market's price."""
    if price_eur is None:
        price_eur = rule_eur(cpu, gpu, ram, disk, new=new, apple=apple, line=line)
    return make_listing(
        listing_id, "Apple MacBook Air" if apple else LINES[line][0],
        price_bam=price_eur / EUR_PER_BAM, cpu_name=f"cpu {cpu:g}", gpu_name=f"gpu {gpu:g}",
        ram_gb=ram, storage_gb=disk, condition="new" if new else "used", **kw,
    )


class Scores(FakeProvider):
    """Reads the score out of the made-up names: ``cpu 45`` scores 45."""

    def get_cpu_score(self, name):
        return float(name.split()[1]) if name.startswith("cpu ") else None

    def get_gpu_score(self, name):
        return float(name.split()[1]) if name.startswith("gpu ") else None


def the_market(n: int = 400, *, seed: int = 1, noise: float = 0.2) -> list:
    """``n`` ads of every kind, each priced at the rule times a random miss."""
    rng = random.Random(seed)
    ads = []
    for i in range(n):
        cpu, gpu = round(rng.uniform(10, 90), 1), rng.choice([8, 10, 14, 30, 50])
        ram, disk = rng.choice([8, 16, 32]), rng.choice([256, 512, 1024])
        new, apple = rng.random() < 0.4, rng.random() < 0.1
        line = None if apple else rng.choice([None, "budget", "business"])
        price = rule_eur(cpu, gpu, ram, disk, new=new, apple=apple, line=line) * math.exp(rng.gauss(0, noise))
        ads.append(ad(f"M{i}", cpu, gpu, ram, disk, new=new, apple=apple, line=line, price_eur=price))
    return ads


def samples(listings) -> list[Sample]:
    s = Scores()
    return [
        Sample(l, l.effective_price_eur, s.get_cpu_score(l.parsed_specs.cpu.normalized_name),
               s.get_gpu_score(l.parsed_specs.gpu.normalized_name))
        for l in listings
    ]


@pytest.fixture(scope="module")
def market() -> MarketPrices:
    fitted = MarketPrices.fit(samples(the_market()))
    assert fitted is not None
    return fitted


def expected(market: MarketPrices, cpu, gpu=10, ram=16, disk=512, **kw) -> float:
    return market.expected_eur(ad("X", cpu, gpu, ram, disk, **kw), cpu, gpu)


# --------------------------------------------------------------------------- #
# Learning the market
# --------------------------------------------------------------------------- #


class TestFit:
    @pytest.mark.parametrize(
        ("cpu", "gpu", "ram", "disk", "new", "apple", "line"),
        [
            (25, 8, 8, 256, False, False, None),
            (50, 14, 16, 512, False, False, None),
            (80, 50, 32, 1024, False, False, None),
            (50, 14, 16, 512, True, False, None),
            (50, 14, 16, 512, False, True, None),
            (50, 14, 16, 512, False, False, "budget"),
            (50, 14, 16, 512, True, False, "budget"),
            (50, 14, 16, 512, True, False, "business"),
        ],
    )
    def test_learns_what_the_hardware_is_worth(self, market, cpu, gpu, ram, disk, new, apple, line):
        truth = rule_eur(cpu, gpu, ram, disk, new=new, apple=apple, line=line)
        got = expected(market, cpu, gpu, ram, disk, new=new, apple=apple, line=line)
        assert got == pytest.approx(truth, rel=0.08)

    @pytest.mark.parametrize(
        ("title", "lines"),
        [
            ("Laptop HP 255 G10 R5-7530U 16GB 512GB", (1.0, 0.0)),
            ("HP 15-fd0127dx i5", (1.0, 0.0)),
            ("ASUS Vivobook 15, Core 5, 16/512 GB", (1.0, 0.0)),
            ("Lenovo V15 G4 AMN Ryzen 5", (1.0, 0.0)),
            ("Lenovo ThinkPad L13 Yoga Gen 3", (0.0, 1.0)),
            ("HP ProBook 450 G10 15.6", (0.0, 1.0)),
            ("HP 15.6\" i7-1165G7 16GB", (0.0, 0.0)),  # a screen size, not the HP 15 line
            ("Lenovo IdeaPad Slim 3", (0.0, 0.0)),
        ],
    )
    def test_reads_the_laptop_line_from_the_title(self, title, lines):
        assert mp._lines(ad("X", 50).model_copy(update={"title": title})) == lines

    def test_its_typical_miss_is_the_markets(self, market):
        assert market.typical_miss == pytest.approx(0.2, abs=0.03)
        assert market.ads >= 390  # a handful past 2.5 misses are left out

    def test_more_hardware_never_lowers_the_expected_price(self, market):
        for new in (False, True):
            assert expected(market, 40, new=new) < expected(market, 60, new=new)
            assert expected(market, 50, gpu=8, new=new) < expected(market, 50, gpu=40, new=new)
            assert expected(market, 50, ram=8, new=new) < expected(market, 50, ram=32, new=new)
            assert expected(market, 50, disk=256, new=new) < expected(market, 50, disk=1024, new=new)

    def test_needs_enough_ads(self):
        ads = samples(the_market(MIN_ADS))
        assert MarketPrices.fit(ads) is not None
        assert MarketPrices.fit(ads[:-1]) is None
        # Ads without a CPU score or a price teach nothing.
        no_cpu = [s._replace(cpu=None) for s in ads[:10]]
        no_price = [s._replace(price_eur=None) for s in ads[10:20]]
        assert MarketPrices.fit(no_cpu + no_price + ads[20:]) is None

    def test_ads_priced_exactly_alike_teach_nothing(self):
        same = [Sample(ad(f"S{i}", 50), 400.0, 50.0, 10.0) for i in range(MIN_ADS)]
        assert MarketPrices.fit(same) is None

    def test_junk_prices_and_parts_do_not_move_it(self, market):
        clean = the_market()
        junk = (
            [ad(f"J{i}", 60, price_eur=1.0) for i in range(30)]          # placeholder prices
            + [ad(f"P{i}", 60, price_eur=60.0, is_sponsored=False).model_copy(
                update={"is_accessory_or_parts": True}) for i in range(30)]  # parts only
            + [ad(f"T{i}", 30, price_eur=rule_eur(30, 10, 16, 512) * 8) for i in range(8)]  # typos
        )
        fitted = MarketPrices.fit(samples(clean + junk))
        for cpu in (25, 50, 80):
            assert expected(fitted, cpu) == pytest.approx(expected(market, cpu), rel=0.03)

    def test_without_new_ads_it_still_fits(self):
        used = [l for l in the_market(700) if l.condition == "used"]
        fitted = MarketPrices.fit(samples(used))
        assert expected(fitted, 50) == pytest.approx(rule_eur(50, 10, 16, 512), rel=0.08)


# --------------------------------------------------------------------------- #
# Judging a price
# --------------------------------------------------------------------------- #


class TestJudge:
    def test_points_follow_how_far_the_price_is_from_the_market(self, market):
        listing = ad("X", 50)
        fair = expected(market, 50)
        miss = market.typical_miss
        assert market.judge(listing, fair, 50, 10) == PriceJudgement(50.0, pytest.approx(fair))
        assert market.judge(listing, fair * math.exp(-miss), 50, 10).points == 75.0
        assert market.judge(listing, fair * math.exp(-2 * miss), 50, 10).points == 100.0
        assert market.judge(listing, fair * math.exp(2 * miss), 50, 10).points == 0.0
        assert market.judge(listing, fair / 10, 50, 10).points == 100.0  # capped

    def test_no_cpu_or_no_price_no_judgement(self, market):
        assert market.judge(ad("X", 50), 400.0, None, 10) is None
        assert market.judge(ad("X", 50), None, 50, 10) is None

    def test_unstated_parts_count_as_the_typical_ad(self, market):
        unstated = make_listing("U", cpu_name="cpu 50", gpu_name=None, ram_gb=None, storage_gb=None)
        typical = make_listing("T", cpu_name="cpu 50", ram_gb=int(market.ram_default_gb),
                               storage_gb=int(market.storage_default_gb))
        assert market.expected_eur(unstated, 50, None) == pytest.approx(
            market.expected_eur(typical, 50, market.gpu_default))


# --------------------------------------------------------------------------- #
# In the price score
# --------------------------------------------------------------------------- #


class FixedMarket:
    """Judges every price ``ratio`` times what similar ads ask, at ``points``."""

    def __init__(self, points: float = 50.0, ratio: float = 1.0) -> None:
        self.points, self.ratio = points, ratio

    def judge(self, listing, price_eur, cpu, gpu):
        if cpu is None:
            return None
        return PriceJudgement(self.points, price_eur / self.ratio)


BUDGET = ProfileFilters(price_min=300, price_max=900)


class TestPriceScore:
    def test_blends_the_market_with_the_budget(self):
        res = score([ad("A", 50, price_eur=450 * EUR_PER_BAM)], make_profile(filters=BUDGET),
                    Scores(), market=FixedMarket(points=80))
        # 450 KM is a quarter of the way up the 300–900 KM budget: 75 points.
        assert res.scored_listings[0].component_scores["price_value"] == pytest.approx(
            MARKET_SHARE * 80 + (1 - MARKET_SHARE) * 75, abs=0.1)

    def test_without_a_market_the_budget_alone_decides(self):
        res = score([ad("A", 50, price_eur=450 * EUR_PER_BAM)], make_profile(filters=BUDGET), Scores())
        assert res.scored_listings[0].component_scores["price_value"] == pytest.approx(75, abs=0.1)

    def test_better_hardware_at_its_market_price_beats_a_cheaper_weaker_ad(self):
        """The bias this fixes: a dearer ad with clearly better hardware lost
        to any cheaper one, however little better the cheaper one's price was."""
        listings = the_market()
        weak = ad("WEAK", 40, price_eur=400 * EUR_PER_BAM)
        strong = ad("STRONG", 80, price_eur=850 * EUR_PER_BAM)
        profile = make_profile(filters=BUDGET, weights={"price_value": 50, "cpu_score": 50})
        before = score([weak, strong], profile, Scores())
        assert [s.listing.listing_id for s in before.scored_listings] == ["WEAK", "STRONG"]

        market = market_prices(listings, Scores())
        assert market.judge(strong, strong.effective_price_eur, 80, 10).points > 50  # fairly priced or better
        after = score([weak, strong], profile, Scores(), market=market)
        assert [s.listing.listing_id for s in after.scored_listings] == ["STRONG", "WEAK"]

    def test_with_equal_hardware_the_cheaper_ad_still_wins(self):
        market = market_prices(the_market(), Scores())
        res = score([ad("DEAR", 50, price_eur=700 * EUR_PER_BAM), ad("CHEAP", 50, price_eur=500 * EUR_PER_BAM)],
                    make_profile(filters=BUDGET), Scores(), market=market)
        by_id = {s.listing.listing_id: s for s in res.scored_listings}
        assert by_id["CHEAP"].component_scores["price_value"] > by_id["DEAR"].component_scores["price_value"]
        assert res.scored_listings[0].listing.listing_id == "CHEAP"

    def test_an_ad_the_market_cannot_judge_counts_as_fairly_priced(self):
        unknown = make_listing("U", price_bam=450, cpu_name=None)
        res = score([unknown], make_profile(filters=BUDGET), Scores(), market=FixedMarket(points=100))
        scored = res.scored_listings[0]
        assert scored.component_scores["price_value"] == pytest.approx(
            MARKET_SHARE * 50 + (1 - MARKET_SHARE) * 75, abs=0.1)
        assert "with the CPU unknown, it is not compared with similar ads" in scored.reasons[0]

    @pytest.mark.parametrize(
        ("ratio", "start", "says"),
        [
            (0.75, "Strong price:", "25% below what ads with similar hardware ask"),
            (1.20, "High price:", "20% above what ads with similar hardware ask"),
            (1.05, "Fair price:", "is close to what ads with similar hardware ask"),
        ],
    )
    def test_the_reason_says_how_the_price_compares(self, ratio, start, says):
        res = score([ad("A", 50, price_eur=300)], make_profile(filters=ProfileFilters(price_max=900)),
                    Scores(), market=FixedMarket(ratio=ratio))
        reason = res.scored_listings[0].reasons[0]
        assert reason.startswith(start) and says in reason
        assert f"(about {300 / ratio:.0f} EUR)" in reason

    def test_market_prices_learns_from_the_scored_ads(self, monkeypatch):
        listings = the_market(50)
        assert market_prices(listings, Scores()) is None  # under MIN_ADS
        monkeypatch.setattr(mp, "MIN_ADS", 40)
        fitted = market_prices(listings, Scores())
        assert fitted is not None and fitted.ads <= 50
