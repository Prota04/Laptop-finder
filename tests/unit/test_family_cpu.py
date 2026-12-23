"""CPUs named only by their family, scored from the ads that name theirs."""

from __future__ import annotations

from src.models.domain import CpuSpecs, GpuSpecs
from src.services.family_cpu import MIN_ADS, FamilyCpus
from src.services.hardware_benchmarks import BenchmarkMatch
from src.services.scoring_engine import market_prices
from tests.unit.test_scoring_engine import make_listing, make_profile, score

BAM_PER_EUR = 1.95583


def ad(listing_id, cpu, price_eur=400.0, *, title="HP laptop", model=None, generation=None, dedicated=False,
       inferred_from=None, condition="used"):
    listing = make_listing(listing_id, title, price_bam=price_eur * BAM_PER_EUR, condition=condition)
    return listing.model_copy(update={"parsed_specs": listing.parsed_specs.model_copy(update={
        "cpu": CpuSpecs(normalized_name=cpu, model=model, generation=generation, inferred_from=inferred_from),
        "gpu": GpuSpecs(is_dedicated=dedicated),
    })})


def named(points, price_eur, *, cpu="Intel Core i5-1235U", title="HP laptop", **kw):
    """One ad that names its CPU in full: (listing, price, CPU score)."""
    listing = ad(f"{title} {points} {price_eur}", cpu, price_eur, title=f"{title} {points}", model="1235U", **kw)
    return listing, price_eur, points


#: Old i5 laptops are cheap, newer ones dear.
USED_HPS = [named(p, eur) for p, eur in ((15, 100), (15, 110), (16, 120), (16, 130), (17, 140), (17, 150),
                                         (17, 160), (18, 170), (18, 180), (40, 500), (41, 510), (41, 520),
                                         (42, 530), (42, 540), (42, 550), (43, 560), (43, 570), (44, 580))]


class TestGuess:
    def test_is_what_ads_at_that_price_have(self):
        cpus = FamilyCpus(USED_HPS)
        assert cpus.guess(ad("A", "Intel Core i5", 140), 140).score == 17
        assert cpus.guess(ad("B", "Intel Core i5", 540), 540).score == 42

    def test_the_price_is_judged_without_it(self):
        cpus = FamilyCpus(USED_HPS)
        cheap, dear = (cpus.guess(ad("A", "Intel Core i5", eur), eur) for eur in (140, 540))
        assert cheap.whatever_the_price == dear.whatever_the_price == 29.0

    def test_only_for_a_cpu_named_by_family(self):
        cpus = FamilyCpus(USED_HPS)
        assert cpus.guess(ad("A", "Intel Core i5-7200U", model="7200U"), 140) is None
        assert cpus.guess(ad("A", None), 140) is None
        assert cpus.guess(ad("A", "Intel Core i7"), 140) is None  # no i7 to learn from
        assert cpus.guess(ad("A", "Intel Core i5", 140), None).score == 29.0

    def test_the_generation_counts_when_given(self):
        rows = [*(named(15 + i, 100 + i, generation=7) for i in range(MIN_ADS)),
                *(named(40 + i, 100 + i, generation=12) for i in range(MIN_ADS))]
        guess = FamilyCpus(rows).guess(ad("A", "Intel Core i5 12th Gen", 102, generation=12), 102)
        assert guess.score == 42

    def test_the_same_brand_and_condition_first(self):
        rows = [*(named(20 + i, 300 + i) for i in range(MIN_ADS)),
                *(named(60 + i, 300 + i, title="Lenovo") for i in range(MIN_ADS)),
                *(named(80 + i, 300 + i, condition="new") for i in range(MIN_ADS))]
        cpus = FamilyCpus(rows)
        assert cpus.guess(ad("A", "Intel Core i5", 300), 300).score == 22
        assert cpus.guess(ad("A", "Intel Core i5", 300, title="Lenovo V15"), 300).score == 62
        assert cpus.guess(ad("A", "Intel Core i5", 300, condition="new"), 300).score == 82

    def test_macs_are_compared_with_macs_only(self):
        """An Intel MacBook costs what a much newer laptop does."""
        rows = [named(60 + i, 700 + i) for i in range(MIN_ADS)]
        assert FamilyCpus(rows).guess(ad("A", "Intel Core i5", 700, title="Apple MacBook Pro 15"), 700) is None

    def test_what_does_not_count(self):
        same_ad_again = [named(30, 300)] * MIN_ADS
        borrowed = [named(30 + i, 300, inferred_from="another ad") for i in range(MIN_ADS)]
        no_price = [(l, None, p) for l, _, p in USED_HPS]
        for rows in (same_ad_again, borrowed, no_price):
            assert FamilyCpus(rows).guess(ad("A", "Intel Core i5", 300), 300) is None


class TestScoring:
    class Table:
        """Lists the i5s by the score in their ads' titles; "i5" alone is 22.5."""

        def get_cpu_score(self, name):
            return BenchmarkMatch(22.5, "core i5", "family") if name == "Intel Core i5" else float(name.split("#")[1])

        def get_gpu_score(self, name):
            return None

    def test_the_ad_gets_the_guess_and_low_confidence(self):
        ads = []
        for i in range(240):
            points = 15 + i % 60
            ads.append(ad(f"K{i}", f"Intel Core i5-#{points}", 100 + 10 * points + i % 7, title=f"HP {i}",
                          model=str(points)))
        unnamed = ad("A", "Intel Core i5", 600)
        market = market_prices([*ads, unnamed], self.Table())
        result = score([unnamed], provider=self.Table(), market=market)
        deal = result.scored_listings[0]
        assert 45 <= deal.component_scores["cpu_score"] <= 55
        assert deal.confidence <= 0.8
        assert any("the ad names only the CPU's family" in r for r in deal.reasons)
        # Its price is not judged by a guess made from it: dearer is worse.
        expected = [
            market.expected_eur(unnamed, market.guess_cpu(unnamed, eur).whatever_the_price, None) for eur in (300, 900)
        ]
        assert expected[0] == expected[1]
