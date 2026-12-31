"""Module 10B — offline smoke tests for the FastAPI dashboard (PRD §14).

All requests go through ``httpx.AsyncClient`` + ``ASGITransport`` directly into
the ASGI app — zero network, zero real files outside ``tmp_path``. The storage
is a temporary SQLite database seeded with one scored active listing, one
inactive listing and one run log.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from src.config import AppConfig, SearchProfile, load_config
from src.models.domain import (
    CatalogCheck,
    CpuSpecs,
    FilterOutcome,
    GpuSpecs,
    Listing,
    ParsedSpecs,
    RunLogEntry,
    ScoreResult,
)
from src.services.scheduler import RunResult
from src.storage.database import Storage
from src.web.app import create_app
from src.web.presenters import scans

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
            SearchProfile(name="Gaming", active=False, weights={"gpu_score": 100}),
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
            cpu_score=55.0,
            gpu_score=None,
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


def scan_position(next_page, started, scanned=None, **kwargs):
    return {"next_page": next_page, "started_at": started, "scanned_at": scanned,
            "price_min": None, "price_max": None, "places": False, **kwargs}


@pytest.mark.asyncio
async def test_logs_page_shows_where_the_scans_are(app, client, storage, base_config_dict):
    app.state.config = AppConfig.model_validate(base_config_dict)
    source = app.state.config.enabled_sources[0]
    r = await client.get("/logs")
    assert f"Scan of older pages: {source.name}" in r.text and "Not noted yet" in r.text

    storage.set_meta(f"fetch_resume:{source.name}", json.dumps({"searches": {
        "dear": scan_position(8, "2026-12-17T17:02:00+00:00", "2026-12-17T18:20:00+00:00",
                              price_min=1500, price_max=2500, places=True, pages=36),
        "cheap": scan_position(2, None, price_max=400),
    }}))
    text = " ".join((await client.get("/logs")).text.split())
    rows = text[text.index("Scan of older pages"):].split("<tr>")[2:]
    assert "Up to 400 KM" in rows[0] and "Not known yet" in rows[0]
    for shown in ("1,500–2,500 KM", "your places only", "of about 36", "2026-12-17 18:02", "2026-12-17 19:20"):
        assert shown in rows[1], shown
    assert "The searches take turns" in text


@pytest.mark.asyncio
async def test_logs_page_says_when_the_scan_is_off(app, client, base_config_dict):
    base_config_dict["sources"][0]["older_pages_per_run"] = 0
    app.state.config = AppConfig.model_validate(base_config_dict)
    assert "Off: checks read only the newest pages." in (await client.get("/logs")).text


@pytest.mark.parametrize("saved", ["not json", "[]", '{"searches": [1]}', '{"search": "x", "next_page": 4}'])
def test_unreadable_scan_positions_are_left_out(storage, base_config_dict, saved):
    config = AppConfig.model_validate(base_config_dict)
    storage.set_meta(f"fetch_resume:{config.enabled_sources[0].name}", saved)
    assert [s["searches"] for s in scans(storage, config)] == [[] for _ in config.enabled_sources]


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


# --------------------------------------------------------------------------- #
# Module 11 — Settings & Profile Editor Tests
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_settings_profiles_page(client):
    r = await client.get("/settings/profiles")
    assert r.status_code == 200
    assert "Search Profiles" in r.text
    assert PROFILE in r.text


@pytest.mark.asyncio
async def test_settings_general_page(client):
    r = await client.get("/settings/general")
    assert r.status_code == 200
    assert "General Settings" in r.text
    assert "Check Interval" in r.text


@pytest.mark.asyncio
async def test_the_overview_lists_the_alerts_of_the_week(app, client, storage):
    for channel in ("console", "desktop"):  # one alert, told twice
        storage.log_notification("L1", PROFILE, channel, 82.5, 950.0, reason="new_deal", source="olx_ba")
    storage.log_notification("L2", "Gaming", "console", 71.0, 500.0, reason="price_drop", source="olx_ba")
    storage._require_conn().execute(  # one too old to list
        "INSERT INTO notifications (listing_id, source, profile_name, channel, score, price_bam, sent_at, reason) "
        "VALUES ('L1', 'olx_ba', 'Gaming', 'console', 99, 1000, '2025-01-01T00:00:00+00:00', 'new_deal')"
    )
    soup = _soup((await client.get("/")).text)
    rows = [" ".join(r.text.split()) for r in soup.select('section[aria-labelledby="alerts-h"] tbody tr')]
    assert len(rows) == 2 and soup.select_one('a[href="#alerts-h"]').text == "2"
    sold, active = sorted(rows, key=lambda text: TITLE in text)
    assert "71.0 Sold Dell Latitude Price drop No longer listed Gaming 500 BAM" in sold
    assert f"82.5 {TITLE} {PROFILE} 950 BAM now 900 BAM" in active


@pytest.mark.asyncio
async def test_popups_on_the_desktop_can_be_turned_on(storage, base_config_dict, write_config):
    app = create_app(storage=storage, config=AppConfig.model_validate(base_config_dict),
                     config_path=write_config(base_config_dict))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        for choice, channels in (("on", ["console", "desktop"]), ("on", ["console", "desktop"]), ("off", ["console"])):
            r = await c.post("/settings/general", data={"desktop_alerts": choice}, follow_redirects=False)
            assert r.status_code == 303
            assert app.state.config.notification.channels == channels
            page = _soup((await c.get("/settings/general")).text)
            assert page.select_one('select[name="desktop_alerts"] option[selected]')["value"] == choice


@pytest.mark.asyncio
async def test_settings_profile_new_page(client):
    r = await client.get("/settings/profiles/new")
    assert r.status_code == 200
    assert "Create New Profile" in r.text


@pytest.mark.asyncio
async def test_screen_and_battery_can_be_weighed(tmp_path, storage, base_config_dict, write_config):
    cfg_file = write_config(base_config_dict)
    app = create_app(storage=storage, config=AppConfig.model_validate(base_config_dict), config_path=cfg_file)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        page = (await c.get("/settings/profiles/new")).text
        assert 'name="weight_screen"' in page and 'name="weight_battery"' in page
        r = await c.post("/settings/profiles/save", data={
            "name": "Travel", "active": "on", "is_new": "true", "price_min": "500", "price_max": "1500",
            "weight_price_value": "60", "weight_screen": "20", "weight_battery": "20",
        }, follow_redirects=False)
        assert r.status_code == 303
        weights = app.state.config.get_profile("Travel").weights
        assert (weights["screen"], weights["battery"]) == pytest.approx((20.0, 20.0))


@pytest.mark.asyncio
async def test_settings_profile_edit_page(client):
    r = await client.get(f"/settings/profiles/{PROFILE}/edit")
    assert r.status_code == 200
    assert "Edit Profile" in r.text
    assert PROFILE in r.text


@pytest.mark.asyncio
async def test_settings_profile_save_and_reload(tmp_path, storage, base_config_dict, write_config):
    cfg_file = write_config(base_config_dict)
    cfg = AppConfig.model_validate(base_config_dict)
    app = create_app(storage=storage, config=cfg, config_path=cfg_file)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        # Create a new profile
        form_data = {
            "name": "Workstation",
            "active": "on",
            "is_new": "true",
            "price_min": "500",
            "price_max": "1500",
            "ram_min_gb": "32",
            "storage_min_gb": "1000",
            "storage_type_required": "SSD",
            "weight_price_value": "40",
            "weight_cpu_score": "60",
        }
        r = await c.post("/settings/profiles/save", data=form_data, follow_redirects=False)
        assert r.status_code == 303
        assert "/settings/profiles" in r.headers["location"]

        # Verify config hot-reloaded in app
        assert app.state.config.get_profile("Workstation") is not None
        p = app.state.config.get_profile("Workstation")
        assert p.filters.ram_min_gb == 32
        assert p.filters.storage_min_gb == 1000


@pytest.mark.asyncio
async def test_settings_profile_validation_error_renders_form(client):
    # Inverted prices: price_min > price_max should fail validation
    form_data = {
        "name": "InvalidProfile",
        "active": "on",
        "is_new": "true",
        "price_min": "1500",
        "price_max": "500",
        "weight_price_value": "100",
    }
    r = await client.post("/settings/profiles/save", data=form_data)
    assert r.status_code == 422
    assert "Validation errors" in r.text


@pytest.mark.asyncio
async def test_settings_profile_delete(tmp_path, storage, base_config_dict, write_config):
    # Add a second profile so deleting one doesn't break scoring.default_profile
    base_config_dict["profiles"].append({
        "name": "SecondProfile",
        "active": False,
        "weights": {"price_value": 100},
    })
    cfg_file = write_config(base_config_dict)
    cfg = AppConfig.model_validate(base_config_dict)
    app = create_app(storage=storage, config=cfg, config_path=cfg_file)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        r = await c.post("/settings/profiles/SecondProfile/delete", follow_redirects=False)
        assert r.status_code == 303
        assert app.state.config.get_profile("SecondProfile") is None


@pytest.mark.asyncio
async def test_settings_general_save(tmp_path, storage, base_config_dict, write_config):
    cfg_file = write_config(base_config_dict)
    cfg = AppConfig.model_validate(base_config_dict)
    app = create_app(storage=storage, config=cfg, config_path=cfg_file)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        form_data = {
            "check_interval_minutes": "25",
            "minimum_score": "80",
            "max_notifications_per_run": "10",
            "min_price_drop_percent": "7.5",
            "cooldown_hours": "12",
        }
        r = await c.post("/settings/general", data=form_data, follow_redirects=False)
        assert r.status_code == 303
        assert app.state.config.check_interval_minutes == 25
        assert app.state.config.notification.minimum_score == 80.0
        assert app.state.config.notification.alert_best_percent == 5.0  # not in the form sent: kept
        for sent, kept in (("8", 8.0), ("", 0.0)):
            form_data["alert_best_percent"] = sent
            r = await c.post("/settings/general", data=form_data, follow_redirects=False)
            assert r.status_code == 303
            assert app.state.config.notification.alert_best_percent == kept
        assert "Announce the Best" in (await c.get("/settings/general")).text


# --------------------------------------------------------------------------- #
# On-demand Check Tests (/pipeline/run)
# --------------------------------------------------------------------------- #


class _FakeScheduler:
    def __init__(self, status="success"):
        self.status = status
        self.called = False
        self._run_lock = asyncio.Lock()
        self.active_run_id = None

    async def run_once(self):
        self.called = True
        if self.status == "skipped":
            return RunResult(
                run_id="run_skip",
                started_at=datetime.now(timezone.utc),
                finished_at=datetime.now(timezone.utc),
                status="skipped",
                errors=["Another run active"],
            )
        return RunResult(
            run_id="run_ok",
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            status=self.status,
            raw_listings_fetched=10,
            parsed_listings=10,
            new_listings=2,
            price_drops=1,
            notifications_sent=1,
        )


@pytest.mark.asyncio
async def test_pipeline_run_success(storage, config):
    fake_sched = _FakeScheduler(status="success")
    app = create_app(storage=storage, config=config, scheduler=fake_sched)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        r = await c.post(
            "/pipeline/run",
            headers={"referer": "http://x/deals?ram=le8&flash=old&ram=12-16"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        # Straight back to the page, which shows the progress; no stale message,
        # and repeated filters are all kept.
        assert r.headers["location"] == "/deals?ram=le8&ram=12-16"
        await app.state.check_task
        assert fake_sched.called is True


@pytest.mark.asyncio
async def test_pipeline_run_skipped_when_busy(storage, config):
    fake_sched = _FakeScheduler()
    app = create_app(storage=storage, config=config, scheduler=fake_sched)

    async with fake_sched._run_lock:  # a check is running
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
            r = await c.post("/pipeline/run", headers={"referer": "http://x/"}, follow_redirects=False)
    assert r.status_code == 303
    assert "error=" in r.headers["location"] and "already+running" in r.headers["location"]
    assert fake_sched.called is False


@pytest.mark.asyncio
async def test_pipeline_status(storage, config):
    fake_sched = _FakeScheduler()
    app = create_app(storage=storage, config=config, scheduler=fake_sched)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        r = await c.get("/pipeline/status")
        assert r.status_code == 200
        data = r.json()
        assert data["is_running"] is False
        assert data["running"] is False and data["progress"] is None and data["last"] is None
        assert r.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_run_check_button_in_pages(client):
    for path in ["/", "/deals", "/profiles", "/logs", "/settings"]:
        r = await client.get(path)
        assert r.status_code == 200
        assert "/pipeline/run" in r.text
        assert "Run Check" in r.text


# --------------------------------------------------------------------------- #
# Regressions
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture()
async def editor(storage, base_config_dict, write_config):
    """(client, app, path of its config.json)"""
    base_config_dict["profiles"] = [
        {
            "name": "Best Value Laptop", "active": True, "weights": {"price_value": 100},
            "mode": "cheapest_acceptable", "notify_min_score": 66,
            "filters": {
                "excluded_keywords": ["zamjena"], "required_os": ["windows"],
                "seller_type_allowed": ["private"],
            },
        },
        {"name": "PC/Mac \'24", "active": False, "weights": {"price_value": 100}},
    ]
    path = write_config(base_config_dict)
    app = create_app(
        storage=storage, config=AppConfig.model_validate(base_config_dict), config_path=path
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        yield c, app, path


def _submitted(html: str) -> dict:
    """What a browser would send back when the form is saved unchanged."""
    from bs4 import BeautifulSoup

    form = BeautifulSoup(html, "html.parser").select_one("form.config-form")
    data: dict = {}
    for field in form.select("input[name], select[name]"):
        if field.name == "select":
            value = field.select_one("option[selected]")["value"]
        elif field.get("type") == "checkbox":
            if not field.has_attr("checked"):
                continue
            value = field.get("value", "on")
        else:
            value = field.get("value", "")
        data.setdefault(field["name"], []).append(value)
    return data


@pytest.mark.asyncio
async def test_saving_a_profile_unchanged_changes_nothing(editor):
    client, app, _ = editor
    before = app.state.config.get_profile("Best Value Laptop")
    page = await client.get("/settings/profiles/Best Value Laptop/edit")
    r = await client.post("/settings/profiles/save", data=_submitted(page.text))
    assert r.status_code == 303
    assert app.state.config.get_profile("Best Value Laptop") == before


@pytest.mark.asyncio
async def test_default_profile_can_be_renamed_and_deleted(editor):
    client, app, _ = editor
    page = await client.get("/settings/profiles/Best Value Laptop/edit")
    r = await client.post(
        "/settings/profiles/save", data=_submitted(page.text) | {"name": "Čitav & nov"}
    )
    assert r.status_code == 303
    assert app.state.config.scoring.default_profile == "Čitav & nov"
    shown = await client.get(r.headers["location"])
    assert "Profile &#39;Čitav &amp; nov&#39; saved" in shown.text

    await client.post("/settings/profiles/Čitav & nov/delete")
    assert [p.name for p in app.state.config.profiles] == ["PC/Mac '24"]
    assert app.state.config.scoring.default_profile == "PC/Mac '24"


@pytest.mark.asyncio
async def test_rename_cannot_take_another_profiles_name(editor):
    client, app, _ = editor
    page = await client.get("/settings/profiles/Best Value Laptop/edit")
    r = await client.post(
        "/settings/profiles/save", data=_submitted(page.text) | {"name": "PC/Mac '24"}
    )
    assert r.status_code == 422
    assert len(app.state.config.profiles) == 2


@pytest.mark.asyncio
async def test_profile_names_may_contain_anything(editor):
    client, app, _ = editor
    page = await client.get("/settings/profiles")
    assert "confirm('" not in page.text  # the quote must not end the script's string
    edit = await client.get("/settings/profiles/PC/Mac%20'24/edit")
    assert edit.status_code == 200
    await client.post("/settings/profiles/PC/Mac%20'24/delete")
    assert app.state.config.get_profile("PC/Mac '24") is None


@pytest.mark.asyncio
async def test_bad_number_keeps_what_was_typed(editor):
    client, _, _ = editor
    r = await client.post("/settings/profiles/save", data={
        "name": "New one", "is_new": "true", "ram_min_gb": "lots", "price_max": "1234",
        "condition_allowed": ["used"], "weight_price_value": "77",
    })
    assert r.status_code == 422
    assert "is not a whole number" in r.text
    values = _submitted(r.text)
    assert values["price_max"] == ["1234"]
    assert values["condition_allowed"] == ["used"]
    assert values["weight_price_value"] == ["77"]


# --- turning a profile on or off from its badge on /profiles ---------------- #


def _badge_form(html: str, profile: str):
    """The badge's form on /profiles for ``profile``: (action, fields, button)."""
    from bs4 import BeautifulSoup
    from urllib.parse import unquote

    for form in BeautifulSoup(html, "html.parser").select("form[action$='/active']"):
        if unquote(form["action"]) == f"/profiles/{profile}/active":
            fields = {i["name"]: i["value"] for i in form.select("input[name]")}
            return form["action"], fields, form.select_one("button")
    raise AssertionError(f"no badge form for {profile!r}")


@pytest.mark.asyncio
async def test_clicking_the_badge_turns_a_profile_on(editor):
    import json

    client, app, path = editor
    page = await client.get("/profiles")
    action, fields, button = _badge_form(page.text, "PC/Mac '24")
    assert button.get_text(strip=True) == "Inactive" and fields == {"active": "true"}

    r = await client.post(action, data=fields, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/profiles?flash=")
    assert app.state.config.get_profile("PC/Mac '24").active
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert [p["active"] for p in saved["profiles"]] == [True, True]

    shown = await client.get(r.headers["location"])
    assert "Turned &#39;PC/Mac &#39;24&#39; on. It is used from the next check." in shown.text
    _, fields, button = _badge_form(shown.text, "PC/Mac '24")
    assert button.get_text(strip=True) == "Active" and fields == {"active": "false"}


@pytest.mark.asyncio
async def test_turning_the_last_profile_off_says_nothing_is_scored(editor):
    client, app, _ = editor
    page = await client.get("/profiles")
    action, fields, _ = _badge_form(page.text, "Best Value Laptop")
    r = await client.post(action, data=fields, follow_redirects=True)
    assert not app.state.config.get_profile("Best Value Laptop").active
    assert "No profile is on now, so checks score nothing." in r.text
    # The rest of the profile is kept as it was.
    assert app.state.config.get_profile("Best Value Laptop").notify_min_score == 66


@pytest.mark.asyncio
async def test_a_repeated_click_changes_nothing(editor):
    client, app, path = editor
    before = path.read_text(encoding="utf-8")
    r = await client.post("/profiles/Best Value Laptop/active", data={"active": "true"},
                          follow_redirects=True)
    assert "is already on" in r.text
    assert path.read_text(encoding="utf-8") == before
    assert app.state.config.get_profile("Best Value Laptop").active


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "data", "message"),
    [
        ("/profiles/Nobody/active", {"active": "true"}, "Profile &#39;Nobody&#39; not found."),
        ("/profiles/Best Value Laptop/active", {"active": "maybe"}, "turn the profile on or off"),
        ("/profiles/Best Value Laptop/active", {}, "turn the profile on or off"),
    ],
)
async def test_a_bad_toggle_request_changes_nothing(editor, url, data, message):
    client, app, path = editor
    before = path.read_text(encoding="utf-8")
    r = await client.post(url, data=data, follow_redirects=True)
    assert "banner-err" in r.text and message in r.text
    assert path.read_text(encoding="utf-8") == before
    assert [p.active for p in app.state.config.profiles] == [True, False]


@pytest.mark.asyncio
async def test_a_toggled_profile_reaches_the_running_scheduler(editor):
    from src.services.scheduler import PipelineScheduler

    client, app, _ = editor
    app.state.scheduler = PipelineScheduler(app.state.config, app.state.storage)
    await client.post("/profiles/PC/Mac%20'24/active", data={"active": "true"})
    assert [p.name for p in app.state.scheduler.config.active_profiles] == [
        "Best Value Laptop", "PC/Mac '24"]


@pytest.mark.asyncio
async def test_saved_settings_reach_the_running_scheduler(editor):
    from src.services.scheduler import PipelineScheduler

    client, app, _ = editor
    app.state.scheduler = PipelineScheduler(app.state.config, app.state.storage)
    await client.post("/settings/general", data={"check_interval_minutes": "25"})
    assert app.state.scheduler.config.check_interval_minutes == 25


@pytest.mark.asyncio
async def test_other_sites_cannot_submit_forms(editor):
    client, app, _ = editor
    for headers in ({"origin": "http://evil.example"}, {"sec-fetch-site": "cross-site"}):
        r = await client.post(
            "/settings/general", data={"check_interval_minutes": "1440"}, headers=headers
        )
        assert r.status_code == 403
    assert app.state.config.check_interval_minutes == 10
    r = await client.post(
        "/settings/general", data={"check_interval_minutes": "20"}, headers={"origin": "http://x"}
    )
    assert r.status_code == 303


@pytest.mark.asyncio
@pytest.mark.parametrize("bound, asked, status", [
    ("127.0.0.1", "localhost:8000", 200), ("127.0.0.1", "evil.example:8000", 400), ("0.0.0.0", "my-pc:8000", 200),
])
async def test_a_local_dashboard_answers_only_as_this_computer(storage, config, bound, asked, status):
    from main import _web_config

    app = _web_config(create_app(storage=storage, config=config), bound, 8000).app
    async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://{asked}") as c:
        assert (await c.get("/settings")).status_code == status


@pytest.mark.asyncio
async def test_run_check_never_redirects_off_site(storage, config):
    app = create_app(storage=storage, config=config, scheduler=_FakeScheduler())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        r = await c.post("/pipeline/run", headers={"referer": "http://x//evil.example/"})
    assert r.headers["location"] == "/evil.example/"


@pytest.mark.asyncio
async def test_empty_score_filter_is_accepted(client):
    r = await client.get("/deals?sort_by=price&order=desc&profile_name=&min_score=")
    assert r.status_code == 200
    assert TITLE in r.text


def _scored(storage, listing_id, *, price, age_hours, profiles, title=None, **listing):
    now = datetime.now(timezone.utc)
    storage.upsert_listing(Listing(
        listing_id=listing_id, title=title or listing_id, price=price,
        posted_at=now - timedelta(hours=age_hours), **listing,
    ))
    for profile, score in profiles.items():
        storage.save_score(ScoreResult(
            listing_id=listing_id, profile_name=profile, final_score=score,
            filter_outcome=FilterOutcome(profile_name=profile, passed=True), scored_at=now,
        ))


def test_deals_are_sorted_by_real_age_and_price(storage):
    from src.web.deal_queries import fetch_deals

    _scored(storage, "old", price=300, age_hours=50, profiles={"A": 10, "B": 90})
    _scored(storage, "new", price=None, age_hours=1, profiles={"A": 20})
    _scored(storage, "mid", price=200, age_hours=9, profiles={"A": 30})

    def order(**kw):
        return [d["listing_id"] for d in fetch_deals(storage, **kw)]

    assert order(sort_by="age", order="asc") == ["new", "mid", "old"]
    assert order(sort_by="price", order="asc") == ["mid", "old", "new"]
    assert order(sort_by="price", order="desc") == ["old", "mid", "new"]  # unknown price last
    assert order(sort_by="score") == ["old", "mid", "new"]  # best score among the profiles
    storage.retire_scores("B", [("olx_ba", "old")])
    assert order(sort_by="score") == ["mid", "new", "old"]


def test_a_profiles_deal_has_its_current_score_not_an_older_one(storage):
    from src.web.deal_queries import fetch_deals

    _scored(storage, "ad", price=300, age_hours=1, profiles={"A": 90, "B": 50})
    _scored(storage, "ad", price=300, age_hours=1, profiles={"A": 40})  # replaces the 90

    assert [(d["profile_name"], d["final_score"]) for d in fetch_deals(storage, profile_name="A")] == [("A", 40)]
    assert [(d["profile_name"], d["final_score"]) for d in fetch_deals(storage)] == [("B", 50)]


def test_ads_at_alert_level_count_once(storage):
    from src.web.deal_queries import count_alert_level

    _scored(storage, "both", price=300, age_hours=1, profiles={"A": 90, "B": 85})
    for listing_id in ("copy1", "copy2"):
        _scored(storage, listing_id, title="The same ad", price=500, age_hours=1, profiles={"A": 80})
    _scored(storage, "low", price=400, age_hours=1, profiles={"A": 79, "B": 70})
    _scored(storage, "gone", price=600, age_hours=1, profiles={"A": 95})
    storage.mark_gone("olx_ba", "gone")

    assert count_alert_level(storage, {"A": 80, "B": 80}) == 2  # "both" and the copies
    assert count_alert_level(storage, {"A": 80, "B": 70}) == 3
    assert count_alert_level(storage, {}) == 0


@pytest.mark.asyncio
async def test_copies_of_one_ad_are_one_row(storage, config):
    from src.web.deal_queries import fetch_deals

    title = "HP 255 G10 R5-7530U 16GB 512GB"
    for listing_id, score in (("c1", 60), ("c2", 80), ("c3", 70)):
        _scored(storage, listing_id, title=title, price=899, age_hours=1, profiles={PROFILE: score})
    _scored(storage, "other", title=title, price=949, age_hours=1, profiles={PROFILE: 75})  # another price

    # The best copy stands for all three, and copies past the limit still count.
    deals = fetch_deals(storage, limit=2)
    assert [(d["listing_id"], d["copies"]) for d in deals] == [("c2", 2), ("other", 0)]
    assert len(fetch_deals(storage, limit=None)) == 2

    app = create_app(storage=storage, config=config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        assert (await c.get("/deals")).text.count("Posted 3 times") == 1
        page = (await c.get("/deals/olx_ba/c2")).text
        assert "Posted 3 times" in page
        assert 'href="/deals/olx_ba/c1"' in page and 'href="/deals/olx_ba/c3"' in page
        assert 'id="copies-h"' in page and 'id="copies-h"' not in (await c.get("/deals/olx_ba/other")).text


@pytest.mark.asyncio
async def test_promoted_ads_are_marked(storage, config):
    _scored(storage, "promo", price=900, age_hours=1, profiles={PROFILE: 80},
            raw_attributes={"sponsored_level": "2"})
    _scored(storage, "plain", price=800, age_hours=1, profiles={PROFILE: 70},
            raw_attributes={"sponsored_level": "0"})
    app = create_app(storage=storage, config=config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        rows = _soup((await c.get("/deals")).text).select("tbody tr")
        badges = {r.select_one(".title-cell a").text: [b.text for b in r.select(".badge")] for r in rows}
        assert badges == {"promo": ["New", "Promoted"], "plain": ["New"]}
        assert ">Promoted<" in (await c.get("/deals/olx_ba/promo")).text
        assert ">Promoted<" not in (await c.get("/deals/olx_ba/plain")).text


@pytest.mark.asyncio
async def test_estimated_hardware_scores_are_marked(client):
    r = await client.get("/deals")
    assert "~55" in r.text  # the seeded score comes from the offline table


# --------------------------------------------------------------------------- #
# Location settings
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_settings_general_location_save(tmp_path, storage, base_config_dict, write_config):
    import json

    cfg_file = write_config(base_config_dict)
    app = create_app(
        storage=storage, config=AppConfig.model_validate(base_config_dict), config_path=cfg_file
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        page = _soup((await c.get("/settings/general")).text)
        picker = page.select_one("form.config-form .loc-picker")
        assert picker["data-autosave"] == "false" and not picker.has_attr("data-form")
        assert picker.select_one(".loc-label").text == "All of Bosnia and Herzegovina"
        assert picker.select_one('[data-region="Kanton Sarajevo"] input[value="Sarajevo - Centar"]')

        form = {"location": "1", "location_places": ["tuzla", "Lukavac"], "location_radius_km": "30"}
        r = await c.post("/settings/general", data=form, follow_redirects=False)
        assert r.status_code == 303
        loc = app.state.config.location
        assert (loc.places, loc.mode, loc.radius_km) == (("Tuzla", "Lukavac"), "strict", 30.0)
        assert json.loads(cfg_file.read_text())["location"]["places"] == ["Tuzla", "Lukavac"]

        summary = await c.get("/settings")
        assert "Tuzla, Lukavac only" in summary.text
        page = _soup((await c.get("/settings/general")).text)
        assert page.select_one(".loc-label").text == "Tuzla, Lukavac"
        assert [i["value"] for i in page.select('input[name="location_places"]')] == ["Tuzla", "Lukavac"]
        assert page.select_one('[data-region="Tuzlanski kanton"] input[value="Lukavac"]').has_attr("checked")
        assert not page.select_one('input[name="location_nearby"]').has_attr("checked")

        # No place turns location off again; the mode and distance are kept.
        form = {"location": "1", "location_nearby": "1", "location_radius_km": "30"}
        await c.post("/settings/general", data=form, follow_redirects=False)
        loc = app.state.config.location
        assert (loc.places, loc.mode, loc.radius_km) == ((), "strict", 30.0)


@pytest.mark.asyncio
async def test_settings_general_unknown_place(tmp_path, storage, base_config_dict, write_config):
    cfg_file = write_config(base_config_dict)
    app = create_app(
        storage=storage, config=AppConfig.model_validate(base_config_dict), config_path=cfg_file
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        r = await c.post(
            "/settings/general",
            data={"location": "1", "location_places": "Zagreb", "location_nearby": "1", "location_radius_km": "50"},
        )
    assert r.status_code == 422
    assert "unknown place" in r.text
    assert _soup(r.text).select_one(".loc-label").text == "Zagreb"  # as chosen
    assert app.state.config.location.places == ()


# --------------------------------------------------------------------------- #
# Fetch limits
# --------------------------------------------------------------------------- #


@pytest.fixture()
def fetching(storage, base_config_dict, write_config):
    """An app with one source and its general-settings form's fields."""
    base_config_dict["sources"] = [
        {"name": "olx_ba", "max_pages": 3, "older_pages_per_run": 2, "delay_between_requests_seconds": 5,
         "ad_page_delay_seconds": 3, "ad_pages_per_run": 12},
        {"name": "off", "enabled": False, "max_pages": 9},
    ]
    return create_app(storage=storage, config=AppConfig.model_validate(base_config_dict),
                      config_path=write_config(base_config_dict))


async def _save_limits(app, **fields):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        page = _soup((await c.get("/settings/general")).text)
        shown = {i["name"]: i["value"] for i in page.select("input[name$=':olx_ba']")}
        assert not page.select("input[name$=':off']")
        data = {**shown, **{f"{name}:olx_ba": value for name, value in fields.items()}}
        return shown, await c.post("/settings/general", data=data, follow_redirects=False)


@pytest.mark.asyncio
async def test_saving_keeps_what_was_changed_by_hand(fetching):
    path = fetching.state.config_path
    config = json.loads(path.read_text())
    config["sources"][0]["ad_page_delay_seconds"] = None  # as far apart as search pages
    config["notification"] = {"minimum_score": 91}
    path.write_text(json.dumps(config))
    _, r = await _save_limits(fetching, max_pages="5")
    assert r.status_code == 303
    for saved in (fetching.state.config, load_config(path)):
        source = saved.sources[0]
        assert (source.max_pages, source.ad_page_delay, saved.notification.minimum_score) == (5, 5, 91)

    path.write_text("{ not finished")
    _, r = await _save_limits(fetching, max_pages="6")
    assert r.status_code == 409 and "has a mistake" in r.text
    assert path.read_text() == "{ not finished"


@pytest.mark.asyncio
async def test_fetch_limits_are_saved(fetching):
    shown, r = await _save_limits(
        fetching, max_pages="5", older_pages_per_run="0", delay_between_requests_seconds="7.5"
    )
    assert shown == {
        "max_pages:olx_ba": "3", "older_pages_per_run:olx_ba": "2",
        "delay_between_requests_seconds:olx_ba": "5",
    }
    assert r.status_code == 303
    source, other = fetching.state.config.sources
    assert (source.max_pages, source.older_pages_per_run, source.delay_between_requests_seconds) == (5, 0, 7.5)
    # What the form does not show is kept.
    assert (source.ad_page_delay_seconds, source.ad_pages_per_run) == (3, 12)
    assert (other.name, other.enabled, other.max_pages) == ("off", False, 9)
    async with AsyncClient(transport=ASGITransport(app=fetching), base_url="http://x") as c:
        assert "Up to 5 newest and 0 older pages, 7.5 s apart" in (await c.get("/settings")).text


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value, says", [
    ("max_pages", "21", "max_pages"),
    ("older_pages_per_run", "two", "not a whole number"),
    ("delay_between_requests_seconds", "1", "olx_ba: requests must be at least 3 seconds apart"),
])
async def test_fetch_limits_out_of_range_are_not_saved(fetching, field, value, says):
    before = fetching.state.config.sources
    _, r = await _save_limits(fetching, **{field: value})
    assert r.status_code == 422
    assert says in r.text
    assert _soup(r.text).select_one(f"input[name='{field}:olx_ba']")["value"] == value  # as typed
    assert fetching.state.config.sources == before


@pytest.mark.asyncio
async def test_a_shorter_delay_set_by_hand_can_stay(fetching):
    config = fetching.state.config
    source = config.sources[0].model_copy(update={"delay_between_requests_seconds": 2.0})
    fetching.state.config = config.model_copy(update={"sources": [source, *config.sources[1:]]})
    _, r = await _save_limits(fetching, max_pages="4")
    assert r.status_code == 303
    saved = fetching.state.config.sources[0]
    assert (saved.max_pages, saved.delay_between_requests_seconds) == (4, 2.0)


@pytest.mark.asyncio
async def test_profile_form_has_a_distance_weight(client):
    r = await client.get("/settings/profiles/new")
    assert 'name="weight_distance"' in r.text


# --------------------------------------------------------------------------- #
# Deals catalog: facets, sorting, compare, detail (DESIGN.md redesign)
# --------------------------------------------------------------------------- #


def _second_deal(storage: Storage, *, title: str = "ASUS TUF Gaming RTX 3050 16GB 1TB", score: float = 70.0) -> None:
    """A gaming laptop scored lower than the seeded ThinkPad."""
    now = datetime.now(timezone.utc)
    storage.upsert_listing(Listing(
        listing_id="L3", source="olx_ba", title=title, price=1400.0, currency="BAM", condition="new",
        parsed_specs=ParsedSpecs(
            cpu=CpuSpecs(normalized_name="Intel Core i5-12450H"),
            gpu=GpuSpecs(normalized_name="NVIDIA GeForce RTX 3050 Laptop", gpu_type="dedicated", is_dedicated=True),
            ram_gb=32, storage_gb=1024, storage_type="SSD",
        ),
        posted_at=now - timedelta(days=4), first_seen_at=now - timedelta(days=4), last_seen_at=now,
        confidence=0.4,
    ))
    storage.save_score(ScoreResult(
        listing_id="L3", profile_name=PROFILE, final_score=score, confidence=0.4,
        filter_outcome=FilterOutcome(profile_name=PROFILE, passed=True),
        cpu_score=70.0, gpu_score=45.0, hardware_data_source="offline_table",
        explanation="GPU score is weak or missing. Score lowered from 80 to 70: confidence is only 40%.",
        scored_at=now,
    ), source="olx_ba")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query, shown, hidden",
    [
        ({"graphics": "dedicated"}, ["ASUS TUF"], [TITLE]),
        ({"graphics": "integrated"}, [TITLE], ["ASUS TUF"]),
        ({"ram": "gt32"}, [], [TITLE, "ASUS TUF"]),
        ({"ram": "24-32"}, ["ASUS TUF"], [TITLE]),
        ({"storage_max": "512"}, [TITLE], ["ASUS TUF"]),
        ({"storage_min": "600", "storage_max": ""}, ["ASUS TUF"], [TITLE]),
        ({"storage_min": "500", "storage_max": "1000"}, [TITLE, "ASUS TUF"], []),  # 1000 takes in 1024
        ({"storage_max": "256"}, [], [TITLE, "ASUS TUF"]),
        ({"condition": "used"}, [TITLE], ["ASUS TUF"]),
        ({"price_max": "1000"}, [TITLE], ["ASUS TUF"]),
        ({"price_min": "1000", "price_max": ""}, ["ASUS TUF"], [TITLE]),
        ({"confident": "1"}, [TITLE], ["ASUS TUF"]),
        ({"q": "thinkpad"}, [TITLE], ["ASUS TUF"]),
        ({"q": "RTX 3050"}, ["ASUS TUF"], [TITLE]),  # matches the GPU name
        ({"age": "1"}, [TITLE], ["ASUS TUF"]),
    ],
)
async def test_deals_facets_narrow_the_results(client, storage, query, shown, hidden):
    _second_deal(storage)
    r = await client.get("/deals", params=query)
    assert r.status_code == 200
    for title in shown:
        assert title in r.text
    for title in hidden:
        assert title not in r.text
    if not shown:
        assert "No deals found" in r.text


@pytest.mark.asyncio
async def test_facet_counts_ignore_their_own_choice(client, storage):
    """Ticking 'Dedicated GPU' still shows how many integrated ones there are."""
    from bs4 import BeautifulSoup

    _second_deal(storage)
    r = await client.get("/deals", params={"graphics": "dedicated", "condition": "used"})
    page = BeautifulSoup(r.text, "html.parser")

    def count(name, value):
        box = page.select_one(f'input[name="{name}"][value="{value}"]')
        return int(box.find_parent("label").select_one(".count").text)

    assert count("graphics", "integrated") == 1  # the used ThinkPad
    assert count("graphics", "dedicated") == 0   # no used gaming laptop
    assert count("condition", "new") == 1        # the new gaming laptop, dedicated GPU
    assert "Hides 0 with confidence under 60%" in r.text  # the unsure laptop is not in this slice


@pytest.mark.asyncio
async def test_sort_headers_toggle_and_keep_the_filters(client):
    from bs4 import BeautifulSoup

    r = await client.get("/deals", params={"q": "thinkpad", "sort_by": "price", "order": "asc"})
    links = {a.text.strip("▲▼↕ \n"): a["href"] for a in BeautifulSoup(r.text, "html.parser").select("a.sort-link")}
    assert "sort_by=price" in links["Price"] and "order=desc" in links["Price"]  # flips the active column
    assert "order=desc" in links["Score"]  # a new column starts high to low
    assert "order=asc" in links["Age"]     # ...except age and price, newest/cheapest first
    assert all("q=thinkpad" in href for href in links.values())


@pytest.mark.asyncio
async def test_active_filters_show_as_removable_chips(client):
    from bs4 import BeautifulSoup

    r = await client.get("/deals", params=[
        ("graphics", "integrated"), ("ram", "12-16"), ("storage_min", "512"), ("storage_max", "1024"),
        ("confident", "1"),
    ])
    chips = {a.text.replace("×", "").replace("remove", "").strip(): a["href"]
             for a in BeautifulSoup(r.text, "html.parser").select("a.chip")}
    assert set(chips) == {"Confident only", "Integrated", "12–16 GB", "Storage 512 GB–1 TB"}
    assert "graphics=" not in chips["Integrated"] and "ram=12-16" in chips["Integrated"]
    assert "storage_m" not in chips["Storage 512 GB–1 TB"] and "storage_min=512" in chips["Integrated"]
    assert "Filters (Active: 4)" in r.text


@pytest.mark.asyncio
async def test_price_drop_is_shown_in_the_list_and_on_the_detail_page(client, storage):
    conn = storage._require_conn()  # an earlier, higher price
    conn.execute(
        "INSERT INTO price_history(source, listing_id, price_bam, observed_at) VALUES (?, ?, ?, ?)",
        ("olx_ba", "L1", 1000.0, "2020-01-01T00:00:00+00:00"),
    )
    conn.commit()
    listing = await client.get("/deals")
    assert "↓ 100 (10%)" in listing.text
    detail = await client.get("/deals/olx_ba/L1")
    assert "↓ 100 BAM from 1000 BAM" in detail.text
    assert 'id="price-chart"' in detail.text and "1 change since" in detail.text


@pytest.mark.asyncio
async def test_detail_page_tags_each_reason_and_adds_up_the_points(client, storage):
    _second_deal(storage)
    r = await client.get("/deals/olx_ba/L3")
    assert r.status_code == 200
    assert "Warning</span><span>GPU score is weak or missing.</span>" in r.text.replace("\n", "")
    assert "Unchanged at" in r.text  # one price: a sentence, not a chart
    assert 'id="price-chart"' not in r.text


@pytest.mark.asyncio
async def test_compare_puts_listings_side_by_side(client, storage):
    from bs4 import BeautifulSoup

    _second_deal(storage)
    r = await client.get("/deals/compare", params=[("id", "olx_ba/L1"), ("id", "olx_ba/L3"), ("id", "olx_ba/nope")])
    assert r.status_code == 200
    page = BeautifulSoup(r.text, "html.parser")
    assert [th.text.strip() for th in page.select("thead th")[1:]] == [TITLE, "ASUS TUF Gaming RTX 3050 16GB 1TB"]
    rows = {tr.th.text.strip(): tr for tr in page.select("tbody tr")}
    best = lambda label: [i for i, td in enumerate(rows[label].select("td")) if "best" in td.get("class", [])]
    assert best("Price") == [0]    # cheaper ThinkPad
    assert best("Score") == [0]
    assert best("Memory") == [1]   # 32 GB beats 16 GB
    assert "1 TB SSD" in rows["Storage"].text


@pytest.mark.asyncio
async def test_compare_needs_two_listings(client):
    r = await client.get("/deals/compare", params={"id": "olx_ba/L1"})
    assert r.status_code == 200
    assert "Tick two to four listings" in r.text


@pytest.mark.asyncio
async def test_every_page_shows_the_status_strip(client):
    for path in ["/", "/deals", "/profiles", "/logs", "/settings", "/deals/olx_ba/L1"]:
        r = await client.get(path)
        assert 'class="statusbar"' in r.text, path
        assert "Last run:" in r.text and "active listings" in r.text, path


@pytest.mark.asyncio
async def test_dashboard_shows_alerts_held_for_the_next_check(client, storage):
    r = await client.get("/")
    assert "held for the next check" not in r.text
    storage.replace_held_alerts([
        {"source": "olx_ba", "listing_id": i, "held_since": "2026-11-03T12:00:00+00:00"}
        for i in ("1", "2")
    ])
    r = await client.get("/")
    assert "2 held for the next check" in r.text


@pytest.mark.asyncio
async def test_dashboard_counts_deals_at_alert_level(client, storage):
    _second_deal(storage, score=60.0)
    r = await client.get("/")
    assert "At alert level" in r.text
    assert "Recent runs" in r.text and "The best 5% of each profile" in r.text


@pytest.mark.parametrize(
    "path", ["/", "/deals", f"/deals?profile_name={PROFILE}&min_score=70", "/deals/olx_ba/L1", "/profiles", "/logs"]
)
@pytest.mark.asyncio
async def test_no_page_goes_through_every_stored_score_or_ad(client, storage, path):
    """Old scores and ads stay stored, so such a page gets slower with every
    check; one that did it for each ad took over a minute with 5,400 ads."""
    queries = []
    storage._conn.set_trace_callback(queries.append)
    assert (await client.get(path)).status_code == 200
    storage._conn.set_trace_callback(None)
    steps = [row["detail"] for q in queries for row in storage._conn.execute(f"EXPLAIN QUERY PLAN {q}")]
    whole = [step for step in steps if re.match(r"SCAN (?:s|l|scores|listings)\b", step)]
    assert whole  # the ads for sale are counted on every page
    assert not [step for step in whole if not step.endswith(("INDEX idx_scores_now", "INDEX idx_listings_active"))]


@pytest.mark.asyncio
async def test_a_deal_is_marked_by_its_own_profiles_alert_score(client, app, storage, config):
    (best,) = storage.current_final_scores(PROFILE)
    for own, marked in ((best + 1, False), (best, True)):
        profile = config.profiles[0].model_copy(update={"notify_min_score": own})
        app.state.config = config.model_copy(update={"profiles": [profile, *config.profiles[1:]]})
        pages = [(await client.get(path)).text for path in ("/", "/deals", "/deals/olx_ba/L1")]
        assert ["score-deal" in page for page in pages] == [marked] * 3
        assert f"{own:.4g}" in (await client.get("/profiles")).text


# --------------------------------------------------------------------------- #
# "Help me choose" and premade profiles
# --------------------------------------------------------------------------- #


CHOSEN = {"use": ["gaming", "office"], "kind_gaming": "light", "budget": "1500", "step_screen": "lot"}


@pytest.mark.asyncio
async def test_the_helper_asks_three_things_and_requires_two(editor):
    client, _, _ = editor
    r = await client.get("/profiles/choose")
    assert r.status_code == 200
    for text in ("What will you use it for?", "The most you would pay", "How much does each thing matter?"):
        assert text in r.text
    soup = _soup(r.text)
    assert soup.select_one("#your-profile") is None
    assert [i["name"] for i in soup.select("#profile-helper [required]")] == ["budget"]
    assert len(soup.select('input[value="normal"][checked]')) == 8  # nothing decided yet
    assert soup.select_one("details.more-limits[open]") is None
    assert not soup.select_one('[name="price_min"]')["value"] and not soup.select_one('[name="max_age_days"]')["value"]


@pytest.mark.asyncio
async def test_the_helper_makes_a_profile_from_the_answers(editor):
    client, _, _ = editor
    r = await client.get("/profiles/choose", params=CHOSEN)
    assert r.status_code == 200
    soup = _soup(r.text)
    result = soup.select_one(".choose-results")
    assert result.select_one('input[name="name"]')["value"] == "Office + Gaming (up to 1500 BAM)"
    chips = [c.text for c in result.select(".chips .chip")]
    assert chips == ["Up to 1500 BAM", "RAM ≥ 8 GB", "Storage ≥ 256 GB", "SSD only", "Graphics score ≥ 8",
                     "Condition: new, used, refurbished, unknown", "Not damaged", "Not Apple"]
    assert "Distance" not in result.text  # no location is set
    assert "Turn off my other profiles (1 on)" in result.text
    # The answers are still there, and show what they were taken to mean.
    form = soup.select_one("#profile-helper")
    assert [i["value"] for i in form.select('[name="use"][checked]')] == ["office", "gaming"]
    assert form.select_one('[name="kind_gaming"][checked]')["value"] == "light"
    assert form.select_one('[name="step_screen"][checked]')["value"] == "lot"
    assert form.select_one('[name="step_gpu_score"][checked]')["value"] == "lot"


@pytest_asyncio.fixture()
async def stocked(storage, editor):
    """``editor`` with an ad stored: a ThinkPad T480 for 900 BAM."""
    _seed(storage)
    (ad,) = storage.active_listings()
    storage.upsert_listing(ad.model_copy(update={"price_normalized": 460.16, "total_price_normalized": 460.16}))
    return editor


@pytest.mark.asyncio
async def test_the_helper_shows_what_the_answers_find(stocked):
    client, _, _ = stocked
    soup = _soup((await client.get("/profiles/choose?use=office&budget=1000&size=small")).text)
    assert soup.select_one("#fit-text").text == "1 ad fits now"
    (best,) = soup.select(".examples li")
    assert best.select_one("a")["href"] == "/deals/olx_ba/L1"
    assert "Intel Core i5-8350U · 16 GB · 512 GB SSD · size not stated · Used · Sarajevo" in best.text
    assert "900 BAM" in best.text and [a.text.strip() for a in best.select(".chip")] == ["a better screen"]
    # the least it must have, why, and how to change it, as part of the form
    row = soup.select_one("#limit_ram_min_gb")
    assert row["form"] == "profile-helper" and row.select_one("[selected]").text == "8 GB"
    assert "because you ticked: Office and business work" in row.parent.text
    assert "8 GB" not in [o.text for o in row.select("option")[1:]]


@pytest.mark.asyncio
async def test_the_results_alone_for_the_pages_script(stocked):
    client, _, _ = stocked
    r = await client.get("/profiles/choose/result?use=office&budget=1000")
    assert r.status_code == 200 and "<html" not in r.text and "1 ad fits now" in r.text
    r = await client.get("/profiles/choose/result?use=office&budget=1000&present_cpu=abc")
    assert r.status_code == 422 and "is not a processor we know" in r.text and "<html" not in r.text


@pytest.mark.asyncio
async def test_asking_for_less_when_few_ads_fit_and_undoing_it(stocked):
    client, _, _ = stocked
    soup = _soup((await client.get("/profiles/choose?use=office&budget=820")).text)
    assert soup.select_one("#fit-text").text == "0 ads fit now"
    (less,) = soup.select(".loosen li")
    assert less.text.split() == "Up to 900 BAM +1 ad".split()
    soup = _soup((await client.get(less.a["href"])).text)
    assert soup.select_one("#fit-text").text == "1 ad fits now"
    assert soup.select_one('[name="budget"]')["value"] == "900"
    changed = soup.select_one("#profile-result .banner")
    assert "Changed: Up to 900 BAM." in changed.text
    soup = _soup((await client.get(changed.a["href"])).text)
    assert soup.select_one('[name="budget"]')["value"] == "820" and not soup.select("#profile-result .banner")


@pytest.mark.asyncio
async def test_an_ad_is_a_start_too(stocked):
    client, _, _ = stocked
    page = _soup((await client.get("/deals/olx_ba/L1")).text)
    links = {a.text: a["href"] for a in page.select('[aria-labelledby="like-h"] a')}
    assert list(links) == ["as good or better", "cheaper", "faster", "a better screen"]  # its size is unknown
    soup = _soup((await client.get(links["as good or better"], follow_redirects=True)).text)
    assert soup.select_one("#fit-text").text == "1 ad fits now"
    assert soup.select_one("#limit_ram_min_gb [selected]").text == "16 GB"
    soup = _soup((await client.get(links["cheaper"], follow_redirects=True)).text)
    assert "Changed: Up to 890 BAM." in soup.select_one("#profile-result .banner").text
    r = await client.get("/profiles/choose/like/olx_ba/nope", follow_redirects=False)
    assert r.status_code == 303 and "not%20stored" in r.headers["location"]


@pytest.mark.asyncio
async def test_the_helper_makes_a_profile_even_when_the_ads_cannot_be_read(stocked, monkeypatch):
    client, app, _ = stocked

    async def broken(storage):
        raise RuntimeError("disk")

    monkeypatch.setattr(app.state.market, "get", broken)
    r = await client.get("/profiles/choose", params=CHOSEN)
    assert r.status_code == 200 and "The ads could not be read" in r.text
    assert _soup(r.text).select_one(".add-form") is not None


@pytest.mark.asyncio
async def test_the_ads_are_kept_between_answers_until_the_next_check(stocked, storage, monkeypatch):
    client, app, _ = stocked
    first = await app.state.market.get(storage)
    assert await app.state.market.get(storage) is first
    now = datetime.now(timezone.utc)
    storage.log_run(RunLogEntry(started_at=now, finished_at=now, status="success"))
    second = await app.state.market.get(storage)
    assert second is not first
    app.state.market._forget()
    assert await app.state.market.get(storage) is not second


def _add_form(html: str) -> dict[str, list[str]]:
    data: dict[str, list[str]] = {}
    for field in _soup(html).select(".add-form input:not([type=checkbox])"):
        data.setdefault(field["name"], []).append(field["value"])
    return data


@pytest.mark.asyncio
async def test_changing_the_answers_of_a_profile(stocked):
    client, app, _ = stocked
    data = _add_form((await client.get("/profiles/choose", params=CHOSEN | {"size": "small"})).text)
    await client.post("/profiles/choose/add", data=data | {"name": "Mine & yours"})
    page = _soup((await client.get("/profiles")).text)
    (link,) = [a["href"] for a in page.select("a") if a.text == "Change my answers"]
    assert "Liked better" in page.text
    # The page opens as it was left.
    r = await client.get(link)
    soup = _soup(r.text)
    assert [i["value"] for i in soup.select('#profile-helper [name="use"][checked]')] == ["office", "gaming"]
    assert soup.select_one('[name="size"][checked]')["value"] == "small"
    assert "Save changes" in r.text and "Turn off my other profiles" not in r.text
    # Saved in its place: still off, and with its own alert score.
    config = app.state.config
    at = [p.name for p in config.profiles].index("Mine & yours")
    config.profiles[at] = config.profiles[at].model_copy(update={"active": False, "notify_min_score": 77})
    data = _add_form(r.text)
    assert data["name"] == ["Mine & yours"]
    await client.post("/profiles/choose/add", data=data | {"budget": "800", "name": "Mine"})
    config = app.state.config
    assert [p.name for p in config.profiles] == ["Best Value Laptop", "PC/Mac '24", "Mine"]
    mine = config.get_profile("Mine")
    assert (mine.filters.price_max, mine.active, mine.notify_min_score) == (800, False, 77)
    assert "budget=800" in mine.answers and "profile=" not in mine.answers
    # Or added beside it; and a profile deleted meanwhile is added too.
    data["profile"] = ["Mine"]
    await client.post("/profiles/choose/add", data=data | {"as_new": "on", "name": "Mine"})
    await client.post("/profiles/choose/add", data=data | {"profile": "Gone", "name": "Other"})
    assert [p.name for p in app.state.config.profiles][2:] == ["Mine", "Mine 2", "Other"]


@pytest.mark.asyncio
async def test_the_answers_go_once_the_form_changes_more_than_they_say(editor):
    client, app, _ = editor
    page = (await client.get("/profiles/choose", params=CHOSEN | {"size": "small", "make": "hp"})).text
    form = _submitted((await client.get(_soup(page).select_one(".add-form a")["href"])).text)
    assert form["preferred_sizes"] == ["small"] and form["preferred_makes"] == ["HP"]
    assert form["excluded_makes"] == ["Apple"]
    await client.post("/settings/profiles/save", data=form | {"is_new": "true", "name": "Kept"})
    await client.post("/settings/profiles/save", data=form | {"is_new": "true", "name": "Not", "ram_min_gb": "12"})
    config = app.state.config
    assert config.get_profile("Kept").answers and config.get_profile("Not").answers is None
    assert config.get_profile("Kept").preferred_makes == ["hp"]
    for changes, kept in (({"description": "Words"}, True), ({"weight_ram": "50"}, False)):
        form = _submitted((await client.get("/settings/profiles/Kept/edit")).text)
        await client.post("/settings/profiles/save", data=form | changes)
        assert (app.state.config.get_profile("Kept").answers is not None) == kept


@pytest.mark.asyncio
async def test_sizes_and_makes_in_the_profile_form(editor):
    client, app, _ = editor
    form = _submitted((await client.get("/settings/profiles/Best Value Laptop/edit")).text)
    r = await client.post("/settings/profiles/save", data=form | {"makes": "lenovo, Foo"})
    assert r.status_code == 422 and "&#39;foo&#39; is not one of HP, Lenovo" in r.text
    data = form | {"makes": "lenovo, DELL", "excluded_makes": "", "sizes": ["small", "large"]}
    assert (await client.post("/settings/profiles/save", data=data)).status_code == 303
    filters = app.state.config.get_profile("Best Value Laptop").filters
    assert filters.makes == ["lenovo", "dell"] and filters.sizes == ["small", "large"]
    page = (await client.get("/profiles")).text
    assert "Screen: Up to 14″, 17″ and up" in page and "Only Lenovo, Dell" in page


@pytest.mark.asyncio
async def test_the_helper_explains_a_wrong_answer(editor):
    client, _, _ = editor
    r = await client.get("/profiles/choose", params={"use": "gaming", "budget": "lots"})
    assert r.status_code == 422
    assert "is not a number" in r.text and _soup(r.text).select_one('[name="budget"]')["value"] == "lots"
    r = await client.get("/profiles/choose", params={"use": "gaming", "budget": "50"})
    assert "Enter a budget between 100 and 20000 BAM." in r.text
    r = await client.get("/profiles/choose", params={"budget": "900"})
    assert "Pick what you will use the laptop for." in r.text
    assert _soup(r.text).select_one("#your-profile") is None
    # what was set beside the results is not lost
    r = await client.get("/profiles/choose?use=gaming&budget=900&present_cpu=abc&limit_ram_min_gb=8&any_drive=on")
    kept = {i["name"]: i["value"] for i in _soup(r.text).select('#profile-result [form="profile-helper"]')}
    assert r.status_code == 422 and kept == {"limit_ram_min_gb": "8", "any_drive": "on"}


@pytest.mark.asyncio
async def test_adding_the_profile_the_answers_make(editor):
    client, app, path = editor
    page = _soup((await client.get("/profiles/choose", params=CHOSEN)).text)
    data: dict[str, list[str]] = {}
    for field in page.select(".add-form input:not([type=checkbox])"):
        data.setdefault(field["name"], []).append(field["value"])
    r = await client.post("/profiles/choose/add", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/profiles?flash=")
    profile = app.state.config.get_profile("Office + Gaming (up to 1500 BAM)")
    assert profile.active and profile.filters.gpu_min_score == 8 and profile.filters.price_max == 1500
    assert app.state.config.get_profile("Best Value Laptop").active  # others stay on
    assert "Office + Gaming (up to 1500 BAM)" in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_adding_wrong_answers_changes_nothing(editor):
    client, app, path = editor
    before = path.read_text(encoding="utf-8")
    r = await client.post("/profiles/choose/add", data={"use": "gaming"}, follow_redirects=False)
    assert r.status_code == 303 and "Not+added" in r.headers["location"].replace("%20", "+")
    assert path.read_text(encoding="utf-8") == before and len(app.state.config.profiles) == 2


@pytest.mark.asyncio
async def test_customizing_the_profile_the_answers_make(editor):
    client, app, _ = editor
    page = _soup((await client.get("/profiles/choose", params=CHOSEN)).text)
    r = await client.get(page.select_one(".add-form a")["href"])
    data = _submitted(r.text)
    assert data["name"] == ["Office + Gaming (up to 1500 BAM)"] and data["gpu_min_score"] == ["8.0"]
    r = await client.post("/settings/profiles/save", data=data | {"is_new": "true", "cpu_min_score": "21.5"})
    assert r.status_code == 303
    filters = app.state.config.get_profile("Office + Gaming (up to 1500 BAM)").filters
    assert (filters.cpu_min_score, filters.gpu_min_score) == (21.5, 8)
    # wrong answers in the address leave the form empty
    assert _submitted((await client.get("/settings/profiles/new?use=gaming")).text).get("name") in (None, [""])


@pytest.mark.asyncio
async def test_premade_page_lists_every_preset_and_marks_those_you_have(editor):
    from src.services.profile_presets import PRESETS

    client, _, _ = editor
    r = await client.get("/profiles/premade")
    assert r.status_code == 200
    for preset in PRESETS:
        assert preset.name.replace("&", "&amp;") in r.text
    assert r.text.count("In your profiles") == 1  # Best Value Laptop
    assert r.text.count("Add and turn on") == len(PRESETS) - 1


@pytest.mark.asyncio
async def test_adding_a_preset_can_turn_the_others_off(editor):
    client, app, _ = editor
    await client.post("/profiles/premade/add", data={"preset": "office", "pause_others": "on"})
    cfg = app.state.config
    assert [p.name for p in cfg.active_profiles] == ["Office & Business"]
    assert cfg.scoring.default_profile == "Office & Business"


@pytest.mark.asyncio
async def test_adding_a_preset_you_have_keeps_both(editor):
    client, app, _ = editor
    await client.post("/profiles/premade/add", data={"preset": "best-value"})
    names = [p.name for p in app.state.config.profiles]
    assert names == ["Best Value Laptop", "PC/Mac '24", "Best Value Laptop 2"]
    # The user's own profile is untouched.
    assert app.state.config.get_profile("Best Value Laptop").mode == "cheapest_acceptable"


@pytest.mark.asyncio
async def test_adding_an_unknown_preset_changes_nothing(editor):
    client, app, path = editor
    before = path.read_text(encoding="utf-8")
    r = await client.post(
        "/profiles/premade/add", data={"preset": "nope"}, follow_redirects=False
    )
    assert r.status_code == 303 and "does+not+exist" in r.headers["location"].replace("%20", "+")
    assert path.read_text(encoding="utf-8") == before
    assert len(app.state.config.profiles) == 2


@pytest.mark.asyncio
async def test_customizing_a_preset_fills_in_the_new_profile_form(editor):
    client, app, _ = editor
    page = await client.get(
        "/settings/profiles/new", params={"preset": "programming"}
    )
    assert page.status_code == 200
    data = _submitted(page.text)
    assert data["name"] == ["Programming"] and data["price_max"] == ["2000.0"] and data["ram_min_gb"] == ["16"]
    r = await client.post("/settings/profiles/save", data=data | {"is_new": "true"})
    assert r.status_code == 303
    assert app.state.config.get_profile("Programming").active


@pytest.mark.asyncio
async def test_profiles_pages_share_tabs(editor):
    client, _, _ = editor
    for path in ("/profiles", "/profiles/choose", "/profiles/premade"):
        r = await client.get(path)
        assert 'aria-current="page">' in r.text
        for label in ("Your profiles", "Help me choose", "Premade profiles"):
            assert label in r.text, (path, label)


# --------------------------------------------------------------------------- #
# Deal digest settings
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_digest_settings_are_saved_and_shown(editor):
    import json

    from src.services import digest

    client, app, path = editor
    page = await client.get("/settings/general")
    values = {k: v[0] for k, v in _submitted(page.text).items()}
    assert (values["digest_frequency"], values["digest_hour"]) == ("off", "8")
    assert "Next digest" not in page.text

    form = {
        **values, "digest_frequency": "weekly", "digest_weekday": "friday",
        "digest_hour": "18", "digest_deals_per_profile": "3",
    }
    r = await client.post("/settings/general", data=form, follow_redirects=False)
    assert r.status_code == 303
    d = app.state.config.notification.digest
    assert (d.frequency, d.weekday, d.hour, d.deals_per_profile) == ("weekly", "friday", 18, 3)
    assert json.loads(path.read_text())["notification"]["digest"]["weekday"] == "friday"
    # Other notification settings are kept.
    assert app.state.config.notification.max_notifications_per_run == int(
        values["max_notifications_per_run"]
    )

    app.state.storage.set_meta(digest.SENT_AT_KEY, "2026-12-11T17:05:00+00:00")
    page = await client.get("/settings/general")
    assert "Next digest: Friday " in page.text and ", 18:00." in page.text
    assert "Last sent: Friday 11 December, 18:05." in page.text
    summary = await client.get("/settings")
    assert "Weekly, Friday 18:00, 3 deals per profile" in summary.text
    assert "next: Friday " in summary.text


@pytest.mark.asyncio
async def test_bad_digest_settings_are_refused(editor):
    client, app, path = editor
    before = path.read_text(encoding="utf-8")
    for form in (
        {"digest_frequency": "hourly", "digest_hour": "8"},
        {"digest_frequency": "daily", "digest_hour": "25"},
        {"digest_frequency": "daily", "digest_deals_per_profile": "50"},
    ):
        r = await client.post("/settings/general", data=form)
        assert r.status_code == 422
        assert 'name="digest_frequency"' in r.text
    assert app.state.config.notification.digest.frequency == "off"
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_digest_note_when_alerts_are_off(storage, base_config_dict, write_config):
    base_config_dict["notification"]["enabled"] = False
    base_config_dict["notification"]["digest"] = {"frequency": "daily"}
    app = create_app(
        storage=storage, config=AppConfig.model_validate(base_config_dict),
        config_path=write_config(base_config_dict),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        page = await c.get("/settings/general")
    assert "Alerts are switched off in config.json, so no digest is sent." in page.text
    assert "Next digest" not in page.text


# --------------------------------------------------------------------------- #
# Location in the deals sidebar
# --------------------------------------------------------------------------- #


def _ad_in(storage: Storage, listing_id: str, place: str) -> None:
    now = datetime.now(timezone.utc)
    storage.upsert_listing(Listing(
        listing_id=listing_id, source="olx_ba", title=f"Laptop i5 16GB 512GB SSD {place}",
        url=f"https://www.olx.ba/detail/{listing_id}", location=place,
        price=800.0, currency="BAM", price_normalized=409.0, total_price_normalized=409.0,
        parsed_specs=ParsedSpecs(ram_gb=16, storage_gb=512, storage_type="SSD"),
        posted_at=now, first_seen_at=now, last_seen_at=now, confidence=0.9,
    ))


@pytest_asyncio.fixture()
async def located(storage, base_config_dict, write_config):
    """(client, app, path of its config.json): ads in Tuzla and Sarajevo, both
    scored, and no location set."""
    from src.services.scheduler import PipelineScheduler

    _ad_in(storage, "T1", "Tuzla")
    _ad_in(storage, "S1", "Sarajevo")
    path = write_config(base_config_dict)
    config = AppConfig.model_validate(base_config_dict)
    scheduler = PipelineScheduler(config, storage)
    await scheduler.rescore()
    app = create_app(storage=storage, config=config, config_path=path, scheduler=scheduler)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        yield c, app, path


def _listed(storage: Storage) -> set[str]:
    from src.web.deal_queries import fetch_deals

    return {d["listing_id"] for d in fetch_deals(storage, limit=None)}


def _soup(html: str):
    from bs4 import BeautifulSoup

    return BeautifulSoup(html, "html.parser")


@pytest.mark.asyncio
async def test_deals_sidebar_has_the_location_picker(located):
    client, app, _ = located
    page = _soup((await client.get("/deals?sort_by=price&order=asc&flash=old")).text)
    form = page.select_one("form#location")
    assert (form["method"], form["action"]) == ("post", "/deals/location")
    assert form.select_one('input[name="back"]')["value"] == "sort_by=price&order=asc"
    picker = page.select_one(".facets .loc-picker")
    assert (picker["data-form"], picker["data-autosave"]) == ("location", "true")
    assert picker.select_one(".loc-label").text == "All of Bosnia and Herzegovina"
    assert "is-chosen" in picker.select_one('[data-choose=""]')["class"]
    # OLX's menu: entity headings, then their cantons and regions.
    top = picker.select_one(".loc-top")
    assert [li.text for li in top.select(".loc-group")] == ["Federacija BiH", "Republika Srpska", "Brčko Distrikt"]
    assert len(top.select("[data-open]")) == 17
    region = picker.select_one('.loc-level[data-region="Regija Banja Luka"]')
    assert region.select_one(".loc-back").text == "← All regions"
    assert region.select_one('[data-choose="Regija Banja Luka"]').text == "All places in the region"
    assert [b["value"] for b in region.select(".loc-city input")][:3] == ["Banja Luka", "Čelinac", "Gradiška"]
    assert not region.select(".loc-city input[name]")  # ticks are not form fields
    for name in ("location", "location_nearby", "location_radius_km"):
        assert picker.select_one(f'[name="{name}"]')["form"] == "location"
    assert picker.select_one('[name="location_radius_km"]').has_attr("disabled")  # no place chosen
    assert _listed(app.state.storage) == {"T1", "S1"}


@pytest.mark.asyncio
async def test_location_saved_from_the_deals_page_scores_the_deals_again(located):
    import json
    from urllib.parse import unquote_plus

    client, app, path = located
    r = await client.post("/deals/location", data={
        "location": "1", "location_places": "tuzla", "location_radius_km": "30",
        "back": "sort_by=price&order=asc&q=laptop&flash=old",
    })
    assert r.status_code == 303
    target = r.headers["location"]
    assert target.startswith("/deals?sort_by=price&order=asc&q=laptop&flash=")
    assert "flash=old" not in target
    assert "Location saved: Tuzla only. The deals were scored again for it." in unquote_plus(target)
    assert json.loads(path.read_text())["location"] == {"places": ["Tuzla"], "mode": "strict", "radius_km": 30.0}
    assert app.state.scheduler.config.location.places == ("Tuzla",)
    assert _listed(app.state.storage) == {"T1"}

    page = await client.get(target)
    assert "The deals were scored again for it." in page.text
    soup = _soup(page.text)
    assert "Tuzla only" in soup.select_one(".results-head").text
    assert soup.select_one(".loc-label").text == "Tuzla"
    chosen = soup.select_one('.loc-chosen input[name="location_places"]')
    assert (chosen["value"], chosen["form"]) == ("Tuzla", "location")
    assert soup.select_one('.loc-city input[value="Tuzla"]').has_attr("checked")
    assert soup.select_one('input[name="location_radius_km"]').has_attr("disabled")  # "also within" is off
    # The message is not carried into the sort links and the sort form.
    assert all("flash" not in a["href"] for a in soup.select("a.sort-link"))
    assert not soup.select('form.head-actions input[name="flash"]')


@pytest.mark.asyncio
async def test_widening_and_narrowing_the_location(located):
    client, app, _ = located
    for form, shown in [
        ({"location_places": "Tuzla", "location_nearby": "1", "location_radius_km": "50"}, {"T1"}),
        ({"location_places": "Tuzla", "location_nearby": "1", "location_radius_km": "150"}, {"T1", "S1"}),
        ({"location_places": "Sarajevo"}, {"S1"}),  # only the place: no distance sent
        ({"location_places": ["Tuzla", "Kanton Sarajevo"]}, {"T1", "S1"}),
        ({"location_places": "Regija Banja Luka"}, set()),
        ({}, {"T1", "S1"}),  # the whole country
    ]:
        r = await client.post("/deals/location", data={"location": "1", **form, "back": ""})
        assert r.status_code == 303 and r.headers["location"].startswith("/deals?flash=")
        assert _listed(app.state.storage) == shown, form
    loc = app.state.config.location
    assert (loc.places, loc.mode, loc.radius_km) == ((), "strict", 150)


@pytest.mark.asyncio
async def test_a_region_chosen_whole_is_marked(located):
    client, _, _ = located
    await client.post("/deals/location", data={"location": "1", "location_places": "Tuzlanski kanton"})
    soup = _soup((await client.get("/deals")).text)
    assert soup.select_one(".loc-label").text == "Tuzlanski kanton"
    assert "is-chosen" in soup.select_one('[data-open="Tuzlanski kanton"]')["class"]
    assert "is-chosen" in soup.select_one('[data-choose="Tuzlanski kanton"]')["class"]
    assert not soup.select(".loc-city input[checked]")


@pytest.mark.asyncio
@pytest.mark.parametrize("form, error", [
    ({"location_places": "Zagreb", "location_radius_km": "40"}, "Unknown place 'Zagreb'; use a city"),
    ({"location_places": "Tuzla", "location_radius_km": "5000"}, "Distance: Input should be less than or equal to 1000"),
])
async def test_a_bad_location_is_refused_on_the_deals_page(located, form, error):
    client, app, path = located
    saved = path.read_text()
    r = await client.post("/deals/location", data={
        "location": "1", "location_nearby": "1", **form, "back": "q=laptop",
    })
    assert r.status_code == 422
    soup = _soup(r.text)
    assert soup.select_one(".field-error").text.startswith(error)
    assert soup.select_one(".loc-label").text == form["location_places"]  # as chosen
    assert soup.select_one('input[name="location_radius_km"]')["value"] == form["location_radius_km"]
    assert soup.select_one('input[name="q"]')["value"] == "laptop"  # the filters are kept
    assert soup.select_one('form#location input[name="back"]')["value"] == "q=laptop"
    assert soup.select_one("#filters-toggle").has_attr("checked")  # the drawer opens on phones
    assert path.read_text() == saved and app.state.config.location.places == ()
    assert _listed(app.state.storage) == {"T1", "S1"}


@pytest.mark.asyncio
async def test_a_location_change_waits_for_a_running_check(located):
    from urllib.parse import unquote_plus

    client, app, _ = located
    scheduler = app.state.scheduler
    async with scheduler._run_lock:  # a check is running
        scheduler._checking = True
        r = await client.post("/deals/location", data={"location": "1", "location_places": "Tuzla"})
        scheduler._checking = False
        assert "A check is running; the deals are scored for the new location when it ends." in unquote_plus(
            r.headers["location"]
        )
        assert _listed(app.state.storage) == {"T1", "S1"}
    await app.state.rescore_task
    assert _listed(app.state.storage) == {"T1"}


@pytest.mark.asyncio
async def test_an_unchanged_location_is_not_scored_again(located):
    from urllib.parse import unquote_plus

    client, app, _ = located
    conn = app.state.storage._require_conn()
    scores = conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
    r = await client.post("/deals/location", data={"location": "1", "location_radius_km": "50", "back": "q=x"})
    assert unquote_plus(r.headers["location"]) == "/deals?q=x&flash=Location unchanged: All of Bosnia and Herzegovina."
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == scores


@pytest.mark.asyncio
async def test_the_location_form_never_leaves_the_deals_page(located):
    client, _, _ = located
    r = await client.post("/deals/location", data={"location": "1", "back": "//evil.example/"})
    assert r.headers["location"].startswith("/deals?")


# --------------------------------------------------------------------------- #
# Hardware taken from other ads for the same laptop
# --------------------------------------------------------------------------- #


def _borrowed(storage: Storage, listing_id: str, *, exact: bool) -> None:
    now = datetime.now(timezone.utc)
    source = "another ad for the HP B9YX6ET" if exact else "3 of 5 other ads for the Lenovo 15IRH10"
    storage.upsert_listing(Listing(
        listing_id=listing_id, source="olx_ba", title=f"Laptop {listing_id} 16GB 512GB",
        price=800.0, currency="BAM", price_normalized=409.0, total_price_normalized=409.0,
        parsed_specs=ParsedSpecs(
            cpu=CpuSpecs(normalized_name="Intel Core i5-13420H", model="13420H",
                         inferred_from=source, inferred_exact=exact),
            gpu=GpuSpecs(normalized_name="NVIDIA GeForce RTX 4050 Laptop", gpu_type="dedicated",
                         is_dedicated=True, inferred_from="another ad for the HP 15-fa2082wm"),
            ram_gb=16, storage_gb=512,
        ),
        first_seen_at=now, last_seen_at=now, confidence=0.6,
    ))
    storage.save_score(ScoreResult(
        listing_id=listing_id, profile_name=PROFILE, final_score=70.0,
        filter_outcome=FilterOutcome(profile_name=PROFILE, passed=True), scored_at=now,
    ), source="olx_ba")


@pytest.mark.asyncio
async def test_the_deal_page_says_where_borrowed_hardware_comes_from(client, storage):
    _borrowed(storage, "B1", exact=False)
    _borrowed(storage, "B2", exact=True)
    page = _soup((await client.get("/deals/olx_ba/B1")).text)
    rows = {row.select_one(".slot-name").get_text(strip=True): row.get_text(" ", strip=True)
            for row in page.select("table.slots tr")}
    assert "Not named in the ad: assumed from 3 of 5 other ads for the Lenovo 15IRH10" in rows["CPU"]
    assert "not named in the ad: taken from another ad for the HP 15-fa2082wm" in rows["Graphics"]
    assert "built into the CPU" not in rows["Graphics"]
    page = _soup((await client.get("/deals/olx_ba/B2")).text)
    assert "taken from another ad for the HP B9YX6ET" in page.select_one("table.slots").get_text(" ", strip=True)


@pytest.mark.parametrize(
    ("gpu", "shown"),
    [
        (GpuSpecs(gpu_type="dedicated", is_dedicated=True, vram_gb=8), "Dedicated · 8 GB VRAM, model not stated"),
        (GpuSpecs(gpu_type="dedicated", is_dedicated=True), "Dedicated, model not stated"),
        (GpuSpecs(gpu_type="integrated", is_dedicated=False), "Integrated, model not stated"),
        (GpuSpecs(), "Not stated in the ad"),
        (GpuSpecs(normalized_name="Intel Arc 130T", gpu_type="integrated", is_dedicated=False, from_cpu=True),
         "Integrated · built into the CPU; the ad does not name it"),
        (GpuSpecs(raw="Intel Arc Graphics", normalized_name="Intel Arc 130T", gpu_type="integrated",
                  is_dedicated=False, from_cpu=True),
         "Integrated · built into the CPU; the ad says “Intel Arc Graphics”"),
    ],
)
@pytest.mark.asyncio
async def test_the_deal_page_shows_what_it_knows_of_the_gpu(client, storage, gpu, shown):
    now = datetime.now(timezone.utc)
    storage.upsert_listing(Listing(
        listing_id="G1", source="olx_ba", title="Lenovo Legion 5 16GB 512GB",
        price=1500.0, currency="BAM", parsed_specs=ParsedSpecs(gpu=gpu, ram_gb=16),
        first_seen_at=now, last_seen_at=now, confidence=0.6,
    ))
    page = _soup((await client.get("/deals/olx_ba/G1")).text)
    graphics = next(row for row in page.select("table.slots tr")
                    if row.select_one(".slot-name").get_text(strip=True) == "Graphics")
    assert shown in graphics.select("td")[1].get_text("", strip=True)


@pytest.mark.asyncio
async def test_the_deal_page_shows_the_makers_specs(client, storage):
    now = datetime.now(timezone.utc)
    source = "HP's parts list for the HP B9YX4ET"
    storage.upsert_listing(Listing(
        listing_id="M1", source="olx_ba", title="HP ProBook 4 G1i B9YX4ET 12\" 16GB",
        price=800.0, currency="BAM", price_normalized=409.0, total_price_normalized=409.0,
        parsed_specs=ParsedSpecs(
            cpu=CpuSpecs(normalized_name="Intel Core Ultra 5 225U", model="225U",
                         inferred_from=source, inferred_exact=True),
            ram_gb=8, ram_type="DDR5", storage_gb=1024, storage_type="SSD", screen_size_inches=16.0,
            catalog=CatalogCheck(
                source=source, checked=["cpu", "gpu", "ram", "storage", "screen"], taken=["cpu"],
                upgraded={"storage": ("1 TB SSD", "512 GB SSD")},
                disagreed={"ram": ("16 GB", "8 GB DDR5 5600 MT/s"), "screen": ("12″", "16″")},
                facts={"battery": "56 Wh", "screen": "RAW PANEL 16 WUXGA AG 300", "build": "plastic"},
            ),
        ),
        first_seen_at=now, last_seen_at=now, confidence=0.75,
    ))
    page = _soup((await client.get("/deals/olx_ba/M1")).text)
    rows = {row.select_one(".slot-name").get_text(strip=True): row.get_text(" ", strip=True)
            for row in page.select("table.slots tr")}
    assert f"Not named in the ad: taken from {source}" in rows["CPU"]
    assert f"The ad says 16 GB; {source} says 8 GB DDR5 5600 MT/s. The worse counts." in rows["Memory"]
    assert f"The ad says 1 TB SSD; {source} says 512 GB SSD. An upgrade: the ad's counts, at a little confidence." in rows["Storage"]
    assert "The maker's counts." in rows["Screen"] and "RAW PANEL 16 WUXGA AG 300" in rows["Screen"]
    assert "56 Wh when new" in rows["Battery"] and rows["Build"].startswith("Build plastic")
    assert f"checked against {source}" in page.select_one("#specs-h").parent.get_text(" ", strip=True)


@pytest.mark.asyncio
async def test_the_deal_page_shows_a_second_figure_the_ad_gives(client, storage):
    now = datetime.now(timezone.utc)
    storage.upsert_listing(Listing(
        listing_id="A1", source="olx_ba", title="HP 17-cp3000nm 32GB 512GB", price=900.0, currency="BAM",
        parsed_specs=ParsedSpecs(
            ram_gb=32, storage_gb=512, storage_type="SSD", also_said={"ram": "16 GB"},
            catalog=CatalogCheck(source="Icecat's catalog", taken=["ram"]),  # its type, not its size
        ),
        first_seen_at=now, last_seen_at=now, confidence=0.55,
    ))
    page = _soup((await client.get("/deals/olx_ba/A1")).text)
    rows = {row.select_one(".slot-name").get_text(strip=True): row.get_text(" ", strip=True)
            for row in page.select("table.slots tr")}
    assert "The ad also says 16 GB." in rows["Memory"]
    assert "also says" not in rows["Storage"]


@pytest.mark.asyncio
async def test_the_deal_list_marks_an_assumed_cpu(client, storage):
    _borrowed(storage, "B1", exact=False)
    _borrowed(storage, "B2", exact=True)
    page = _soup((await client.get("/deals")).text)
    cells = {}
    for row in page.select("tr"):
        link = row.select_one("a[href^='/deals/olx_ba/']")
        cpu = row.select_one("[data-label=CPU] .one-line")
        if link and cpu:
            cells[link["href"].rsplit("/", 1)[1]] = cpu
    assert cells["B1"].get_text(strip=True) == "≈ Intel Core i5-13420H"
    assert "assumed from 3 of 5 other ads" in cells["B1"]["title"]
    assert cells["B2"].get_text(strip=True) == "Intel Core i5-13420H"
    assert "taken from another ad for the HP B9YX6ET" in cells["B2"]["title"]
    assert cells["L1"].get_text(strip=True) == "Intel Core i5-8350U" and cells["L1"]["title"] == "Intel Core i5-8350U"

    compare = (await client.get("/deals/compare?id=olx_ba/B1&id=olx_ba/B2")).text
    assert "≈ Intel Core i5-13420H" in compare
