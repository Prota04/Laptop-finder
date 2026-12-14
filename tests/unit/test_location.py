"""Location setting: place lookup, config, filtering and distance scoring."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.config import AppConfig, LocationConfig
from src.services.scoring_engine import LocationRule, ScoringEngine, score_listings
from src.utils.formatters import format_notification_message
from src.utils.places import (
    CITIES,
    city_by_olx_id,
    distance_km,
    find_place,
    location_tree,
    place_distance_km,
    place_names,
    selection_label,
)
from tests.unit.test_scoring_engine import NOW, make_listing, make_profile

WEIGHTS = {"price_value": 50.0, "distance": 50.0}


def score(listings, profile, *, app_config):
    return score_listings(listings, profile, app_config=app_config, now=NOW)


def located(place: str | list[str] | None, mode: str = "area", radius_km: float = 50.0):
    """A stand-in app config carrying only the location section."""
    places = place if isinstance(place, list) else [place] if place else []
    return SimpleNamespace(location=LocationConfig(places=places, mode=mode, radius_km=radius_km))


def ad(listing_id: str, location: str | None, **kw):
    return make_listing(listing_id, **kw).model_copy(update={"location": location})


def by_id(result):
    return {s.listing.listing_id: s for s in result.scored_listings}


# --------------------------------------------------------------------------- #
# Places
# --------------------------------------------------------------------------- #


class TestPlaces:
    def test_city_list_is_complete_and_inside_bosnia(self):
        assert len(CITIES) == 138
        assert len({c.olx_id for c in CITIES}) == len(CITIES)
        for c in CITIES:
            assert 42.4 < c.lat < 45.4 and 15.6 < c.lon < 19.8, c.name

    @pytest.mark.parametrize(
        "text, name, kind",
        [
            ("Tuzla", "Tuzla", "city"),
            ("  banja LUKA ", "Banja Luka", "city"),
            ("Siroki Brijeg", "Široki Brijeg", "city"),
            ("sarajevo-centar", "Sarajevo - Centar", "city"),
            ("Uskoplje", "Gornji Vakuf-Uskoplje", "city"),
            ("Sarajevo", "Sarajevo", "town"),
            ("Kanton Sarajevo", "Kanton Sarajevo", "region"),
            ("Regija Banja Luka", "Regija Banja Luka", "region"),
            ("RS", "Republika Srpska", "entity"),
            ("Federacija BiH", "Federacija BiH", "entity"),
        ],
    )
    def test_find_place(self, text, name, kind):
        place = find_place(text)
        assert place is not None
        assert (place.name, place.kind) == (name, kind)

    @pytest.mark.parametrize("text", [None, "", "  ", "Zagreb", "Bosna"])
    def test_unknown_places(self, text):
        assert find_place(text) is None

    def test_town_is_its_municipalities(self):
        sarajevo = find_place("Sarajevo")
        assert len(sarajevo.city_ids) == 4
        assert sarajevo.contains(find_place("Sarajevo - Stari Grad"))
        assert not sarajevo.contains(find_place("Ilidža"))
        assert find_place("Kanton Sarajevo").contains(sarajevo)

    def test_distances(self):
        assert place_distance_km(find_place("Sarajevo"), find_place("Tuzla")) == pytest.approx(79, abs=3)
        assert place_distance_km(find_place("Sarajevo"), find_place("Banja Luka")) == pytest.approx(140, abs=4)
        assert distance_km(44.0, 18.0, 44.0, 18.0) == 0.0

    def test_city_by_olx_id(self):
        assert city_by_olx_id(37).name == "Tuzla"
        assert city_by_olx_id("131").name == "Sarajevo - Novo Sarajevo"
        for bad in (None, True, "x", 999999):
            assert city_by_olx_id(bad) is None

    def test_location_tree_is_olx_menu(self):
        tree = location_tree()
        assert [e.name for e in tree] == ["Federacija BiH", "Republika Srpska", "Brčko Distrikt"]
        assert [len(e.regions) for e in tree] == [10, 6, 1]
        assert [r.name for r in tree[1].regions][:3] == ["Regija Banja Luka", "Regija Prijedor", "Regija Doboj"]
        assert sorted(c for e in tree for r in e.regions for c in r.cities) == sorted(c.name for c in CITIES)
        by_region = {r.name: r.cities for e in tree for r in e.regions}
        # Bosnian alphabetical order: Č after C, Š after S, Ž after Z.
        assert by_region["Tuzlanski kanton"][:3] == ("Banovići", "Čelić", "Doboj Istok")
        assert by_region["Regija Bijeljina"][5:7] == ("Srebrenica", "Šekovići")
        assert by_region["Zeničko-dobojski kanton"][-2:] == ("Zenica", "Žepče")

    def test_selection_label(self):
        assert selection_label([]) == "All of Bosnia and Herzegovina"
        assert selection_label(["Tuzla", "Lukavac"]) == "Tuzla, Lukavac"
        assert selection_label(["A", "B", "C", "D", "E"]) == "A, B and 3 more"

    def test_place_names_cover_every_kind(self):
        names = place_names()
        assert {"Tuzla", "Sarajevo", "Kanton Sarajevo", "Republika Srpska"} <= set(names)
        assert len(names) == len(set(names))


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


class TestLocationConfig:
    def test_off_by_default(self, base_config_dict):
        cfg = AppConfig.model_validate(base_config_dict)
        assert cfg.location.places == () and not cfg.location.enabled

    def test_places_get_their_proper_names(self):
        assert LocationConfig(places=[" sarajevo ", "tuzla", "Tuzla", ""]).places == ("Sarajevo", "Tuzla")
        assert LocationConfig(places=[]).places == ()

    def test_a_single_place_of_older_configs_is_read(self):
        assert LocationConfig(place="banja luka").places == ("Banja Luka",)
        assert LocationConfig(place=None).places == ()
        cfg = LocationConfig.model_validate({"place": "Tuzla", "mode": "strict", "radius_km": 30})
        assert (cfg.places, cfg.mode, cfg.radius_km) == (("Tuzla",), "strict", 30)
        assert "place" not in cfg.model_dump()

    def test_unknown_place_is_refused(self):
        with pytest.raises(ValidationError, match="unknown place 'Zagreb'"):
            LocationConfig(places=["Tuzla", "Zagreb"])

    @pytest.mark.parametrize("bad", [{"mode": "nearby"}, {"radius_km": 0}, {"radius_km": 5000}])
    def test_invalid_values(self, bad):
        with pytest.raises(ValidationError):
            LocationConfig(place="Tuzla", **bad)

    def test_distance_is_a_weight(self, base_config_dict):
        base_config_dict["profiles"][0]["weights"]["distance"] = 10
        cfg = AppConfig.model_validate(base_config_dict)
        assert cfg.profiles[0].weights["distance"] > 0


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #


class TestLocationFilter:
    def test_strict_keeps_only_the_place(self):
        res = score(
            [ad("IN", "Sarajevo - Centar"), ad("OUT", "Ilidža"), ad("UNK", None)],
            make_profile(weights=WEIGHTS),
            app_config=located("Sarajevo", "strict"),
        )
        assert set(by_id(res)) == {"IN"}
        reasons = {e.listing.listing_id: e.reasons for e in res.excluded_listings}
        assert reasons["OUT"] == ["Located in Ilidža, outside Sarajevo."]
        assert reasons["UNK"] == ["Location unknown; only ads from Sarajevo are allowed."]

    def test_strict_region_keeps_its_cities(self):
        res = score(
            [ad("A", "Tuzla"), ad("B", "Živinice"), ad("C", "Zenica")],
            make_profile(weights=WEIGHTS),
            app_config=located("Tuzlanski kanton", "strict"),
        )
        assert set(by_id(res)) == {"A", "B"}

    def test_area_keeps_ads_within_the_radius(self):
        res = score(
            [ad("NEAR", "Zenica"), ad("FAR", "Banja Luka"), ad("UNK", None)],
            make_profile(weights=WEIGHTS),
            app_config=located("Sarajevo", "area", 100),
        )
        assert set(by_id(res)) == {"NEAR", "UNK"}
        (far,) = res.excluded_listings
        assert far.reasons == ["Located in Banja Luka, 140 km from Sarajevo (area is 100 km)."]

    def test_area_always_keeps_the_place_itself(self):
        # Bijeljina lies far from the middle of Republika Srpska, but inside it.
        res = score(
            [ad("A", "Bijeljina")],
            make_profile(weights=WEIGHTS),
            app_config=located("Republika Srpska", "area", 10),
        )
        assert res.scored_count == 1

    def test_several_places_keep_ads_from_any_of_them(self):
        res = score(
            [ad("A", "Banja Luka"), ad("B", "Laktaši"), ad("C", "Gradiška")],
            make_profile(weights=WEIGHTS),
            app_config=located(["Banja Luka", "Laktaši"], "strict"),
        )
        assert set(by_id(res)) == {"A", "B"}
        (out,) = res.excluded_listings
        assert out.reasons == ["Located in Gradiška, outside Banja Luka, Laktaši."]

    def test_the_area_is_around_the_nearest_place(self):
        res = score(
            [ad("NEAR_Z", "Kakanj"), ad("NEAR_T", "Lukavac"), ad("FAR", "Mostar")],
            make_profile(weights=WEIGHTS),
            app_config=located(["Tuzla", "Zenica"], "area", 30),
        )
        assert set(by_id(res)) == {"NEAR_Z", "NEAR_T"}
        (far,) = res.excluded_listings
        assert far.reasons[0].startswith("Located in Mostar, ") and "km from Zenica (area is 30 km)" in far.reasons[0]

    def test_off_filters_nothing(self):
        res = score(
            [ad("A", "Bihać"), ad("B", None)], make_profile(weights=WEIGHTS), app_config=located(None)
        )
        assert res.scored_count == 2


class TestDistanceScore:
    def test_nearer_ads_score_higher(self):
        listings = [ad("HOME", "Tuzla"), ad("MID", "Zenica"), ad("EDGE", "Sarajevo - Centar")]
        res = by_id(score(listings, make_profile(weights=WEIGHTS), app_config=located("Tuzla", "area", 100)))
        assert res["HOME"].component_scores["distance"] == 100.0
        assert res["HOME"].final_score > res["MID"].final_score > res["EDGE"].final_score
        assert res["MID"].distance_km == pytest.approx(72, abs=2)

    def test_distance_is_to_the_nearest_place(self):
        listings = [ad("T", "Tuzla"), ad("Z", "Zenica"), ad("L", "Lukavac")]
        res = by_id(score(listings, make_profile(weights=WEIGHTS), app_config=located(["Tuzla", "Zenica"], "area", 100)))
        assert res["T"].component_scores["distance"] == res["Z"].component_scores["distance"] == 100.0
        tuzla, lukavac = find_place("Tuzla"), find_place("Lukavac")
        assert res["L"].distance_km == pytest.approx(place_distance_km(tuzla, lukavac), abs=0.1)
        assert any(r.startswith("Located in Lukavac, ") and r.endswith("km from Tuzla.") for r in res["L"].reasons)

    def test_points_fall_evenly_to_zero_at_the_radius(self):
        rule = LocationRule.from_config(LocationConfig(place="Tuzla", radius_km=80))
        assert rule.points(0) == 100.0
        assert rule.points(20) == 75.0
        assert rule.points(80) == 0.0
        assert rule.points(200) == 0.0
        assert rule.points(None) is None

    def test_a_large_place_stretches_the_scale(self):
        rule = LocationRule.from_config(LocationConfig(place="Republika Srpska", radius_km=10))
        assert rule.scale_km == rule.places[0].extent_km > 100

    def test_unknown_location_costs_confidence_not_points(self):
        profile = make_profile(weights=WEIGHTS)
        res = by_id(score([ad("K", "Tuzla"), ad("U", None)], profile, app_config=located("Tuzla")))
        assert res["U"].component_scores["distance"] is None
        assert res["U"].distance_km is None
        assert res["U"].confidence < res["K"].confidence
        assert "Location unknown — distance not scored." in res["U"].reasons

    def test_distance_weight_is_ignored_without_a_location(self):
        with_distance = make_profile(weights=WEIGHTS)
        without = make_profile(weights={"price_value": 50.0})
        listing = ad("A", "Tuzla")
        a = score([listing], with_distance, app_config=located(None)).scored_listings[0]
        b = score([listing], without, app_config=located(None)).scored_listings[0]
        assert a.final_score == b.final_score
        assert a.confidence == b.confidence
        assert "distance" not in a.component_scores
        assert ScoringEngine(with_distance, app_config=located(None)).weights == {"price_value": 100.0}

    def test_explanations(self):
        res = by_id(
            score(
                [ad("A", "Tuzla"), ad("B", "Banovići")],
                make_profile(weights=WEIGHTS),
                app_config=located("Tuzlanski kanton", "strict"),
            )
        )
        assert any(r.startswith("Located in Tuzla, ") and "from the centre of Tuzlanski kanton" in r
                   for r in res["A"].reasons)
        res = by_id(score([ad("C", "Tuzla")], make_profile(weights=WEIGHTS), app_config=located("Tuzla")))
        assert "Located in Tuzla, at your location." in res["C"].reasons


class TestNotificationText:
    def _message(self, location, km):
        listing = ad("A", location)
        scored = SimpleNamespace(distance_km=km, component_scores={})
        candidate = SimpleNamespace(
            listing=listing, scored_listing=scored, event_type="new_deal",
            final_score=80.0, reason_summary="", profile_name="P",
        )
        return next(
            line for line in format_notification_message(candidate).splitlines()
            if line.startswith("Location:")
        )

    def test_distance_is_shown(self):
        assert self._message("Zenica", 54.8) == "Location: Zenica (55 km away)"
        assert self._message("Tuzla", 0.0) == "Location: Tuzla (at your location)"

    def test_no_distance_without_a_location(self):
        assert self._message("Zenica", None) == "Location: Zenica"
        assert self._message(None, 3.0) == "Location: N/A"
