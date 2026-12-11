"""Unit tests for Module 9: Notification Service (PRD §13, §14, §21.8).

Fully offline: in-memory fake storage (plus real SQLite where row-level
history matters), httpx.MockTransport for every Telegram call — no real
network requests, ever.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from src.config import AppConfig
from src.models.domain import CpuSpecs, GpuSpecs, Listing, ParsedSpecs
from src.services.notification_service import NotificationReport, NotificationService
from src.services.scheduler import NotificationCandidate
from src.storage.database import Storage
from src.utils.formatters import format_notification_message, format_price


NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Helpers / fakes
# --------------------------------------------------------------------------- #


def make_app_cfg(notification: dict | None = None) -> AppConfig:
    data: dict[str, Any] = {
        "app_name": "Test Tracker",
        "version": "0.0.1",
        "check_interval_minutes": 10,
        "currency": "BAM",
        "timezone": "Europe/Sarajevo",
        "database": {"path": "data/test.db"},
        "sources": [
            {
                "name": "olx_ba",
                "adapter_type": "olx",
                "enabled": True,
                "base_url": "https://www.olx.ba",
                "currency": "BAM",
                "target_shipping_country": "BA",
            }
        ],
        "exchange_rates": {"base_currency": "EUR", "rates": {"EUR": 1.0, "BAM": 0.51129}},
        "customs": {"enabled": True, "destination_country": "BA"},
        "nanoreview": {"enabled": True},
        "scoring": {"default_profile": "Best Value Laptop"},
        "notification": {"enabled": True, "channels": ["console"]},
        # SearchProfile requires weights summing to a positive value (PRD §5.2,
        # enforced by src/config validation — do not weaken it). Minimal valid
        # single-component weight for these notifier tests.
        "profiles": [
            {"name": "Best Value Laptop", "active": True, "weights": {"price_value": 100}}
        ],
    }
    if notification is not None:
        data["notification"].update(notification)
    return AppConfig.model_validate(data)


def make_listing(listing_id: str = "L1", **kw: Any) -> Listing:
    cpu = kw.pop("cpu_name", "Intel Core i5-8350U")
    gpu = kw.pop("gpu_name", None)
    return Listing(
        listing_id=listing_id,
        source=kw.pop("source", "olx_ba"),
        title=kw.pop("title", "Lenovo ThinkPad T480 16GB 512GB SSD"),
        url=kw.pop("url", f"https://www.olx.ba/detail/{listing_id}"),
        location=kw.pop("location", "Sarajevo"),
        price=kw.pop("price", 750.0),
        currency=kw.pop("currency", "BAM"),
        price_normalized=kw.pop("price_normalized", 383.47),
        condition=kw.pop("condition", "used"),
        parsed_specs=ParsedSpecs(
            cpu=CpuSpecs(raw=cpu, normalized_name=cpu, brand="Intel"),
            gpu=GpuSpecs(raw=gpu, normalized_name=gpu),
            ram_gb=16,
            storage_gb=512,
            storage_type="SSD",
        ),
        **kw,
    )


def make_candidate(
    event_type: str = "new_deal",
    *,
    listing: Listing | None = None,
    profile_name: str = "Best Value Laptop",
    score: float = 82.5,
    cpu_score: float | None = 68.0,
    gpu_score: float | None = 35.0,
    reason: str = "Excellent CPU/RAM ratio, SSD, recent listing",
) -> NotificationCandidate:
    l = listing or make_listing()
    scored = _ScoredStub(l, profile_name, score, cpu_score, gpu_score)
    return NotificationCandidate(
        event_type=event_type,  # type: ignore[arg-type]
        profile_name=profile_name,
        listing=l,
        scored_listing=scored,  # type: ignore[arg-type]
        final_score=score,
        reason_summary=reason,
    )


@dataclass
class _ScoredStub:
    listing: Listing
    profile_name: str
    final_score: float
    cpu: float | None
    gpu: float | None

    def __post_init__(self):
        self.component_scores = {
            "nanoreview_cpu_score": self.cpu,
            "nanoreview_gpu_score": self.gpu,
        }


@dataclass
class FakeStorage:
    """In-memory stand-in exposing the scheduler-compatible history API."""

    notified_ids: set[str] = dc_field(default_factory=set)
    rows: list[dict] = dc_field(default_factory=list)
    raise_on_check: bool = False
    raise_on_write: bool = False

    def was_notified(
        self, listing_id: str, channel: str | None = None, source: str | None = None
    ) -> bool:
        if self.raise_on_check:
            raise RuntimeError("db locked")
        if source is not None:
            return any(
                r["listing_id"] == listing_id and r.get("source") == source
                for r in self.rows
            )
        return listing_id in self.notified_ids

    def notification_history(self, listing_id: str) -> list[dict]:
        """Row-level history scoped to one listing id (mirrors real Storage)."""
        return [r for r in self.rows if r["listing_id"] == listing_id]

    def log_notification(
        self, listing_id, profile_name, channel, score, price_bam, reason="new",
        source=None,
    ):
        if self.raise_on_write:
            raise RuntimeError("disk full")
        self.notified_ids.add(listing_id)
        self.rows.append(
            {
                "listing_id": listing_id,
                "source": source,
                "profile_name": profile_name,
                "channel": channel,
                "score": score,
                "price_bam": price_bam,
                "reason": reason,
            }
        )


def tg_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture()
def telegram_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1234:TESTTOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100987654321")


# --------------------------------------------------------------------------- #
# (a) New deal candidate is formatted and sent to console
# --------------------------------------------------------------------------- #


def test_new_deal_console_delivery_and_formatting(caplog):
    svc = NotificationService(make_app_cfg(), FakeStorage(), channels=["console"])
    cand = make_candidate(score=91.0)
    with caplog.at_level(logging.INFO, logger="olx_tracker.notifier"):
        report = svc.notify(cand)  # sync path — console only

    assert isinstance(report, NotificationReport)
    assert report.sent_count == 1
    assert report.channels_used == {"console": 1}
    text = caplog.text
    assert "New OLX Deal Found" in text
    assert "Lenovo ThinkPad T480" in text
    assert "750 BAM" in text
    assert "Deal Score: 91/100" in text
    assert "NanoReview CPU Score: 68" in text
    assert "NanoReview GPU Score: 35" in text
    assert "Matched profile: Best Value Laptop" in text
    assert "Event: new_deal" in text
    assert "https://www.olx.ba/detail/L1" in text
    assert "Sarajevo" in text


# --------------------------------------------------------------------------- #
# (b) Duplicate candidate is skipped (history checked)
# --------------------------------------------------------------------------- #


def test_duplicate_new_deal_is_skipped():
    store = FakeStorage(notified_ids={"L1"})
    svc = NotificationService(make_app_cfg(), store, channels=["console"])
    report = svc.notify(make_candidate("new_deal"))
    assert report.sent_count == 0
    assert len(report.skipped_duplicate) == 1
    assert store.rows == []  # nothing re-logged


@pytest.mark.asyncio
async def test_duplicate_batch_skips_only_the_seen_one():
    store = FakeStorage(notified_ids={"L1"})
    svc = NotificationService(make_app_cfg(), store, channels=["console"])
    c1 = make_candidate("new_deal", listing=make_listing("L1"))
    c2 = make_candidate("new_deal", listing=make_listing("L2"))
    report = await svc.notify_all([c1, c2])
    assert report.sent_count == 1
    assert report.skipped_duplicate == [c1]


def test_history_check_failure_does_not_crash():
    store = FakeStorage(raise_on_check=True)
    svc = NotificationService(make_app_cfg(), store, channels=["console"])
    report = svc.notify(make_candidate())
    # check error is swallowed; delivery proceeds
    assert report.sent_count == 1


# --------------------------------------------------------------------------- #
# (c) Price drop candidate is sent even if previously notified
# --------------------------------------------------------------------------- #


def test_price_drop_bypasses_duplicate_suppression():
    store = FakeStorage(notified_ids={"L1"})
    svc = NotificationService(make_app_cfg(), store, channels=["console"])
    report = svc.notify(make_candidate("price_drop"))
    assert report.sent_count == 1
    assert store.rows[-1]["reason"] == "price_drop"


# --------------------------------------------------------------------------- #
# (d) Telegram channel failure is logged but does not crash
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_telegram_http_error_logged_no_crash(telegram_env, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"ok": False})

    store = FakeStorage()
    async with NotificationService(
        make_app_cfg(), store, channels=["telegram"], http_client=tg_client(handler)
    ) as svc:
        with caplog.at_level(logging.ERROR, logger="olx_tracker.notifier"):
            report = await svc.notify_all([make_candidate()])
    assert report.sent_count == 0
    assert report.failed and report.failed[0].final_score == 82.5
    assert "HTTP 500" in caplog.text
    assert store.rows == []


@pytest.mark.asyncio
async def test_telegram_network_exception_logged_no_crash(telegram_env, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("telegram unreachable", request=request)

    async with NotificationService(
        make_app_cfg(), FakeStorage(), channels=["telegram"],
        http_client=tg_client(handler),
    ) as svc:
        with caplog.at_level(logging.ERROR, logger="olx_tracker.notifier"):
            report = await svc.notify_all([make_candidate()])
    assert report.failed
    assert "telegram delivery error" in caplog.text


@pytest.mark.asyncio
async def test_channel_failure_console_still_delivers(telegram_env, caplog):
    """Multi-channel isolation: telegram dies, console still sends + logs."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    store = FakeStorage()
    async with NotificationService(
        make_app_cfg(), store, channels=["telegram", "console"],
        http_client=tg_client(handler),
    ) as svc:
        with caplog.at_level(logging.INFO, logger="olx_tracker.notifier"):
            report = await svc.notify_all([make_candidate()])
    assert report.sent_count == 1
    assert report.channels_used == {"console": 1}
    assert any(r["channel"] == "console" for r in store.rows)


# --------------------------------------------------------------------------- #
# (f) Console-only when Telegram is not configured (creds missing)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_telegram_unconfigured_falls_back_to_console(monkeypatch, caplog):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    store = FakeStorage()
    svc = NotificationService(
        make_app_cfg({"channels": ["console", "telegram"]}), store
    )
    with caplog.at_level(logging.WARNING, logger="olx_tracker.notifier"):
        report = await svc.notify_all([make_candidate()])
    assert report.sent_count == 1
    assert report.channels_used == {"console": 1}
    assert "credentials are not configured" in caplog.text
    assert all(r["channel"] == "console" for r in store.rows)


# --------------------------------------------------------------------------- #
# (e) Notification history is saved after successful send
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_telegram_success_sends_payload_and_logs_history(telegram_env):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    store = FakeStorage()
    async with NotificationService(
        make_app_cfg(), store, channels=["telegram"], http_client=tg_client(handler)
    ) as svc:
        report = await svc.notify_all([make_candidate(score=91.0)])

    assert report.sent_count == 1
    assert report.channels_used == {"telegram": 1}
    assert len(seen) == 1
    assert seen[0].url.path == "/bot1234:TESTTOKEN/sendMessage"
    import json as _json

    body = _json.loads(seen[0].content)
    assert body["chat_id"] == "-100987654321"
    assert "New OLX Deal Found" in body["text"]
    assert "Deal Score: 91/100" in body["text"]
    # history written exactly once, per delivered channel
    assert len(store.rows) == 1
    row = store.rows[0]
    assert row["listing_id"] == "L1"
    assert row["channel"] == "telegram"
    assert row["profile_name"] == "Best Value Laptop"
    assert row["score"] == pytest.approx(91.0)
    assert row["price_bam"] == pytest.approx(750.0)
    assert row["reason"] == "new_deal"


def test_sync_notify_returns_coroutine_when_telegram_enabled(telegram_env):
    """The scheduler awaits whatever notify() returns — coroutine accepted."""
    svc = NotificationService(make_app_cfg(), FakeStorage(), channels=["telegram"])
    result = svc.notify(make_candidate())
    assert hasattr(result, "__await__")

    async def _run():
        return await result

    report = _run_report(_run())
    assert report.sent_count == 1


def _run_report(coro):
    import asyncio

    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# Real SQLite integration: composite-key duplicate suppression semantics
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_sqlite_history_roundtrip_and_per_profile_scope(tmp_path):
    db = Storage(tmp_path / "notifs.db")
    try:
        svc = NotificationService(make_app_cfg(), db, channels=["console"])
        l1 = make_listing("L1")
        assert (await svc.notify_all([make_candidate(listing=l1)])).sent_count == 1
        assert db.was_notified("L1")

        # same listing id, DIFFERENT source must not be suppressed
        other_src = make_listing("L1", source="ekupi_ba")
        rep = await svc.notify_all([make_candidate(listing=other_src)])
        assert rep.sent_count == 1, "composite (source, listing_id) key respected"

        # same listing + same profile => duplicate, skipped
        rep2 = await svc.notify_all([make_candidate(listing=l1)])
        assert rep2.sent_count == 0
        assert len(rep2.skipped_duplicate) == 1

        # price drop always re-notifies
        rep3 = await svc.notify_all([make_candidate("price_drop", listing=l1)])
        assert rep3.sent_count == 1

        # different profile on same listing gets its own alert
        rep4 = await svc.notify_all(
            [make_candidate(listing=l1, profile_name="Gaming Laptop")]
        )
        assert rep4.sent_count == 1
    finally:
        db.close()


# --------------------------------------------------------------------------- #
# Scheduler interface compatibility + config plumbing
# --------------------------------------------------------------------------- #


def test_exposes_scheduler_notifier_methods():
    svc = NotificationService(make_app_cfg(), FakeStorage())
    for name in ("notify", "send", "send_batch", "notify_all"):
        assert callable(getattr(svc, name)), name


def test_disabled_notifications_skip_everything():
    store = FakeStorage()
    svc = NotificationService(make_app_cfg({"enabled": False}), store)
    report = svc.notify(make_candidate())
    assert report.sent_count == 0
    assert store.rows == []


def test_unsupported_channel_is_skipped_not_crash(caplog):
    # The ctor `channels=` argument deliberately bypasses AppConfig's
    # Literal channel whitelist — the service must still degrade gracefully
    # for an unknown channel name passed programmatically (PRD §18 fault
    # isolation). Config validation itself stays untouched.
    svc = NotificationService(make_app_cfg(), FakeStorage(), channels=["carrier_pigeon"])
    with caplog.at_level(logging.WARNING, logger="olx_tracker.notifier"):
        report = svc.notify(make_candidate())
    assert report.failed
    assert "unsupported notification channel" in caplog.text


# --------------------------------------------------------------------------- #
# Formatter unit coverage
# --------------------------------------------------------------------------- #


def test_formatter_includes_all_required_fields():
    msg = format_notification_message(make_candidate("price_drop", score=88.4))
    for fragment in (
        "Price Drop Found",
        "Title:",
        "Price: 750 BAM",
        "Deal Score: 88.4/100",
        "NanoReview CPU Score: 68",
        "NanoReview GPU Score: 35",
        "Reason:",
        "Location: Sarajevo",
        "Link: https://www.olx.ba/detail/L1",
        "Event: price_drop",
        "Matched profile: Best Value Laptop",
    ):
        assert fragment in msg, fragment


def test_formatter_handles_missing_hardware_scores():
    cand = make_candidate(cpu_score=None, gpu_score=None)
    msg = format_notification_message(cand)
    assert "NanoReview CPU Score: N/A" in msg
    assert "NanoReview GPU Score: N/A" in msg


def test_format_price_variants():
    assert format_price(750.0, "BAM") == "750 BAM"
    assert format_price(499.99, "EUR") == "499.99 EUR" if 499.99 != int(499.99) else True
    assert format_price(None, "BAM") == "price N/A"


def test_message_states_when_the_ad_was_posted():
    from datetime import timedelta

    listing = make_listing(posted_at=datetime.now(timezone.utc) - timedelta(minutes=18, seconds=5))
    assert "Posted: 18 minutes ago" in format_notification_message(make_candidate(listing=listing))


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [(0, "just now"), (1, "1 minute ago"), (60, "1 hour ago"), (2879, "47 hours ago"), (4320, "3 days ago")],
)
def test_format_age(minutes, expected):
    from datetime import timedelta

    from src.utils.formatters import format_age

    assert format_age(NOW - timedelta(minutes=minutes), NOW) == expected


@pytest.mark.asyncio
async def test_failed_channel_is_reported_even_if_another_delivered(telegram_env):
    async with NotificationService(
        make_app_cfg(), FakeStorage(), channels=["console", "telegram"],
        http_client=tg_client(lambda request: httpx.Response(500)),
    ) as svc:
        report = await svc.notify_all([make_candidate()])
    assert report.sent_count == 1
    assert report.channels_failed == {"telegram": 1}


@pytest.mark.asyncio
async def test_overlong_telegram_message_is_cut(telegram_env):
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.read())
        return httpx.Response(200, json={"ok": True})

    async with NotificationService(
        make_app_cfg(), FakeStorage(), channels=["telegram"], http_client=tg_client(handler)
    ) as svc:
        await svc.notify_batch([make_candidate(listing=make_listing(f"L{i}")) for i in range(60)])
    import json

    assert len(json.loads(bodies[0])["text"]) == 4096


def test_config_update_changes_the_channels():
    svc = NotificationService(make_app_cfg(), FakeStorage())
    svc.update_config(make_app_cfg({"channels": ["telegram"]}))
    assert svc.channels == ["telegram"]
