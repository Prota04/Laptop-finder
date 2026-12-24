"""The "Help me choose" answers, and the profile they make."""

from __future__ import annotations

import logging

import pytest
from starlette.datastructures import QueryParams

from src.config import WEIGHT_COMPONENTS
from src.services.profile_builder import NEEDS, STEPS, USES, Answers, build, read_answers, starting_step


def read(query: str) -> Answers:
    answers, errors = read_answers(QueryParams(query))
    assert errors == []
    return answers


def problems(query: str) -> list[str]:
    return read_answers(QueryParams(query))[1]


def test_questions_are_listed_once_and_name_what_exists():
    for keys in ([u.key for u in USES], [n for n, _ in NEEDS], [s for s, _, _ in STEPS]):
        assert len(keys) == len(set(keys))
    assert {need for need, _ in NEEDS} <= WEIGHT_COMPONENTS
    steps = {key for key, _, _ in STEPS}
    for use in USES:
        assert set(use.steps) <= {need for need, _ in NEEDS} and set(use.steps.values()) <= steps
        assert use.least or use.kinds


@pytest.mark.parametrize("use", USES, ids=lambda u: u.key)
def test_every_use_makes_a_valid_profile_without_unasked_limits(use, caplog):
    for kind in [k.key for k in use.kinds] or [None]:
        with caplog.at_level(logging.WARNING, logger="src.config"):
            profile = build(Answers(uses=(use.key,), kinds={use.key: kind} if kind else {}, budget=1200))
        assert "normalizing" not in caplog.text
        assert profile.active and profile.filters.price_max == 1200
        assert profile.filters.price_min is None and profile.filters.max_listing_age_hours is None
        assert profile.filters.ram_min_gb and not profile.filters.dedicated_gpu_required


def test_of_several_uses_the_most_demanding_counts():
    profile = build(read("use=office&use=gaming&budget=1200"))
    assert profile.name == "Office + Gaming (up to 1200 BAM)"
    assert profile.description == "For: Office and business work, Gaming."
    f = profile.filters
    assert (f.ram_min_gb, f.storage_min_gb, f.gpu_min_score) == (16, 512, 20)
    assert f.required_os is None
    # graphics matter a lot to the gamer, little to the office
    assert profile.weights["gpu_score"] == pytest.approx(profile.weights["cpu_score"])
    mac = build(read("use=mac&use=programming&budget=3000")).filters
    assert mac.required_os == ["macOS"] and mac.ram_min_gb == 16


def test_how_demanding_a_use_is():
    light = build(read("use=gaming&kind_gaming=light&budget=700")).filters
    assert (light.ram_min_gb, light.storage_min_gb, light.gpu_min_score) == (8, 256, 8)
    # what is asked of a use that is not ticked doesn't count
    assert build(read("use=everyday&kind_gaming=recent&budget=700")).filters.gpu_min_score is None
    # the demanding one is meant unless said otherwise
    assert build(read("use=gaming&kind_gaming=nonsense&budget=700")).filters.gpu_min_score == 20


def test_the_steps_are_the_weights():
    weights = build(read("use=everyday&budget=700&step_battery=lot&step_price_value=little&step_ram=normal")).weights
    normal = weights["ram"]
    assert weights["battery"] == pytest.approx(2 * normal, rel=0.01)
    assert weights["price_value"] == pytest.approx(normal / 4, rel=0.01)
    assert weights["gpu_score"] == pytest.approx(normal / 4, rel=0.01)  # not said: as studying has it
    assert set(weights) == {need for need, _ in NEEDS} | {"distance"}


def test_steps_to_start_from():
    assert starting_step("gpu_score", []) == "normal"
    assert starting_step("gpu_score", ["office"]) == "little"
    assert starting_step("gpu_score", ["office", "gaming"]) == "lot"
    assert starting_step("battery", ["gaming", "office"]) == "normal"


def test_anything_says_nothing_beside_a_use():
    assert read("use=any&use=gaming&budget=900").uses == ("gaming",)
    assert read("use=any&budget=900").uses == ("any",)


def test_limits_only_when_asked_for():
    profile = build(read("use=office&budget=900&price_min=300&max_age_days=7&cheapest=on"))
    assert profile.filters.price_min == 300 and profile.filters.max_listing_age_hours == 168
    assert profile.mode == "cheapest_acceptable"
    assert build(read("use=office&budget=900&price_min=0&max_age_days=")).filters.price_min is None


@pytest.mark.parametrize(
    ("query", "problem"),
    [
        ("budget=900", "Pick what you will use the laptop for."),
        ("use=nonsense&budget=900", "Pick what you will use the laptop for."),
        ("use=gaming", "Enter the most you would pay."),
        ("use=gaming&budget=lots", "'lots' is not a number."),
        ("use=gaming&budget=nan", "Enter a budget between 100 and 20000 BAM."),
        ("use=gaming&budget=50", "Enter a budget between 100 and 20000 BAM."),
        ("use=gaming&budget=900&price_min=1000", "The lowest price must be between 0 and 900 BAM."),
        ("use=gaming&budget=900&max_age_days=0", "Enter between 1 and 365 days."),
    ],
)
def test_what_is_wrong_with_an_answer(query, problem):
    assert problems(query) == [problem]


def test_answers_survive_a_round_trip():
    answers = read(
        "use=gaming&use=programming&kind_gaming=light&budget=1250&price_min=200&max_age_days=14"
        "&cheapest=on&step_screen=lot&step_battery=little"
    )
    again = read(answers.query())
    assert again.fields() == answers.fields()
    assert build(again) == build(answers)
