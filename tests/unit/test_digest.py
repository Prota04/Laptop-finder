"""The daily or weekly deal digest: when it is due, what it lists, how a check sends it."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src.config import DigestConfig
from src.services import digest
from src.services.scheduler import PipelineScheduler
from src.storage.database import Storage
from src.utils.formatters import format_deal_digest

from tests.fakes.scheduler_fakes import FakeAdapter, RecordingNotifier
from tests.unit.test_scheduler import adapter_map_factory, make_app_cfg, profile_dict, two_raw

SARAJEVO = ZoneInfo("Europe/Sarajevo")
DAILY = DigestConfig(frequency="daily", hour=8)
WEEKLY = DigestConfig(frequency="weekly", weekday="monday", hour=8)


def local(*args: int) -> datetime:
    return datetime(*args, tzinfo=SARAJEVO)


# --------------------------------------------------------------------------- #
# When a digest is due
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("cfg", "now", "latest"),
    [
        (DAILY, local(2026, 12, 14, 10, 0), local(2026, 12, 14, 8, 0)),
        (DAILY, local(2026, 12, 14, 8, 0), local(2026, 12, 14, 8, 0)),
        (DAILY, local(2026, 12, 14, 7, 59), local(2026, 12, 13, 8, 0)),
        # 14 December 2026 is a Monday.
        (WEEKLY, local(2026, 12, 16, 9, 0), local(2026, 12, 14, 8, 0)),
        (WEEKLY, local(2026, 12, 14, 7, 0), local(2026, 12, 7, 8, 0)),
        (WEEKLY, local(2026, 12, 21, 8, 30), local(2026, 12, 21, 8, 0)),
    ],
)
def test_latest_time(cfg, now, latest):
    assert digest.latest_time(cfg, now.astimezone(timezone.utc), SARAJEVO) == latest


def test_times_are_local_wall_clock_across_a_clock_change():
    # Clocks went forward on 29 March 2026: 08:00 is 06:00 UTC from then on.
    before = digest.latest_time(DAILY, datetime(2026, 3, 28, 12, tzinfo=timezone.utc), SARAJEVO)
    after = digest.latest_time(DAILY, datetime(2026, 3, 30, 12, tzinfo=timezone.utc), SARAJEVO)
    assert before.astimezone(timezone.utc).hour == 7
    assert after.astimezone(timezone.utc).hour == 6
    assert (before.hour, after.hour) == (8, 8)


def test_next_time_and_off():
    now = local(2026, 12, 16, 9, 0)
    assert digest.next_time(DAILY, now, SARAJEVO) == local(2026, 12, 17, 8, 0)
    assert digest.next_time(WEEKLY, now, SARAJEVO) == local(2026, 12, 21, 8, 0)
    off = DigestConfig()
    assert off.frequency == "off"
    assert digest.latest_time(off, now, SARAJEVO) is None
    assert digest.next_time(off, now, SARAJEVO) is None


def test_is_due_once_a_time_has_passed_since_the_last():
    now = local(2026, 12, 14, 9, 0)
    assert digest.is_due(DAILY, now, SARAJEVO, local(2026, 12, 13, 22, 0))
    assert digest.is_due(DAILY, now, SARAJEVO, local(2026, 12, 10, 9, 0))  # days missed: one
    assert not digest.is_due(DAILY, now, SARAJEVO, local(2026, 12, 14, 8, 30))
    assert not digest.is_due(DAILY, now, SARAJEVO, None)
    assert not digest.is_due(DigestConfig(), now, SARAJEVO, local(2026, 1, 1, 0, 0))


def test_unknown_timezone_falls_back_to_utc():
    assert digest.zone("Mars/Olympus") is timezone.utc
    assert digest.zone("Europe/Sarajevo") == SARAJEVO


# --------------------------------------------------------------------------- #
# What it lists
# --------------------------------------------------------------------------- #


def scored(listing_id: str, score: float, *, profile: str = "A", accessory: bool = False, **listing):
    defaults = {
        "source": "olx_ba", "listing_id": listing_id, "title": f"Laptop {listing_id}",
        "price": 900.0, "currency": "BAM", "location": "Tuzla",
        "url": f"https://olx.ba/artikal/{listing_id}", "posted_at": None,
        "is_accessory_or_parts": accessory,
    }
    return SimpleNamespace(
        listing=SimpleNamespace(**{**defaults, **listing}),
        profile_name=profile, final_score=score, distance_km=None,
    )


def test_pick_deals_keeps_each_profiles_best():
    results = [
        SimpleNamespace(profile_name="A", scored=[scored("1", 60), scored("2", 90), scored("3", 75)]),
        SimpleNamespace(profile_name="B", scored=[scored("2", 70, profile="B"), scored("4", 50, profile="B")]),
        SimpleNamespace(profile_name="C", scored=[]),
    ]
    sections = digest.pick_deals(results, 2)
    assert [s.profile_name for s in sections] == ["A", "B", "C"]
    assert [d.listing.listing_id for d in sections[0].deals] == ["2", "3"]
    assert [d.listing.listing_id for d in sections[1].deals] == ["2", "4"]
    assert sections[2].deals == []


def test_pick_deals_leaves_out_what_admit_refuses():
    results = [SimpleNamespace(profile_name="A", scored=[scored("1", 99, accessory=True), scored("2", 40)])]
    (section,) = digest.pick_deals(results, 5, admit=lambda sl: not sl.listing.is_accessory_or_parts)
    assert [d.listing.listing_id for d in section.deals] == ["2"]


def test_digest_message():
    when = local(2026, 12, 14, 8, 20)
    near = scored("7", 82.4, title="Lenovo Legion 5", price=950.0,
                  posted_at=when - timedelta(days=3))
    near.distance_km = 12.3
    sections = [
        digest.DigestSection("Gaming Budget", [near, scored("8", 61)]),
        digest.DigestSection("Student Basic", []),
    ]
    text = format_deal_digest(sections, frequency="weekly", when=when)
    assert text.startswith(
        "Weekly digest: best laptop deals still listed\nMonday 14 December 2026"
    )
    assert (
        "Gaming Budget\n\n"
        "1. 82.4/100 · 950 BAM · Lenovo Legion 5\n"
        "   Tuzla, 12 km away · posted 3 days ago\n"
        "   https://olx.ba/artikal/7\n\n"
        "2. 61/100 · 900 BAM · Laptop 8\n"
        "   Tuzla\n"
        "   https://olx.ba/artikal/8"
    ) in text
    assert text.endswith("Student Basic\nNothing listed fits this profile right now.")
    assert format_deal_digest([], frequency="daily", when=when).startswith("Daily digest")
    assert "No active search profiles." in format_deal_digest([], frequency="daily", when=when)


def test_long_digest_is_cut_and_says_how_much_was_left_out():
    deals = [scored(str(i), 90 - i, title="x" * 150) for i in range(10)]
    sections = [digest.DigestSection("A", deals[:5]), digest.DigestSection("B", deals[5:])]
    text = format_deal_digest(sections, frequency="daily", when=local(2026, 12, 14, 8), max_chars=900)
    assert len(text) <= 900
    assert "1. 90/100" in text
    shown = text.count("/100 ·")
    assert text.endswith(f"…and {10 - shown} more; the dashboard lists them all.")


# --------------------------------------------------------------------------- #
# A check sends it
# --------------------------------------------------------------------------- #


class DigestNotifier(RecordingNotifier):
    """Records alerts and digests; ``delivers`` says whether channels accept it."""

    def __init__(self, delivers: bool = True) -> None:
        super().__init__()
        self.digests: list[str] = []
        self.delivers = delivers

    def send_digest(self, text: str) -> dict[str, bool]:
        self.digests.append(text)
        return {"telegram": self.delivers}


@pytest.fixture()
def db(tmp_path):
    with Storage(tmp_path / "deals.db") as storage:
        yield storage


def digest_cfg(base_config_dict, *, profiles=None, **digest_settings):
    base_config_dict["timezone"] = "Europe/Sarajevo"
    return make_app_cfg(
        base_config_dict,
        profiles=profiles,
        notification={
            "minimum_score": 0.0,
            "digest": {"frequency": "daily", "hour": 8, **digest_settings},
        },
    )


async def check(cfg, db, now, notifier, *, listings=None, dry_run=False, **scheduler_kwargs):
    scheduler = PipelineScheduler(
        cfg, db,
        adapter_factory=adapter_map_factory(
            {"olx_ba": FakeAdapter(listings=two_raw() if listings is None else listings)}
        ),
        notifier=notifier,
        now_fn=lambda: now,
        **scheduler_kwargs,
    )
    return await scheduler.run_once(dry_run=dry_run)


@pytest.mark.asyncio
async def test_first_digest_comes_at_its_next_time_then_once_a_day(base_config_dict, db):
    cfg = digest_cfg(base_config_dict)
    notifier = DigestNotifier()
    # Turned on in the evening: nothing yet, though 08:00 has passed today.
    first = await check(cfg, db, local(2026, 12, 14, 19, 0), notifier)
    assert not first.digest_sent and notifier.digests == []
    await check(cfg, db, local(2026, 12, 15, 7, 50), notifier)
    assert notifier.digests == []

    second = await check(cfg, db, local(2026, 12, 15, 8, 10), notifier)
    assert second.digest_sent
    (text,) = notifier.digests
    assert text.startswith("Daily digest: best laptop deals still listed\nTuesday 15 December 2026")
    assert "Best Value Laptop\n\n1. " in text and "2. " in text

    await check(cfg, db, local(2026, 12, 15, 18, 0), notifier)
    assert len(notifier.digests) == 1
    # Three days with the app off give one digest, not three.
    await check(cfg, db, local(2026, 12, 19, 12, 0), notifier)
    await check(cfg, db, local(2026, 12, 19, 12, 30), notifier)
    assert len(notifier.digests) == 2
    assert db.get_meta(digest.SENT_AT_KEY) == local(2026, 12, 19, 12, 0).isoformat()


@pytest.mark.asyncio
async def test_digest_lists_the_best_deals_per_profile(base_config_dict, db):
    cfg = digest_cfg(base_config_dict, deals_per_profile=1)
    notifier = DigestNotifier()
    await check(cfg, db, local(2026, 12, 14, 7, 0), notifier)
    result = await check(cfg, db, local(2026, 12, 14, 8, 5), notifier)
    (text,) = notifier.digests
    best = max(result.profile_results[0].scored, key=lambda sl: sl.final_score)
    assert "1. " in text and "2. " not in text
    assert best.listing.url in text


@pytest.mark.asyncio
async def test_digest_off_sends_nothing_and_owes_nothing(base_config_dict, db):
    cfg = digest_cfg(base_config_dict, frequency="off")
    notifier = DigestNotifier()
    await check(cfg, db, local(2026, 12, 14, 7, 0), notifier)
    await check(cfg, db, local(2026, 12, 16, 12, 0), notifier)
    assert notifier.digests == []
    # Turned on at noon: the next one is tomorrow at 08:00, not now.
    on = digest_cfg(base_config_dict)
    await check(on, db, local(2026, 12, 16, 12, 30), notifier)
    assert notifier.digests == []
    await check(on, db, local(2026, 12, 17, 8, 0), notifier)
    assert len(notifier.digests) == 1


@pytest.mark.asyncio
async def test_dry_run_and_switched_off_alerts_send_no_digest(base_config_dict, db):
    cfg = digest_cfg(base_config_dict)
    notifier = DigestNotifier()
    await check(cfg, db, local(2026, 12, 14, 7, 0), notifier)
    await check(cfg, db, local(2026, 12, 14, 9, 0), notifier, dry_run=True)
    assert notifier.digests == []
    base_config_dict["notification"]["enabled"] = False
    muted = digest_cfg(base_config_dict)
    await check(muted, db, local(2026, 12, 14, 9, 0), notifier)
    assert notifier.digests == []


@pytest.mark.asyncio
async def test_undelivered_digest_is_tried_again_by_the_next_check(base_config_dict, db):
    cfg = digest_cfg(base_config_dict)
    await check(cfg, db, local(2026, 12, 14, 7, 0), DigestNotifier())
    failing = DigestNotifier(delivers=False)
    result = await check(cfg, db, local(2026, 12, 14, 8, 10), failing)
    assert not result.digest_sent
    assert any("could deliver the digest" in e for e in result.errors)
    working = DigestNotifier()
    again = await check(cfg, db, local(2026, 12, 14, 8, 40), working)
    assert again.digest_sent and len(working.digests) == 1


@pytest.mark.asyncio
async def test_digest_waits_while_a_profile_cannot_be_scored(base_config_dict, db, monkeypatch):
    cfg = digest_cfg(
        base_config_dict,
        profiles=[profile_dict(), profile_dict(name="Second", filters={"price_max": 2000})],
    )
    notifier = DigestNotifier()
    await check(cfg, db, local(2026, 12, 14, 7, 0), notifier)

    import src.services.scheduler as scheduler_module

    real = scheduler_module.score_listings

    def flaky(listings, profile, **kw):
        if profile.name == "Second":
            raise RuntimeError("boom")
        return real(listings, profile, **kw)

    monkeypatch.setattr(scheduler_module, "score_listings", flaky)
    waiting = await check(cfg, db, local(2026, 12, 14, 8, 10), notifier)
    assert notifier.digests == []
    assert "the digest waits for a check that scores every profile" in waiting.warnings
    monkeypatch.setattr(scheduler_module, "score_listings", real)
    await check(cfg, db, local(2026, 12, 14, 8, 40), notifier)
    assert len(notifier.digests) == 1
    assert "Best Value Laptop" in notifier.digests[0] and "Second" in notifier.digests[0]


@pytest.mark.asyncio
async def test_digest_follows_the_alert_hardware_minimums(base_config_dict, db):
    # No benchmark is known offline, so a CPU minimum leaves nothing to list.
    base_config_dict["notification"]["minimum_nanoreview_cpu_score"] = 1000
    cfg = digest_cfg(base_config_dict)
    notifier = DigestNotifier()
    await check(cfg, db, local(2026, 12, 14, 7, 0), notifier)
    result = await check(cfg, db, local(2026, 12, 14, 8, 5), notifier)
    assert result.profile_results[0].scored
    (text,) = notifier.digests
    assert text.endswith("Best Value Laptop\nNothing listed fits this profile right now.")


@pytest.mark.asyncio
async def test_real_service_logs_the_digest_and_writes_no_history(base_config_dict, db, caplog):
    from src.services.notification_service import NotificationService

    cfg = digest_cfg(base_config_dict)
    await check(cfg, db, local(2026, 12, 14, 7, 0), NotificationService(cfg, db))
    alerts = {lid: len(db.notification_history(lid)) for lid in ("L1", "L2")}
    with caplog.at_level(logging.INFO, logger="olx_tracker.notifier"):
        result = await check(cfg, db, local(2026, 12, 14, 8, 5), NotificationService(cfg, db))
    assert result.digest_sent
    assert "deal digest:\nDaily digest: best laptop deals still listed" in caplog.text
    assert {lid: len(db.notification_history(lid)) for lid in ("L1", "L2")} == alerts


@pytest.mark.asyncio
async def test_service_reports_each_channel(base_config_dict, db, monkeypatch):
    import httpx

    from src.services.notification_service import NotificationService

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    sent: list[dict] = []

    def telegram(request: httpx.Request) -> httpx.Response:
        sent.append(__import__("json").loads(request.content))
        return httpx.Response(500)

    cfg = digest_cfg(base_config_dict)
    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
        service = NotificationService(cfg, db, channels=["console", "telegram"], http_client=client)
        assert await service.send_digest("hello") == {"console": True, "telegram": False}
    assert sent == [{"chat_id": "42", "text": "hello"}]
