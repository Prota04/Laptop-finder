"""Module 10B — offline smoke tests for the FastAPI dashboard (PRD §14).

All requests go through ``httpx.AsyncClient`` + ``ASGITransport`` directly into
the ASGI app — zero network, zero real files outside ``tmp_path``. The storage
is a temporary SQLite database seeded with one scored active listing, one
inactive listing and one run log.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from src.config import AppConfig, SearchProfile
from src.models.domain import (
    CpuSpecs,
    FilterOutcome,
    GpuSpecs,
    Listing,
    ParsedSpecs,
    RunLogEntry,
    ScoreResult,
)
from src.storage.database import Storage
from src.web.app import create_app

PROFILE = "Test Profile"
TITLE = "Lenovo ThinkPad T480 i5-8350U 16GB 512GB SSD"


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "web_test.db")
    yield st
    st.close()


@pytest.fixture()
def config():
    return AppConfig(
        profiles=[
            SearchProfile(name=PROFILE, active=True, weights={"price_value": 100}),
            SearchProfile(name="Gaming", active=False, weights={"nanoreview_gpu_score": 100}),
        ],
        scoring={"default_profile": PROFILE},
    )


def _seed(storage: Storage) -> None:
    now = datetime.now(timezone.utc)
    active = Listing(
        listing_id="L1",
        source="olx_ba",
        title=TITLE,
        url="https://www.olx.ba/detail/1",
        location="Sarajevo",
        price=900.0,
        currency="BAM",
        condition="used",
        parsed_specs=ParsedSpecs(
            cpu=CpuSpecs(model="i5-8350U", normalized_name="Intel Core i5-8350U"),
            gpu=GpuSpecs(gpu_type="integrated"),
            ram_gb=16,
            storage_gb=512,
            storage_type="SSD",
        ),
        posted_at=now - timedelta(hours=2),
        first_seen_at=now - timedelta(hours=2),
        last_seen_at=now,
        confidence=0.9,
    )
    stale = Listing(
        listing_id="L2",
        source="olx_ba",
        title="Sold Dell Latitude",
        price=500.0,
        currency="BAM",
        posted_at=now - timedelta(days=5),
        first_seen_at=now - timedelta(days=5),
        last_seen_at=now - timedelta(days=1),
    )
    storage.upsert_listing(active)
    storage.upsert_listing(stale)
    # L2 disappears from the next fetch -> marked inactive (sold/removed).
    storage.mark_missing_inactive([("olx_ba", "L1")], source="olx_ba")

    storage.save_score(
        ScoreResult(
            listing_id="L1",
            profile_name=PROFILE,
            final_score=82.5,
            filter_outcome=FilterOutcome(profile_name=PROFILE, passed=True),
            nanoreview_cpu_score=55.0,
            nanoreview_gpu_score=None,
            hardware_data_source="offline_table",
            explanation="Great value for money; strong CPU.",
            scored_at=now,
        ),
        source="olx_ba",
    )

    storage.log_run(
        RunLogEntry(
            started_at=now - timedelta(minutes=30),
            finished_at=now - timedelta(minutes=29),
            status="success",
            listings_fetched=12,
            listings_new=1,
            price_changes=2,
            deals_above_threshold=1,
            notifications_sent=1,
        )
    )


@pytest.fixture()
def app(storage, config):
    _seed(storage)
    return create_app(storage=storage, config=config)


@pytest_asyncio.fixture()
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://dashboard.test") as c:
        yield c


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_dashboard_home(client):
    r = await client.get("/")
    assert r.status_code == 200
    assert "Dashboard" in r.text
    assert TITLE in r.text  # top-deals preview shows the seeded deal


@pytest.mark.asyncio
async def test_deals_lists_seeded_deal(client):
    r = await client.get("/deals")
    assert r.status_code == 200
    assert TITLE in r.text
    assert "No deals found" not in r.text


@pytest.mark.asyncio
async def test_deals_min_score_above_everything_is_empty(client):
    r = await client.get("/deals", params={"min_score": 999})
    assert r.status_code == 200
    assert TITLE not in r.text
    assert "No deals found" in r.text


@pytest.mark.asyncio
async def test_deal_detail_existing(client):
    r = await client.get("/deals/olx_ba/L1")
    assert r.status_code == 200
    assert TITLE in r.text
    assert "i5-8350U" in r.text
    assert "82.5" in r.text
    assert "Great value" in r.text  # recommendation reasons / explanation


@pytest.mark.asyncio
async def test_deal_detail_missing_returns_404(client):
    r = await client.get("/deals/olx_ba/NONEXISTENT")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_profiles_page(client):
    r = await client.get("/profiles")
    assert r.status_code == 200
    assert PROFILE in r.text


@pytest.mark.asyncio
async def test_logs_page(client):
    r = await client.get("/logs")
    assert r.status_code == 200
    assert "success" in r.text


@pytest.mark.asyncio
async def test_settings_masks_secrets(monkeypatch, storage, config):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:SECRET-TOKEN-VALUE")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "987654321")
    app = create_app(storage=storage, config=config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        r = await c.get("/settings")
    assert r.status_code == 200
    assert "masked" in r.text.lower()
    assert "123456:SECRET-TOKEN-VALUE" not in r.text
    assert "987654321" not in r.text


@pytest.mark.asyncio
async def test_deals_combined_profile_and_min_score_filter(client):
    """Regression guard for the 10A combined-filter bug (profile scoping of
    the latest-score sub-select). Seeded score 82.5 > 50 must be visible."""
    r = await client.get("/deals", params={"profile_name": PROFILE, "min_score": 50})
    assert r.status_code == 200
    assert TITLE in r.text
    assert "No deals found" not in r.text


@pytest.mark.asyncio
async def test_deals_combined_filter_wrong_profile_excludes(tmp_path):
    """A profile that has no scores must never show the deal."""
    st = Storage(tmp_path / "empty2.db")
    try:
        _seed(st)
        app = create_app(storage=st, config=None)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
            r = await c.get("/deals", params={"profile_name": "Ghost Profile", "min_score": 50})
        assert r.status_code == 200
        assert TITLE not in r.text
        assert "No deals found" in r.text
    finally:
        st.close()


@pytest.mark.asyncio
async def test_empty_database_renders_cleanly(tmp_path):
    st = Storage(tmp_path / "empty.db")
    try:
        app = create_app(storage=st, config=None)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
            for path, needle in [
                ("/", "Dashboard"),
                ("/deals", "No deals found"),
                ("/profiles", "No profiles configured"),
                ("/logs", "No run logs yet"),
                ("/settings", "Settings"),
            ]:
                r = await c.get(path)
                assert r.status_code == 200, path
                assert needle in r.text, path
    finally:
        st.close()
