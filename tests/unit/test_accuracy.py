"""The daily figures on how well ads are read and prices predicted."""

from types import SimpleNamespace

import pytest

from src.models.domain import CatalogCheck
from src.services.accuracy import FIGURES, furthest_from_expected, measure, what_got_worse
from src.services.listing_parser import parse_specs
from src.services.market_price import LeftOut
from tests.unit.test_scoring_engine import make_listing


def ad(number, title, description=None, **attributes):
    return make_listing(str(number), title).model_copy(update={
        "description": description, "raw_attributes": attributes, "parsed_specs": parse_specs(title, description, attributes)})


def market(*left_out):
    return SimpleNamespace(left_out=left_out)


class TestMeasure:
    def test_shares_of_ads_with_each_part(self):
        ads = [ad(1, "ThinkPad T480 i5-8250U 16GB 256GB SSD"), ad(2, "ThinkPad T480 i5 16GB"),
               ad(3, "Laptop"), ad(4, "Dell i7-8650U")]
        got = measure(ads, None)
        assert (got["cpu"], got["ram"], got["storage"]) == (50.0, 50.0, 25.0)
        assert "price_miss" not in got and "agree_maker" not in got  # nothing to tell them by
        assert set(got) <= set(FIGURES)

    def test_two_places_of_an_ad_agree_or_not(self):
        ads = [
            ad(1, "Dell i5-8250U 16GB 1TB SSD", "Procesor i5-8250U, 16GB RAM, 1000GB SSD"),
            ad(2, "Dell i5-8250U 8GB", "Procesor i7-8550U, 8GB RAM"),
            ad(3, "Dell i5-8250U"),  # says it once
        ]
        got = measure(ads, None)
        assert (got["agree_cpu"], got["agree_ram"], got["agree_storage"]) == (50.0, 100.0, 100.0)

    def test_agreement_with_the_makers_specs(self):
        one = ad(1, "HP 250 i5-8250U")
        check = CatalogCheck(source="HP's parts list", checked=["cpu", "ram"], disagreed={"ram": ("8", "16")})
        one = one.model_copy(update={"parsed_specs": one.parsed_specs.model_copy(update={"catalog": check})})
        assert measure([one], None)["agree_maker"] == 50.0

    def test_typical_miss_counts_too_low_and_too_high_alike(self):
        prices = market(LeftOut("olx_ba", "1", 100, 110), LeftOut("olx_ba", "2", 110, 100), LeftOut("olx_ba", "3", 100, 300))
        assert measure([ad(1, "Dell")], prices)["price_miss"] == 10.0

    def test_no_ads(self):
        assert measure([], None) == {}


def test_the_ads_furthest_from_their_expected_price():
    ads = [ad(1, "Dell A"), ad(2, "Dell B"), ad(3, "dell b"), ad(4, "Dell C")]
    prices = market(LeftOut("olx_ba", "1", 100, 110), LeftOut("olx_ba", "2", 100, 40), LeftOut("olx_ba", "3", 100, 45),
                    LeftOut("olx_ba", "4", 100, 200), LeftOut("olx_ba", "sold", 100, 900))
    found = furthest_from_expected(prices, ads)
    assert [a["title"] for a in found] == ["Dell B", "Dell C", "Dell A"]  # once per title, for sale only
    assert found[0] == {"source": "olx_ba", "listing_id": "2", "title": "Dell B", "price_eur": 100, "expected_eur": 40}
    assert furthest_from_expected(None, ads) == []


class TestWhatGotWorse:
    WEEK = [{"cpu": 80.0, "price_miss": 10.0}, {"cpu": 81.0, "price_miss": 11.0}, {"cpu": 60.0, "price_miss": 10.0}]

    @pytest.mark.parametrize("today, worse", [
        ({"cpu": 77.1, "price_miss": 11.4}, {}),
        ({"cpu": 77.0, "price_miss": 10.0}, {"cpu": (80.0, 77.0)}),
        ({"cpu": 95.0, "price_miss": 11.5}, {"price_miss": (10.0, 11.5)}),
        ({"cpu": 99.0, "price_miss": 2.0}, {}),
        ({"ram": 1.0}, {}),  # a figure the days before did not have
    ])
    def test_against_the_usual_value(self, today, worse):
        assert what_got_worse(today, self.WEEK) == worse

    def test_needs_three_days(self):
        assert what_got_worse({"cpu": 10.0}, self.WEEK[:2]) == {}
