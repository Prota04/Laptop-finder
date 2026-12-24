"""The premade profiles."""

from __future__ import annotations

import logging

import pytest

from src.config import SearchProfile
from src.services.profile_presets import PRESETS, get_preset, make_profile, unique_name


def test_presets_are_valid_profiles_with_unique_names(caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        profiles = [make_profile(p) for p in PRESETS]
    assert "normalizing" not in caplog.text  # every preset's weights add up to 100
    assert len({p.name for p in profiles}) == len({p.key for p in PRESETS}) == len(PRESETS)
    for preset, profile in zip(PRESETS, profiles):
        assert isinstance(profile, SearchProfile)
        assert profile.active and profile.name == preset.name


@pytest.mark.parametrize("preset", PRESETS, ids=lambda p: p.key)
def test_no_preset_hides_ads_by_limits_nobody_asked_for(preset):
    filters = make_profile(preset).filters
    assert filters.price_min is None and filters.max_listing_age_hours is None
    assert {"new", "used", "refurbished"} <= set(filters.condition_allowed)


def test_a_name_of_ones_own():
    assert make_profile(get_preset("student"), name="Za sestru").name == "Za sestru"


def test_unique_name():
    assert unique_name("Gaming", set()) == "Gaming"
    assert unique_name("Gaming", {"Gaming", "Gaming 2"}) == "Gaming 3"
