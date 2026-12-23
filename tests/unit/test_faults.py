"""Faults told in the description, and the condition an ad is judged by."""

import pytest

from src.config import ProfileFilters
from src.services.condition import condition_points, judge_condition, judged_condition
from src.services.cpu_age import launch_year
from src.services.faults import FAULT_KINDS, find_faults
from tests.unit.test_scoring_engine import make_listing, make_profile, score


class TestFindFaults:
    @pytest.mark.parametrize("description, kind", [
        ("Napomena: Baterija je oslabljena i laptop se koristi na punjaču.", "battery"),
        ("Laptop radi na punjacu nema bateriju", "battery"),
        ("Baterija traje do 45 minuta", "battery"),
        ("Baterija neispravna", "battery"),
        ("Ugrađeni trackpad (touchpad) ne radi, pa se koristi miš", "part"),
        ("Pojedina slova i brojevi na tastaturi ne rade", "part"),
        ("Touch ne radi kako treba", "part"),
        ("Dolazi bez punjača", "charger"),
        ("nema originalnog punjaca", "charger"),
        ("Na tastaturi nedostaju dvije kapice za tipke", "body"),
        ("Na laptopima su razbijeni displeji.", "screen"),
        ("Linije na ekranu", "screen"),
        ("Prodajem za dijelove", "dead"),
        ("Ne reaguje na paljenje", "dead"),
        ("Prodaja samo u kompletu", "lot"),
        ("Prodajem četiri korištena laptopa", "lot"),
    ])
    def test_finds(self, description, kind):
        assert kind in find_faults("Laptop Acer", description)

    @pytest.mark.parametrize("description", [
        "Baterija super drži, bez oštećenja na ekranu.",
        "Baterija traje najmanje 30 minuta, uz garanciju", "BATERIJA: 3h 30 min",
        "otporan na vodu , padove i ostecenja . Ekran Touchscreen",
        "Radi bez punjača. Baterija dugo drži.", "Bez punjača može raditi 4 sata",
        "Vikendom i praznicima ne radimo", "Ekran čist, bez linija i fleka na ekranu",
        "Dostupno više komada, cijena po komadu", "Tastatura radi, zvučnici rade", None,
    ])
    def test_leaves_the_rest_alone(self, description):
        assert find_faults("HP ProBook 450 G8", description) == {}

    def test_keeps_the_sellers_own_words(self):
        text = "Očuvan laptop. Napomena: Baterija je oslabljena, inače sve ispravno. Zvati poslije 17h."
        assert find_faults("Dell", text) == {"battery": "Napomena: Baterija je oslabljena, inače sve ispravno"}


class TestJudgedCondition:
    @pytest.mark.parametrize("ticked, cpu, faults, judged", [
        ("new", "Intel Core i5-8250U", (), "refurbished"),
        ("new", "Intel Core i3-10110U", (), "refurbished"),
        ("new", "Intel Core i3-1115G4", (), "new"),
        ("new", "Intel Core i5", (), "new"),
        ("new", None, (), "new"),
        ("used", "Intel Core i5-8250U", (), "used"),
        ("used", None, ("battery",), "used"),
        ("used", None, ("screen",), "damaged"),
        ("new", None, ("dead",), "damaged"),
    ])
    def test_judge(self, ticked, cpu, faults, judged):
        assert judge_condition(ticked, cpu, faults) == judged

    def test_a_cpu_assumed_from_other_ads_proves_nothing(self):
        listing = make_listing("A", condition="new")
        assert judged_condition(listing) == "refurbished"
        cpu = listing.parsed_specs.cpu.model_copy(update={"inferred_from": "similar ads"})
        specs = listing.parsed_specs.model_copy(update={"cpu": cpu})
        assert judged_condition(listing.model_copy(update={"parsed_specs": specs})) == "new"

    @staticmethod
    def with_faults(listing, **found):
        return listing.model_copy(update={
            "parsed_specs": listing.parsed_specs.model_copy(update={"faults": found})})

    def test_every_fault_costs_points(self):
        used = make_listing("A", condition="used")
        assert condition_points(used) == 60.0
        assert condition_points(self.with_faults(used, battery="x")) == 40.0
        assert condition_points(self.with_faults(used, battery="x", charger="y")) == 30.0
        assert condition_points(self.with_faults(used, **dict.fromkeys(FAULT_KINDS, "x"))) == 10.0

    def test_profiles_without_damaged_ones_leave_it_out(self):
        listing = self.with_faults(make_listing("A", condition="used"), screen="Razbijen ekran")
        assert len(score([listing]).scored_listings) == 1
        assert score([listing], make_profile(filters=ProfileFilters(exclude_damaged=True))).scored_listings == []

    def test_the_reasons_say_so(self):
        listing = self.with_faults(
            make_listing("A", condition="new"), battery="Baterija slaba", lot="2x")
        whole = score([make_listing("A", condition="new")]).scored_listings[0]
        deal = score([listing]).scored_listings[0]
        assert "Ticked as new, but its CPU is from 2018: counted as refurbished." in deal.reasons
        assert "Faults the ad admits to: Baterija slaba." in deal.reasons
        assert any(r.startswith("Several laptops in one ad") for r in deal.reasons)
        assert deal.component_scores["condition"] == 65.0
        assert deal.confidence == pytest.approx(whole.confidence - 0.15)


@pytest.mark.parametrize("cpu, year", [
    ("Intel Core i7-3520M", 2012), ("Intel Core i5-8250U", 2018), ("Intel Core i7-10750H", 2020),
    ("Intel Core i5-1035G1", 2020), ("Intel Core i5-1235U", 2022), ("Intel Core i5 8th Gen", 2018),
    ("Intel Core 7 150U", 2024), ("Intel Core Ultra 7 255H", 2025), ("Intel Core Ultra 5 325", 2026),
    ("AMD Ryzen 5 5500U", 2021), ("AMD Ryzen 7 250", 2025), ("AMD Ryzen 5 40", 2026),
    ("AMD Ryzen AI 9 HX 370", 2025), ("Apple M1", 2020), ("Apple M1 Pro", 2021), ("Apple M4 Max", 2024),
    ("Intel Celeron N4020", 2019), ("Intel N100", 2023), ("Qualcomm Snapdragon X Elite", 2025),
    ("AMD Ryzen 5", None), ("Intel Core i5", None), (None, None),
])
def test_launch_year(cpu, year):
    assert launch_year(cpu) == year
