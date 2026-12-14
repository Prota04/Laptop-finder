"""Premade profiles and the survey's recommendations."""

from __future__ import annotations

import logging

import pytest

from src.config import SearchProfile
from src.services.profile_presets import (
    PRESETS,
    PRIORITIES,
    USES,
    get_preset,
    recommend,
    tailored,
    unique_name,
)


def test_presets_are_valid_profiles_with_unique_names(caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        profiles = [tailored(p) for p in PRESETS]
    assert "normalizing" not in caplog.text  # every preset's weights add up to 100
    assert len({p.name for p in profiles}) == len({p.key for p in PRESETS}) == len(PRESETS)
    for preset, profile in zip(PRESETS, profiles):
        assert isinstance(profile, SearchProfile)
        assert profile.active and profile.name == preset.name
        assert preset.price_min < preset.price_max
        assert preset.uses <= {key for key, _, _ in USES}


def test_every_survey_answer_has_a_preset_made_for_it():
    for use, _, _ in USES:
        assert any(use in p.uses for p in PRESETS), use


def test_tailoring_fits_the_budget_and_names_it():
    preset = get_preset("gaming-performance")
    profile = tailored(preset, budget=1500)
    assert profile.filters.price_max == 1500
    assert profile.filters.price_min == 750  # half the budget, under the preset's own floor
    assert profile.name == "Gaming Performance (up to 1500 BAM)"
    assert profile.filters.dedicated_gpu_required  # the rest stays the preset's
    assert profile.weights == pytest.approx(tailored(preset).weights)


def test_tailoring_keeps_a_lower_floor_and_the_name_at_the_usual_ceiling():
    preset = get_preset("student")
    assert tailored(preset, budget=400).filters.price_min == 150
    assert tailored(preset, budget=500).name == "Student Basic"


@pytest.mark.parametrize(
    ("priority", "mode"),
    [("cheap", "cheapest_acceptable"), ("power", "performance_per_price"), ("balanced", "best_value")],
)
def test_priority_sets_what_a_deal_means(priority, mode):
    assert tailored(get_preset("programming"), priority=priority).mode == mode


def test_balanced_keeps_a_presets_own_idea_of_a_deal():
    assert tailored(get_preset("cheapest"), priority="balanced").mode == "cheapest_acceptable"


@pytest.mark.parametrize(
    ("use", "budget", "priority", "first"),
    [
        ("gaming", 900, "balanced", "Gaming Budget"),
        ("gaming", 1800, "balanced", "Gaming Performance"),
        ("everyday", 400, "balanced", "Student Basic"),
        ("everyday", 400, "cheap", "Cheapest Usable"),
        ("office", 700, "balanced", "Office & Business"),
        ("programming", 1500, "balanced", "Programming"),
        ("creative", 2000, "balanced", "Photo & Video Editing"),
        ("mac", 2000, "balanced", "Apple MacBook"),
        ("any", 1000, "balanced", "Best Value Laptop"),
        ("any", 1000, "power", "Most Power for the Money"),
    ],
)
def test_recommendation_puts_the_fitting_preset_first(use, budget, priority, first):
    suggestions = recommend(use, budget, priority)
    assert suggestions[0].preset.name == first
    assert len(suggestions) == 3
    assert len({s.preset.key for s in suggestions}) == 3
    for s in suggestions:
        assert s.profile.filters.price_max == budget


def test_recommendations_say_why():
    best, *others = recommend("gaming", 1500, "balanced")
    assert best.why.startswith("Made for gaming; 1500 BAM is in its usual range")
    assert others[-1].why.startswith("A general profile")


def test_unique_name():
    assert unique_name("Gaming", set()) == "Gaming"
    assert unique_name("Gaming", {"Gaming", "Gaming 2"}) == "Gaming 3"


def test_survey_choices_are_listed_once():
    for choices in (USES, PRIORITIES):
        keys = [key for key, _, _ in choices]
        assert len(keys) == len(set(keys))
