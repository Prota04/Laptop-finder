"""The "Help me choose" answers, and the profile they make."""

from __future__ import annotations

import logging

import pytest
from starlette.datastructures import QueryParams

from src.config import WEIGHT_COMPONENTS
from src.services.hardware_benchmarks import benchmark_score
from src.services.profile_builder import (
    LIMITS,
    NEEDS,
    STEPS,
    USES,
    Answers,
    answers_like,
    build,
    changes_like,
    differences,
    minimums,
    read_answers,
    starting_step,
)
from src.services.spec_normalizer import normalize_cpu, normalize_gpu

from tests.unit.test_scoring_engine import make_listing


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


# --------------------------------------------------------------------------- #
# The minimums, size and make
# --------------------------------------------------------------------------- #


def least(answers: Answers) -> dict[str, tuple[str, str]]:
    return {m.limit.key: (m.text, m.why) for m in minimums(answers)}


def test_each_minimum_says_which_answer_it_comes_from():
    row = least(read("use=everyday&use=programming&budget=900"))
    assert row["ram_min_gb"] == ("16 GB", "you ticked: Programming (Big projects, containers, many tools)")
    assert row["gpu_min_score"] == ("any", "")
    both = least(read("use=everyday&use=mac&budget=900"))["ram_min_gb"]
    assert both == ("8 GB", "you ticked: Studying and everyday use, I want a MacBook")


def test_a_minimum_the_visitor_sets_replaces_the_uses_own():
    answers = read("use=programming&budget=900&limit_storage_min_gb=256&limit_cpu_min_score=any")
    assert least(answers)["storage_min_gb"] == ("256 GB", "you set it")
    f = build(answers).filters
    assert (f.ram_min_gb, f.storage_min_gb, f.cpu_min_score) == (16, 256, None)
    assert read("use=any&budget=900&limit_ram_min_gb=lots&limit_gpu_min_score=900").limits == {}


def test_at_least_as_fast_as_the_present_laptop():
    answers = read("use=everyday&budget=900&present_cpu=i7 8750h")
    text, why = least(answers)["cpu_min_score"]
    assert why == "your present laptop has the Intel Core i7-8750H"
    assert 30 < build(answers).filters.cpu_min_score < 40
    # a slower one does not lower what the use needs
    assert build(read("use=creative&budget=900&present_cpu=i5-5300u")).filters.cpu_min_score == 32
    assert "is not a processor we know" in problems("use=any&budget=900&present_cpu=i5")[0]


def test_hardware_steps_are_a_little_under_the_part_they_name():
    for key, kind in (("cpu_min_score", "cpu"), ("gpu_min_score", "gpu")):
        limit = next(x for x in LIMITS if x.key == key)
        assert [v for v, _ in limit.choices] == sorted(v for v, _ in limit.choices)
        for value, name in limit.choices:
            normalize = normalize_cpu if kind == "cpu" else normalize_gpu
            score = benchmark_score(kind, normalize(name).canonical).score
            assert value <= score <= value * 1.2 + 1, name


def test_size_and_make_are_nice_to_have_or_a_must():
    liked = build(read("use=any&budget=900&size=small&make=lenovo&make=dell"))
    assert liked.filters.sizes is None and liked.filters.makes is None
    assert liked.preferred_sizes == ["small"] and liked.preferred_makes == ["lenovo", "dell"]
    assert liked.weights["size"] == pytest.approx(liked.weights["ram"])
    must = build(read("use=any&budget=900&size=small&size_must=on&make=lenovo&make_must=on"))
    assert must.filters.sizes == ["small"] and must.filters.makes == ["lenovo"]
    assert must.preferred_sizes is None and not {"size", "make"} & set(must.weights)
    # "show no others" with none ticked asks for nothing
    assert build(read("use=any&budget=900&size_must=on")).filters.sizes is None


def test_a_use_leaves_out_the_makes_it_is_not_for():
    assert build(read("use=gaming&budget=900")).filters.excluded_makes == ["apple"]
    for asked in ("use=gaming&make=apple", "use=gaming&use=mac", "use=office", "use=gaming&make=hp&make_must=on"):
        assert build(read(f"{asked}&budget=900")).filters.excluded_makes is None, asked


EVERY_ANSWER = (
    "use=office&use=gaming&kind_gaming=light&step_screen=little&budget=1500&cheapest=on&price_min=200"
    "&max_age_days=30&limit_ram_min_gb=32&limit_gpu_min_score=any&any_drive=on&present_cpu=i5-8250u"
    "&size=small&size=medium&size_must=on&make=lenovo&make_must=on&profile=My profile"
)


def test_a_profile_keeps_the_answers_it_was_made_from():
    answers = read(EVERY_ANSWER)
    again = read(answers.query())
    assert again.query() == answers.query() and build(again) == build(answers)
    kept = read(build(answers).answers)
    assert kept.profile == "" and build(kept) == build(answers)


def test_what_changed_is_said_in_a_few_words():
    before = read("use=programming&budget=900&max_age_days=5&price_min=100")
    after = read("use=programming&budget=1000&limit_storage_min_gb=256&size=small&size_must=on&make=hp"
                 "&step_screen=lot&any_drive=on")
    assert differences(before, before) == []
    assert differences(before, after) == [
        "Up to 1000 BAM", "Drive: 256 GB", "Only Up to 14″", "HP", "Any drive, also a hard disk",
        "No lowest price", "Older ads too", "A good screen: a lot",
    ]


# --------------------------------------------------------------------------- #
# From an ad
# --------------------------------------------------------------------------- #


def ad(price=700.0, inches=15.6, title="HP 250 G8", drive="SSD"):
    listing = make_listing(title=title, price_bam=price, storage_type=drive, storage_gb=500)
    specs = listing.parsed_specs.model_copy(update={"screen_size_inches": inches})
    return listing.model_copy(update={"parsed_specs": specs})


def test_like_this_one_but():
    answers = read("use=gaming&budget=900")
    changes = {}
    for key, changed in changes_like(answers, ad(), 40.0, 25.0):
        changes.setdefault(key, []).append(changed)
    assert list(changes) == ["cheaper", "faster", "graphics", "smaller", "screen"]
    assert changes["cheaper"][0].budget == 690
    assert [c.limits for c in changes["faster"]] == [{"cpu_min_score": 45}, {"cpu_min_score": 44}]
    assert changes["graphics"][0].limits == {"gpu_min_score": 30}
    assert changes["smaller"][0].sizes == ("small",) and changes["smaller"][0].size_must
    assert changes["screen"][0].step("screen") == "lot"
    # nothing to better: small, no known hardware, too cheap, screen already counts a lot
    assert changes_like(read("use=creative&budget=900"), ad(100, 13.3), None, None) == []
    assert not [k for k, _ in changes_like(answers, ad(), 99.0, 99.0) if k in ("faster", "graphics")]


def test_answers_that_ask_for_laptops_like_an_ads():
    answers = answers_like(ad(695), 40.0, 25.0)
    assert (answers.uses, answers.budget, answers.sizes) == (("any",), 700, ("medium",))
    assert answers.limits == {"ram_min_gb": 16, "storage_min_gb": 512, "cpu_min_score": 36, "gpu_min_score": 22}
    assert answers_like(ad(695), None, None).limits["cpu_min_score"] is None
    # such laptops usually cost more than a bargain
    assert answers_like(ad(695), 40.0, 25.0, usual_price=901.0).budget == 910
    assert answers_like(ad(695, title="MacBook Air", drive=None), 40.0, 25.0).uses == ("mac",)
    assert answers_like(ad(None), 40.0, 25.0) is None and answers_like(ad(10), 40.0, 25.0) is None
