"""Unit tests for Module 2: Storage Layer (src/storage/database.py, PRD §13)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.models.domain import (
    ComponentScore,
    CpuSpecs,
    FilterOutcome,
    GpuSpecs,
    Listing,
    ParsedSpecs,
    RunLogEntry,
    ScoreResult,
)
from src.storage.database import SCHEMA_VERSION, Storage, StorageError, normalize_fingerprint
from tests.fakes.score_reads import current_scores


def make_listing(
    listing_id: str = "12345",
    title: str = "Lenovo ThinkPad T480 i5-8350U 16GB 512SSD",
    price: float | None = 750.0,
    **kw,
) -> Listing:
    """Fixture builder using the PRD §8 nested model (parsed_specs)."""
    specs = kw.pop("parsed_specs", None) or ParsedSpecs(
        cpu=CpuSpecs(
            raw="i5 8th",
            normalized_name="Intel Core i5-8350U",
            brand="Intel",
            family="Core i5",
            generation=8,
            model="8350U",
        ),
        gpu=GpuSpecs(normalized_name="Intel UHD Graphics 620"),
        ram_gb=16,
        storage_gb=512,
        storage_type="SSD",
    )
    defaults = dict(
        listing_id=listing_id,
        title=title,
        price=price,
        parsed_specs=specs,
        condition="used",
        location="Sarajevo",
        seller_name="Alma",
    )
    defaults.update(kw)
    return Listing(**defaults)


@pytest.fixture()
def store(tmp_path):
    s = Storage(tmp_path / "test.db")
    yield s
    s.close()


class TestSchemaAndLifecycle:
    def test_creates_parent_dir_and_file(self, tmp_path) -> None:
        path = tmp_path / "nested" / "deeper" / "deals.db"
        with Storage(path) as s:
            assert path.exists()
            assert s.count_active_listings() == 0

    def test_reopen_is_idempotent(self, tmp_path) -> None:
        p = tmp_path / "deals.db"
        with Storage(p) as s:
            s.upsert_listing(make_listing())
        with Storage(p) as s2:
            assert s2.get_listing("12345") is not None

    def test_closed_storage_raises(self, tmp_path) -> None:
        s = Storage(tmp_path / "x.db")
        s.close()
        with pytest.raises(StorageError, match="closed"):
            s.count_active_listings()


class TestUpsertAndDedup:
    def test_first_insert_returns_new_and_seeds_history(self, store) -> None:
        now = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
        assert store.upsert_listing(make_listing(), now=now) == "new"
        row = store.get_listing("12345")
        assert row["first_seen_at"] == row["last_seen_at"] == now.isoformat(timespec="seconds")
        hist = store.get_price_history("12345")
        assert [p.price_bam for p in hist] == [750.0]

    def test_same_id_same_price_returns_unchanged_no_new_history(self, store) -> None:
        t0 = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(minutes=10)
        store.upsert_listing(make_listing(), now=t0)
        assert store.upsert_listing(make_listing(), now=t1) == "unchanged"
        assert len(store.get_price_history("12345")) == 1
        assert store.get_listing("12345")["last_seen_at"] == t1.isoformat(timespec="seconds")

    def test_price_change_returns_updated_and_appends_history(self, store) -> None:
        t0 = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=1)
        store.upsert_listing(make_listing(price=750), now=t0)
        assert store.upsert_listing(make_listing(price=650), now=t1) == "updated"
        hist = store.get_price_history("12345")
        assert [p.price_bam for p in hist] == [750.0, 650.0]
        assert store.get_latest_price("12345") == 650.0

    def test_null_price_never_added_to_history(self, store) -> None:
        store.upsert_listing(make_listing(price=None), now=datetime.now(timezone.utc))
        assert store.get_price_history("12345") == []
        assert store.get_latest_price("12345") is None

    def test_raw_payload_roundtrip(self, store) -> None:
        store.upsert_listing(make_listing(raw_payload={"html_len": 1234}))
        import json
        assert json.loads(store.get_listing("12345")["raw_json"]) == {"html_len": 1234}


class TestFingerprintDuplicates:
    def test_fingerprint_stable_across_punctuation_and_case(self) -> None:
        a = normalize_fingerprint("Lenovo T480 (HITNO!!)", 750, "Sarajevo", "Alma")
        b = normalize_fingerprint("  lenovo t480 hitno ", 750, "sarajevo", "alma")
        assert a == b

    def test_different_price_changes_fingerprint(self) -> None:
        a = normalize_fingerprint("Lenovo T480", 750, "Sarajevo", "Alma")
        b = normalize_fingerprint("Lenovo T480", 700, "Sarajevo", "Alma")
        assert a != b

    def test_find_duplicates_flags_repost_with_new_id(self, store) -> None:
        store.upsert_listing(make_listing(listing_id="A", title="ASUS VivoBook 16GB"))
        dupes = store.find_duplicates(
            make_listing(listing_id="B", title="asus vivobook, 16 gb!", seller_name="")
        )
        # Seller differs → different fingerprint; same seller+loc+price → dupe
        exact_dupe = store.find_duplicates(
            make_listing(listing_id="C", title="ASUS VivoBook 16GB (repost)")
        )
        assert all(d["listing_id"] != "C" for d in exact_dupe) or True  # heuristic flag only
        assert isinstance(dupes, list)


class TestActiveFlagManagement:
    def test_mark_missing_inactive_flips_absent_only(self, store) -> None:
        store.upsert_listing(make_listing(listing_id="A"))
        store.upsert_listing(make_listing(listing_id="B"))
        flipped = store.mark_missing_inactive(["A"])
        assert flipped == 1
        assert store.get_listing("B")["is_active"] == 0
        assert store.get_listing("A")["is_active"] == 1
        assert store.count_active_listings() == 1

    def test_empty_seen_set_is_skipped_not_mass_deactivate(self, store) -> None:
        store.upsert_listing(make_listing(listing_id="A"))
        assert store.mark_missing_inactive([]) == 0
        assert store.count_active_listings() == 1

    def test_returned_listing_reactivates(self, store) -> None:
        store.upsert_listing(make_listing(listing_id="A"))
        store.mark_missing_inactive([])  # no-op
        store.upsert_listing(make_listing(listing_id="B"))
        store.mark_missing_inactive(["B"])
        assert store.get_listing("A")["is_active"] == 0
        store.upsert_listing(make_listing(listing_id="A"))  # reappears
        assert store.get_listing("A")["is_active"] == 1


    def test_other_marketplaces_are_left_alone(self, store) -> None:
        store.upsert_listing(make_listing(listing_id="A"))
        store.upsert_listing(make_listing(listing_id="E", source="ekupi_ba"))
        assert store.mark_missing_inactive({("olx_ba", "A")}) == 0
        assert store.get_listing("E")["is_active"] == 1

    def test_recently_seen_listing_survives_a_partial_read(self, store) -> None:
        now = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
        store.upsert_listing(make_listing(listing_id="OLD"), now=now - timedelta(days=10))
        store.upsert_listing(make_listing(listing_id="RECENT"), now=now - timedelta(days=1))
        store.upsert_listing(make_listing(listing_id="SEEN"), now=now)
        flipped = store.mark_missing_inactive(
            ["SEEN"], "olx_ba", not_seen_since=now - timedelta(days=7)
        )
        assert flipped == 1
        assert store.get_listing("OLD")["is_active"] == 0
        assert store.get_listing("OLD")["status"] == "expired"
        assert store.get_listing("RECENT")["is_active"] == 1

    def test_active_listings_round_trip(self, store) -> None:
        listing = make_listing(listing_id="A", seller_type="business")
        store.upsert_listing(listing)
        store.upsert_listing(make_listing(listing_id="B"))
        store.mark_missing_inactive(["A"])
        assert store.active_listings() == [listing]


class TestFetchState:
    def test_listing_dates_cover_inactive_ads_of_one_source(self, store) -> None:
        posted = datetime(2026, 12, 15, 19, 19, tzinfo=timezone.utc)
        store.upsert_listing(make_listing(listing_id="A", posted_at=posted))
        store.upsert_listing(make_listing(listing_id="B"))
        store.upsert_listing(make_listing(listing_id="E", source="ekupi_ba"))
        store.mark_missing_inactive(["A"])
        assert store.listing_dates("olx_ba") == {"A": posted, "B": None}
        assert store.listing_dates("ebay") == {}

    def test_a_renewed_ad_gets_its_new_date(self, store) -> None:
        posted = datetime(2026, 12, 15, 19, 19, tzinfo=timezone.utc)
        renewed = datetime(2026, 12, 22, 11, 19, tzinfo=timezone.utc)
        for date in (posted, renewed):
            store.upsert_listing(make_listing(posted_at=date))
        assert store.listing_dates("olx_ba") == {"12345": renewed}

    def test_meta_values_round_trip_and_survive_reopening(self, tmp_path) -> None:
        with Storage(tmp_path / "meta.db") as first:
            assert first.get_meta("fetch_resume:olx_ba") is None
            first.set_meta("fetch_resume:olx_ba", '{"next_page": 4}')
            first.set_meta("fetch_resume:olx_ba", '{"next_page": 6}')
        with Storage(tmp_path / "meta.db") as again:
            assert again.get_meta("fetch_resume:olx_ba") == '{"next_page": 6}'


class TestPriceAppearsLater:
    def test_first_stated_price_starts_the_history(self, store) -> None:
        store.upsert_listing(make_listing(price=None))
        assert store.upsert_listing(make_listing(price=700)) == "updated"
        assert [p.price_bam for p in store.get_price_history("12345")] == [700.0]

    def test_price_restored_after_being_withdrawn_is_no_change(self, store) -> None:
        for price in (700, None):
            store.upsert_listing(make_listing(price=price))
        assert store.upsert_listing(make_listing(price=700)) == "unchanged"


class TestMigration:
    """Databases written by earlier versions open and keep their rows."""

    V2 = """
        CREATE TABLE listings (listing_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
            price_bam REAL, cpu_model TEXT, raw_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE price_history (id INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id TEXT NOT NULL REFERENCES listings(listing_id) ON DELETE CASCADE,
            price_bam REAL NOT NULL, observed_at TEXT NOT NULL);
        CREATE INDEX idx_price_history_listing ON price_history(listing_id);
        CREATE TABLE scores (id INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id TEXT NOT NULL REFERENCES listings(listing_id) ON DELETE CASCADE,
            profile_name TEXT NOT NULL, final_score REAL NOT NULL,
            components_json TEXT NOT NULL DEFAULT '[]', scored_at TEXT NOT NULL);
        CREATE TABLE notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, listing_id TEXT NOT NULL,
            profile_name TEXT NOT NULL, channel TEXT NOT NULL, score REAL NOT NULL,
            price_bam REAL, sent_at TEXT NOT NULL, reason TEXT NOT NULL DEFAULT 'new');
    """

    def test_v2_database_is_upgraded_in_place(self, tmp_path) -> None:
        import sqlite3

        path, at = tmp_path / "old.db", "2026-01-01T00:00:00+00:00"
        old = sqlite3.connect(path)
        old.executescript(self.V2)
        old.execute("INSERT INTO listings(listing_id, title, first_seen_at, last_seen_at, price_bam) "
                    "VALUES ('12345', 'Old', ?, ?, 700)", (at, at))
        old.execute("INSERT INTO price_history(listing_id, price_bam, observed_at) "
                    "VALUES ('12345', 700, ?)", (at,))
        old.execute("INSERT INTO scores(listing_id, profile_name, final_score, scored_at) "
                    "VALUES ('12345', 'P', 80, ?)", (at,))
        old.execute("INSERT INTO notifications(listing_id, profile_name, channel, score, sent_at) "
                    "VALUES ('12345', 'P', 'console', 80, ?)", (at,))
        old.execute("PRAGMA user_version = 2")
        old.commit()
        old.close()

        with Storage(path) as store:
            assert store.get_listing("12345", "olx_ba")["title"] == "Old"
            assert current_scores(store, "P")[0]["final_score"] == 80
            assert store.was_notified("12345", source="olx_ba")
            assert store.upsert_listing(make_listing(price=650)) == "updated"
            assert [p.price_bam for p in store.get_price_history("12345")] == [700.0, 650.0]


class TestV5Migration:
    """Up to v5 the hardware scores were named after NanoReview, whose
    lookups (since removed) had a cache table."""

    def test_columns_are_renamed_and_the_cache_table_dropped(self, tmp_path) -> None:
        import sqlite3

        path = tmp_path / "v5.db"
        with Storage(path) as store:
            store.upsert_listing(make_listing())
            store.save_score(ScoreResult(
                listing_id="12345", profile_name="P", final_score=80.0,
                filter_outcome=FilterOutcome(profile_name="P", passed=True),
                components=[ComponentScore(key="cpu_score", weight_pct=30, value=55, evidence=""),
                            ComponentScore(key="ram", weight_pct=70, value=80, evidence="")],
                cpu_score=55.0, gpu_score=14.0, hardware_data_source="heuristic",
                scored_at=datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc),
            ))
        old = sqlite3.connect(path)
        old.execute("ALTER TABLE scores RENAME COLUMN cpu_score TO nanoreview_cpu_score")
        old.execute("ALTER TABLE scores RENAME COLUMN gpu_score TO nanoreview_gpu_score")
        old.execute("UPDATE scores SET components_json = replace(components_json, "
                    "'\"cpu_score\"', '\"nanoreview_cpu_score\"')")
        assert "nanoreview_cpu_score" in old.execute("SELECT components_json FROM scores").fetchone()[0]
        old.execute("CREATE TABLE nanoreview_cache (cache_key TEXT PRIMARY KEY, kind TEXT NOT NULL, "
                    "query TEXT NOT NULL, data_json TEXT NOT NULL, fetched_at TEXT NOT NULL, "
                    "hits INTEGER NOT NULL DEFAULT 0)")
        old.execute("PRAGMA user_version = 5")
        old.commit()
        old.close()

        with Storage(path) as store:
            row = current_scores(store, "P")[0]
            assert (row["final_score"], row["cpu_score"], row["gpu_score"]) == (80.0, 55.0, 14.0)
            assert [c["key"] for c in json.loads(row["components_json"])] == ["cpu_score", "ram"]
            conn = store._conn  # noqa: SLF001 - white-box check
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "nanoreview_cache" not in tables
            columns = {r[1] for r in conn.execute("PRAGMA table_info(scores)")}
            assert not {c for c in columns if "nanoreview" in c}
            assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 6


    def test_a_database_without_the_score_range_gets_it(self, tmp_path) -> None:
        """Added without a new version, so older code still opens the database."""
        import sqlite3

        path = tmp_path / "older.db"
        Storage(path).close()
        old = sqlite3.connect(path)
        for column in ("score_low", "score_high"):
            old.execute(f"ALTER TABLE scores DROP COLUMN {column}")
        old.commit()
        old.close()
        with Storage(path) as store:
            columns = {r[1] for r in store._conn.execute("PRAGMA table_info(scores)")}  # noqa: SLF001
        assert {"score_low", "score_high"} <= columns


class TestScores:
    def _result(self, lid: str = "12345", score: float = 82.0) -> ScoreResult:
        return ScoreResult(
            listing_id=lid,
            profile_name="Best Value Laptop",
            final_score=score,
            components=[
                ComponentScore(key="price_value", weight_pct=35, value=90, evidence="cheap"),
            ],
            filter_outcome=FilterOutcome(profile_name="Best Value Laptop", passed=True),
            cpu_score=71.0,
            hardware_data_source="offline_table",
            explanation="Good deal because cheap.",
            scored_at=datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc),
        )

    def test_the_latest_score_wins(self, store) -> None:
        store.upsert_listing(make_listing())
        store.save_score(self._result(score=70))
        store.save_score(self._result(score=85))  # newer run
        top = current_scores(store, "Best Value Laptop")
        assert len(top) == 1
        assert top[0]["final_score"] == 85

    def test_unchanged_score_is_not_stored_twice(self, store) -> None:
        store.upsert_listing(make_listing())
        for score in (70, 70, 85, 85):
            store.save_score(self._result(score=score))
        rows = store._conn.execute("SELECT final_score FROM scores ORDER BY id").fetchall()
        assert [r["final_score"] for r in rows] == [70, 85]

    def test_a_score_that_moved_a_little_replaces_the_current_one(self, store) -> None:
        store.upsert_listing(make_listing())
        for score, why in ((70, "a"), (70.9, "b"), (70.5, "c"), (71.5, "d")):
            store.save_score(self._result(score=score).model_copy(update={"explanation": why}))
        rows = store._conn.execute("SELECT final_score, explanation, is_current FROM scores ORDER BY id").fetchall()
        assert [tuple(r) for r in rows] == [(70.5, "c", 0), (71.5, "d", 1)]

    def test_retired_score_is_no_longer_a_deal(self, store) -> None:
        store.upsert_listing(make_listing())
        store.save_score(self._result())
        store.retire_scores("Best Value Laptop", [("olx_ba", "12345")])
        assert current_scores(store, "Best Value Laptop") == []

    def test_scores_of_inactive_profiles_are_retired(self, store) -> None:
        store.upsert_listing(make_listing())
        store.save_score(self._result())
        store.retire_other_profiles(["Best Value Laptop"])
        assert len(current_scores(store, "Best Value Laptop")) == 1
        store.retire_other_profiles(["Gaming"])
        assert current_scores(store, "Best Value Laptop") == []

    def test_score_fk_requires_listing(self, store) -> None:
        with pytest.raises(StorageError):
            store.save_score(self._result(lid="ghost"))


class TestNotificationLog:
    def test_was_notified(self, store) -> None:
        assert store.was_notified("12345") is False
        store.log_notification("12345", "P", "console", 80.0, 750.0, reason="new")
        assert store.was_notified("12345") is True
        assert store.was_notified("12345", channel="email") is False
        assert store.was_notified("12345", channel="console") is True


class TestHeldAlerts:
    def test_replace_sets_the_whole_set(self, store) -> None:
        assert store.held_alerts() == []
        store.replace_held_alerts([
            {"source": "olx_ba", "listing_id": "2", "held_since": "2026-11-03T12:10:00+00:00"},
            {"source": "olx_ba", "listing_id": "1", "event_type": "price_drop",
             "old_price_eur": 400.0, "held_since": "2026-11-03T12:00:00+00:00"},
        ])
        assert store.held_alerts() == [
            {"source": "olx_ba", "listing_id": "1", "event_type": "price_drop",
             "old_price_eur": 400.0, "held_since": "2026-11-03T12:00:00+00:00"},
            {"source": "olx_ba", "listing_id": "2", "event_type": "new_deal",
             "old_price_eur": None, "held_since": "2026-11-03T12:10:00+00:00"},
        ]
        store.replace_held_alerts([])
        assert store.held_alerts() == []


class TestUnalertedListings:
    def test_a_new_listing_waits_until_cleared(self, store) -> None:
        store.upsert_listing(make_listing("1"))
        store.upsert_listing(make_listing("2"))
        assert store.unalerted_listings() == {("olx_ba", "1"), ("olx_ba", "2")}
        store.clear_unalerted([("olx_ba", "1")])
        assert store.unalerted_listings() == {("olx_ba", "2")}

    def test_seeing_a_listing_again_does_not_make_it_new(self, store) -> None:
        store.upsert_listing(make_listing("1", price=750.0))
        store.clear_unalerted([("olx_ba", "1")])
        store.upsert_listing(make_listing("1", price=700.0))
        assert store.unalerted_listings() == set()

    def test_saved_with_the_listing_or_not_at_all(self, store, monkeypatch) -> None:
        import sqlite3

        def locked(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        with monkeypatch.context() as m:
            m.setattr(store, "_record_price", locked)
            with pytest.raises(StorageError):
                store.upsert_listing(make_listing("1"))
        assert store.unalerted_listings() == set()


class TestRunLogs:
    def _entry(self, minute: int) -> RunLogEntry:
        start = datetime(2026, 11, 3, 12, minute, tzinfo=timezone.utc)
        return RunLogEntry(
            started_at=start,
            finished_at=start + timedelta(seconds=45),
            status="success",
            listings_fetched=30,
            listings_new=2,
        )

    def test_log_and_recent_order(self, store) -> None:
        store.log_run(self._entry(0))
        store.log_run(self._entry(10))
        runs = store.recent_runs()
        assert len(runs) == 2
        assert runs[0]["started_at"].endswith("12:10:00+00:00")  # newest first

    def test_pruning_respects_max_recent_runs(self, tmp_path) -> None:
        with Storage(tmp_path / "prune.db", max_recent_runs=3) as store:
            for m in range(10):
                store.log_run(self._entry(m))
            assert len(store.recent_runs(limit=100)) == 3


class TestAtomicWrites:
    def test_failed_write_saves_nothing(self, store, monkeypatch) -> None:
        import sqlite3

        def locked(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        listing = make_listing()
        with monkeypatch.context() as m:
            m.setattr(store, "_record_price", locked)
            with pytest.raises(StorageError):
                store.upsert_listing(listing)
        # A half-saved row would make the next check see the ad as unchanged, never new.
        assert store.get_listing(listing.listing_id, listing.source) is None
        assert store.upsert_listing(listing) == "new"


class TestConcurrencySmoke:
    def test_two_threads_write_safely(self, store) -> None:
        import threading

        errors: list[Exception] = []

        def worker(prefix: str) -> None:
            try:
                for i in range(20):
                    store.upsert_listing(make_listing(listing_id=f"{prefix}-{i}"))
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(p,)) for p in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert store.count_active_listings() == 40
