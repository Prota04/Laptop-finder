"""What the "Help me choose" answers find among the stored ads."""

from __future__ import annotations

import pytest
from starlette.datastructures import QueryParams

from src.config import AppConfig
from src.services.profile_builder import read_answers
from src.services.profile_preview import Market, like_steps, preview_steps
from src.utils.pacing import finish

from tests.unit.test_scoring_engine import NOW, FakeProvider, make_listing

PROVIDER = FakeProvider(
    {"intel core i5-8250u": 22.0, "intel core i5-5300u": 11.0, "intel core i5-1335u": 45.0},
    {"nvidia geforce gtx 1650": 32.0},
)
CONFIG = AppConfig()


def ad(number, *, inches=None, **kw):
    listing = make_listing(f"A{number}", kw.pop("title", f"HP laptop {number}"), **kw)
    specs = listing.parsed_specs.model_copy(update={"screen_size_inches": inches})
    return listing.model_copy(update={"parsed_specs": specs})


def look(ads, query, prices=None):
    answers, errors = read_answers(QueryParams(query))
    assert errors == []
    return finish(preview_steps(answers, Market(ads, prices, PROVIDER), CONFIG, now=NOW))


def fits(ads, answers):
    return finish(preview_steps(answers, Market(ads, None, PROVIDER), CONFIG, now=NOW)).fits


def test_the_best_three_and_how_many_fit():
    ads = [ad(n, price_bam=500 + 20 * n) for n in range(5)] + [ad(9, price_bam=1000)]
    # the same laptop posted again shows once, and counts as the ads it is
    ads.append(ad(10, title="HP laptop 0", price_bam=500))
    found = look(ads, "use=office&budget=900")
    assert found.fits == 6
    assert [x.ad.listing.title for x in found.best] == ["HP laptop 0", "HP laptop 1", "HP laptop 2"]


def test_no_ads_at_all():
    found = look([], "use=office&budget=900")
    assert (found.fits, found.best, found.loosened, found.unsaid, found.usual) == (0, [], [], [], None)


def test_the_condition_that_costs_the_most_ads_comes_first():
    ads = (
        [ad(n, storage_gb=256) for n in range(4)]
        + [ad(n, ram_gb=8) for n in range(10, 13)]
        + [ad(n, cpu_name="Intel Core i5-5300U") for n in range(20, 22)]
        + [ad(30, price_bam=950), ad(31, storage_gb=256, ram_gb=8)]  # the last lacks two things
    )
    found = look(ads, "use=programming&budget=900")
    assert found.fits == 0
    assert [(x.text, x.more) for x in found.loosened] == [
        ("Drive: 256 GB instead of 512 GB", 4),
        ("Memory: 8 GB instead of 16 GB", 3),
        ("Processor: like the Core i5-5300U instead of like the Core i5-8250U", 2),
        ("Up to 990 BAM", 1),
    ]
    for x in found.loosened:
        assert fits(ads, x.answers) == x.more


@pytest.mark.parametrize("query, one, text", [
    ("max_age_days=1", {"posted_at": NOW.replace(year=NOW.year - 1)}, "Older ads too"),
    ("price_min=800", {"price_bam": 700}, "No lowest price"),
    ("make=dell&make_must=on", {}, "Any make"),
    ("size=small&size_must=on", {"inches": 15.6}, "Any size"),
    ("", {"storage_type": "HDD"}, "Any drive, also a hard disk"),
    ("limit_ram_min_gb=16", {"ram_gb": 4}, "Memory: any, instead of 16 GB"),
])
def test_every_limit_can_be_loosened(query, one, text):
    ads = [ad(1, **one)]
    (x,) = look(ads, f"use=any&budget=900&{query}").loosened
    assert (x.text, x.more) == (text, 1) and fits(ads, x.answers) == 1


def test_many_ads_need_no_loosening():
    ads = [ad(n) for n in range(20)] + [ad(90, ram_gb=4)]
    assert look(ads, "use=office&budget=900").loosened == []


def test_ads_that_only_leave_something_out_are_shown_apart():
    ads = [
        ad(1, storage_gb=None),
        ad(2, ram_gb=None, cpu_name=None),
        ad(3, storage_gb=None, ram_gb=4),  # has too little anyway
        ad(4, storage_gb=None, cpu_name="Intel Core i5-5300U"),  # is too slow anyway
        ad(5, storage_gb=None, price_bam=2000),
    ]
    found = look(ads, "use=programming&budget=900")
    assert found.fits == 0 and found.unsaid_count == 2
    assert {x.listing.listing_id: x.missing for x in found.unsaid} == {
        "A1": "the drive's size", "A2": "the memory, the processor",
    }


def test_what_the_budget_usually_buys():
    ads = [ad(n, price_bam=850) for n in range(12)]
    ads += [ad(n, price_bam=870, cpu_name="Intel Core i5-1335U", ram_gb=8, condition="new") for n in range(20, 24)]
    ads += [ad(n, title="Apple MacBook Air", price_bam=880) for n in range(30, 50)]
    usual = look(ads, "use=office&budget=900").usual
    assert (usual.low, usual.high) == (810, 900)
    assert (usual.cpu, usual.ram_gb, usual.year, usual.condition) == ("Intel Core i5-8250U", 16, 2018, "used")
    assert look(ads, "use=office&budget=5000").usual is None  # nothing near it


def test_only_changes_that_find_an_ad_are_offered():
    ads = [
        ad(1, price_bam=500, inches=15.6),
        ad(2, price_bam=600, inches=13.3, cpu_name="Intel Core i5-1335U"),
        ad(3, price_bam=700),
    ]
    found = look(ads, "use=office&budget=900")
    offered = {x.ad.listing.listing_id: {c.key: c.finds for c in x.changes} for x in found.best}
    assert offered["A1"] == {"faster": 1, "smaller": 2, "screen": None}
    assert offered["A2"] == {"cheaper": 1, "screen": None}
    assert offered["A3"] == {"cheaper": 2, "faster": 1, "screen": None}
    for example in found.best:
        for change in example.changes:
            assert change.finds in (None, fits(ads, change.answers))


def test_a_size_nobody_states_is_not_offered():
    ads = [ad(1, price_bam=500, inches=15.6), ad(2, price_bam=600)]
    assert "smaller" not in {c.key for c in look(ads, "use=office&budget=900").best[0].changes}


def test_laptops_like_an_ads():
    ads = [ad(1, price_bam=500, inches=15.6), ad(2, price_bam=450), ad(3, price_bam=400, ram_gb=4)]
    market = Market(ads, None, PROVIDER)

    def like(listing, but=None):
        return finish(like_steps(listing, but, market, CONFIG, now=NOW))

    answers, changed = like(ads[0])
    assert changed is None and fits(ads, answers) == 2
    answers, changed = like(ads[0], "cheaper")
    assert changed.budget == 490 and fits(ads, changed) == 1
    # none is faster: still the answers that ask for it
    assert like(ads[0], "faster")[1].limits["cpu_min_score"] == 32
    assert like(ads[0], "nonsense")[1] is None
    assert like(ad(9, price_bam=None)) is None
    # an ad no longer for sale can be the start too
    assert like(ads[0].model_copy(update={"status": "removed"}))[0] == answers
