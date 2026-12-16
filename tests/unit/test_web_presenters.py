"""Presentation helpers of the dashboard: notes, links, chart, catalog facets."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.web.catalog import CatalogQuery, graphics_kind, ram_bucket, storage_bucket
from src.web.deal_queries import storage_size
from src.web.presenters import (
    confidence_level,
    filter_summary,
    price_chart,
    query_url,
    run_level,
    score_notes,
    weight_shares,
    without_value,
)


class TestScoreNotes:
    def test_each_reason_gets_a_level(self):
        notes = score_notes(
            "Strong price: 792 EUR near the bottom of the budget range. "
            "CPU score is acceptable according to an offline estimate. "
            "GPU score is weak or missing. "
            "Score lowered from 83 to 76: confidence is only 50% because data is missing or unconfirmed.",
            confidence=0.5,
        )
        assert [level for level, _ in notes] == ["ok", "note", "warn", "warn"]
        assert notes[0][1] == "Strong price: 792 EUR near the bottom of the budget range."

    @pytest.mark.parametrize(
        ("sentence", "level"),
        [
            ("Strong price: 281 EUR is 38% below what ads with similar hardware ask (about 453 EUR).", "ok"),
            ("Fair price: 435 EUR is close to what ads with similar hardware ask (about 461 EUR).", "note"),
            ("High price: 520 EUR is 22% above what ads with similar hardware ask (about 426 EUR).", "warn"),
            ("Price 358 EUR is within budget; with the CPU unknown, it is not compared with similar ads.", "warn"),
        ],
    )
    def test_how_the_price_compares_with_similar_ads(self, sentence, level):
        assert score_notes(sentence) == [(level, sentence)]

    def test_lowered_score_with_little_known_is_an_error(self):
        [(level, _)] = score_notes("Score lowered from 70 to 40: confidence is only 10%.", confidence=0.1)
        assert level == "err"

    def test_decimal_numbers_do_not_split_sentences(self):
        notes = score_notes("Price 1.5 times the median. Old DDR3 memory is slower than DDR4/DDR5.")
        assert len(notes) == 2

    @pytest.mark.parametrize("text", [None, "", "   "])
    def test_no_explanation_no_notes(self, text):
        assert score_notes(text) == []


@pytest.mark.parametrize(
    "confidence, level", [(None, "err"), (0.1, "err"), (0.3, "warn"), (0.59, "warn"), (0.6, "ok"), (1.0, "ok")]
)
def test_confidence_level(confidence, level):
    assert confidence_level(confidence, 0.6) == level


@pytest.mark.parametrize(
    "status, level",
    [("success", "ok"), ("partial", "warn"), ("failed", "err"), ("blocked", "err"), ("odd", "warn"), (None, "warn")],
)
def test_run_level(status, level):
    assert run_level(status) == level


class TestQueryUrl:
    def test_replaces_and_keeps_repeated_keys(self):
        params = [("ram", "le8"), ("ram", "12-16"), ("sort_by", "price"), ("q", "")]
        assert query_url("/deals", params, sort_by="score") == "/deals?ram=le8&ram=12-16&sort_by=score"

    def test_none_drops_a_key(self):
        assert query_url("/deals", [("min_score", "50")], min_score=None) == "/deals"

    def test_without_one_value(self):
        params = [("ram", "le8"), ("ram", "12-16")]
        assert without_value("/deals", params, "ram", "le8") == "/deals?ram=12-16"

    def test_values_are_encoded(self):
        assert query_url("/deals", [], q="i7 & 16GB") == "/deals?q=i7+%26+16GB"


class TestPriceChart:
    NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)

    def test_nothing_to_draw(self):
        assert price_chart([], now=self.NOW) is None

    def test_steps_from_price_to_price_and_runs_to_now(self):
        chart = price_chart(
            [
                {"observed_at": "2026-12-01T00:00:00+00:00", "price_bam": 1600},
                {"observed_at": "2026-12-08T00:00:00+00:00", "price_bam": 1450},
            ],
            now=self.NOW,
        )
        first, second = chart["marks"]
        assert first["y"] < second["y"]  # the lower price sits lower on the chart
        assert chart["line"] == f"M{first['x']} {first['y']} H{second['x']} V{second['y']} H{chart['end_x']}"
        assert chart["changes"] == 1
        assert chart["current"]["price"] == 1450
        assert chart["low"] is None  # the low is the current price, already labelled
        assert [t["price"] for t in chart["ticks"]] == [1400, 1500, 1600, 1700]

    def test_earlier_low_is_marked(self):
        chart = price_chart(
            [
                {"observed_at": "2026-12-01T00:00:00+00:00", "price_bam": 1500},
                {"observed_at": "2026-12-05T00:00:00+00:00", "price_bam": 1300},
                {"observed_at": "2026-12-08T00:00:00+00:00", "price_bam": 1400},
            ],
            now=self.NOW,
        )
        assert chart["low"]["price"] == 1300

    def test_bad_points_are_skipped(self):
        chart = price_chart(
            [{"observed_at": "not a date", "price_bam": 1}, {"observed_at": "2026-12-01T00:00:00", "price_bam": 900}],
            now=self.NOW,
        )
        assert len(chart["marks"]) == 1 and chart["changes"] == 0


def test_filter_summary_reads_a_profile_filter_dict():
    parts = filter_summary(
        {"price_min": 1500, "price_max": 2500, "ram_min_gb": 16, "storage_type_required": "SSD",
         "dedicated_gpu_required": False, "condition_allowed": ["new", "used"], "exclude_damaged": True}
    )
    assert parts == ["1500–2500 BAM", "RAM ≥ 16 GB", "SSD only", "Condition: new, used", "Not damaged"]
    assert filter_summary({"price_max": 900, "storage_type_required": "any"}) == ["Up to 900 BAM"]
    assert filter_summary({}) == []


def test_weight_shares_are_percent_of_the_total_largest_first():
    shares = weight_shares({"price_value": 30, "ram": 10, "freshness": 0, "cpu_score": 20})
    assert [(label, round(share)) for label, share in shares] == [
        ("Price value", 50), ("CPU benchmark", 33), ("Memory", 17)
    ]
    assert weight_shares({}) == []


@pytest.mark.parametrize(
    "gb, text", [(256, "256 GB"), (512, "512 GB"), (1000, "1 TB"), (1024, "1 TB"), (1536, "1.5 TB"), (2048, "2 TB")]
)
def test_storage_size(gb, text):
    assert storage_size(gb) == text


@pytest.mark.parametrize("gb, bucket", [(None, "unknown"), (0, "unknown"), (4, "le8"), (8, "le8"), (12, "12-16"),
                                        (16, "12-16"), (24, "24-32"), (32, "24-32"), (64, "gt32")])
def test_ram_bucket(gb, bucket):
    assert ram_bucket(gb) == bucket


@pytest.mark.parametrize("gb, bucket", [(None, "unknown"), (0, "unknown"), (128, "lt512"), (256, "lt512"),
                                        (320, "lt512"), (480, "512"), (500, "512"), (512, "512"),
                                        (1000, "1tb"), (1024, "1tb"), (1536, "gt1tb"), (2048, "gt1tb")])
def test_storage_bucket(gb, bucket):
    assert storage_bucket(gb) == bucket


@pytest.mark.parametrize(
    "gpu, kind",
    [
        ({"gpu_type": "dedicated"}, "dedicated"),
        ({"gpu_type": "unknown", "is_dedicated": True}, "dedicated"),
        ({"gpu_type": "integrated"}, "integrated"),
        ({"from_cpu": True}, "integrated"),
        ({}, "unknown"),
    ],
)
def test_graphics_kind(gpu, kind):
    assert graphics_kind({"gpu": gpu}) == kind


class TestCatalogQuery:
    def test_reads_the_query_string(self):
        q = CatalogQuery.from_params(
            [("ram", "le8"), ("ram", "gt32"), ("graphics", "dedicated"), ("condition", "used"),
             ("price_min", "500"), ("price_max", ""), ("min_score", "60.5"), ("age", "3"),
             ("confident", "1"), ("q", "  thinkpad "), ("profile_name", "Gaming")]
        )
        assert q.ram == {"le8", "gt32"} and q.graphics == {"dedicated"} and q.condition == {"used"}
        assert (q.price_min, q.price_max, q.min_score) == (500.0, None, 60.5)
        assert q.max_age_days == 3 and q.confident_only and q.text == "thinkpad"
        assert q.profile_name == "Gaming"
        assert q.active_filters == 9  # price counts once although only its minimum is set

    def test_ignores_unknown_and_malformed_values(self):
        q = CatalogQuery.from_params(
            [("ram", "huge"), ("graphics", "<b>"), ("price_min", "cheap"), ("age", "99"), ("confident", "yes")]
        )
        assert q == CatalogQuery()
        assert q.active_filters == 0
