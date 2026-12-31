"""The check progress bar: the progress model, what the scheduler reports
while a check runs, and what the dashboard shows. Fully offline."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from src.config import AppConfig
from src.models.domain import AdDetails
from src.services.run_progress import STEPS, RunProgress
from src.services.scheduler import PipelineScheduler, RunResult
from src.storage.database import Storage
from src.web.app import create_app
from src.web.presenters import check_status, clock, finished_check
from tests.fakes.scheduler_fakes import FakeAdapter, make_raw_listing
from tests.unit.test_web import app, client, config, storage  # noqa: F401  (fixtures)

T0 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# The progress model
# --------------------------------------------------------------------------- #


def progress(**plan) -> RunProgress:
    return RunProgress("r1", T0, plan or {"search": (25.0, 5), "ad_pages": (150.0, 30)})


class TestRunProgress:
    def test_starts_before_any_step(self):
        snap = progress().snapshot(T0)
        assert snap["percent"] == 0 and snap["step_number"] == 0 and snap["label"] == "Starting"
        assert snap["steps"] == len(STEPS)

    def test_paced_steps_weigh_more_than_quick_ones(self):
        p = progress()
        p.start("search", 5, total_is_bound=True)
        p.advance(5)
        p.start("save")
        # search is 25 of 25 + 150 + 4 x 2 quick seconds
        assert p.fraction == pytest.approx(25 / 183)

    def test_never_goes_back_when_steps_turn_out_shorter(self):
        p = progress()
        seen = []

        def look():
            seen.append(p.fraction)

        p.start("search", 5, total_is_bound=True)
        look()
        p.advance()
        look()
        p.advance()
        look()
        p.start("save")  # only 2 of up to 5 pages were needed
        look()
        p.start("ad_pages", 10)  # 10 ads, not 30
        look()
        for _ in range(4):
            p.advance()
            look()
        p.drop(6)  # blocked: the rest will not be read
        look()
        for key in ("scoring", "alerts"):
            p.start(key)
            look()
        assert seen == sorted(seen)
        assert seen[-1] > 0.8

    def test_skipped_steps_count_as_done_without_weight(self):
        p = progress()
        p.start("scoring")  # search, save and ad pages never ran
        snap = p.snapshot(T0)
        assert snap["step_number"] == 4 and snap["label"] == "Scoring"
        assert p.fraction == 0.0  # all the weight left is in steps still to do

    def test_detail_text(self):
        p = progress()
        p.start("search", 5, total_is_bound=True)
        assert p.snapshot(T0)["detail"] == ""
        p.advance()
        assert p.snapshot(T0)["detail"] == "1 page read"
        p.advance()
        assert p.snapshot(T0)["detail"] == "2 pages read"  # never "2 of 5": 5 is only a limit
        p.start("ad_pages", 12)
        p.advance(3)
        assert p.snapshot(T0)["detail"] == "3 of 12"
        p.start("scoring")
        assert p.snapshot(T0)["detail"] == ""

    def test_starting_the_current_step_again_sets_its_total(self):
        p = progress()
        p.start("scoring")
        p.start("scoring", 40)
        p.advance(10)
        assert p.snapshot(T0)["detail"] == "10 of 40"

    def test_elapsed(self):
        assert progress().snapshot(T0 + timedelta(seconds=75))["elapsed_seconds"] == 75


# --------------------------------------------------------------------------- #
# The scheduler reports progress during a real run
# --------------------------------------------------------------------------- #


class SteppingAdapter(FakeAdapter):
    """A source that records the scheduler's progress at each request."""

    reads_ad_pages = True

    def __init__(self, *args, seen: list, sched_ref: list, **kw):
        super().__init__(*args, **kw)
        self.seen, self.sched_ref = seen, sched_ref

    def _look(self):
        self.seen.append(self.sched_ref[0].progress_snapshot())

    async def fetch_raw_listings(self, *args, plan=None, **kw):
        for _ in range(2):
            self._look()
            plan.page_read()
        self._look()
        return await super().fetch_raw_listings(*args, plan=plan, **kw)

    async def fetch_ad_details(self, listing_id, url):
        self._look()
        return AdDetails(source="olx_ba", listing_id=listing_id, attributes={}, fetched_at=T0)


def scheduler_with(base_config_dict, storage, adapter, sched_ref):
    data = copy.deepcopy(base_config_dict)
    data["sources"][0].update({"delay_between_requests_seconds": 5, "ad_pages_per_run": 30})
    data["profiles"] = [{
        "name": "Best Value Laptop", "active": True,
        "filters": {"price_min": 1000, "price_max": 2500},
        "weights": {"price_value": 50, "cpu_score": 50},
    }]
    sched = PipelineScheduler(AppConfig.model_validate(data), storage,
                              adapter_factory=lambda sc: adapter, now_fn=lambda: T0)
    sched_ref.append(sched)
    return sched


def raw(listing_id: str, title: str, hours_old: float):
    r = make_raw_listing(listing_id, title, 1500, cpu=None)
    r.fields["posted_text"] = (T0 - timedelta(hours=hours_old)).isoformat()
    return r


@pytest.mark.asyncio
async def test_progress_follows_the_run_and_clears_after_it(base_config_dict, tmp_path):
    st = Storage(tmp_path / "p.db")
    seen: list = []
    ref: list = []
    adapter = SteppingAdapter(listings=[raw("A1", "HP Core 7", 1), raw("A2", "Dell Core 5", 2)],
                              seen=seen, sched_ref=ref)
    sched = scheduler_with(base_config_dict, st, adapter, ref)
    try:
        result = await sched.run_once()
    finally:
        st.close()

    steps = [(s["step"], s["detail"]) for s in seen]
    assert steps == [
        ("search", ""), ("search", "1 page read"), ("search", "2 pages read"),
        ("ad_pages", "1 of 2"), ("ad_pages", "2 of 2"),
    ]
    percents = [s["percent"] for s in seen]
    assert percents == sorted(percents) and percents[-1] < 100
    assert all(s["run_id"] == result.run_id for s in seen)
    assert sched.progress is None and sched.progress_snapshot() is None
    assert (sched.last_result.run_id, sched.last_result.ad_pages_read) == (result.run_id, 2)
    assert result.profile_results and not sched.last_result.profile_results  # a check's ads take much memory


@pytest.mark.asyncio
async def test_an_overlapping_run_does_not_replace_the_last_result(base_config_dict, tmp_path):
    st = Storage(tmp_path / "p.db")
    ref: list = []
    adapter = FakeAdapter(listings=[])
    sched = scheduler_with(base_config_dict, st, adapter, ref)
    fetch, answered = adapter.fetch_raw_listings, asyncio.Event()

    async def slow_fetch(**kw):
        await answered.wait()
        return await fetch(**kw)

    try:
        first = await sched.run_once()
        adapter.fetch_raw_listings = slow_fetch
        going = asyncio.create_task(sched.run_once())
        await asyncio.sleep(0)
        skipped = await sched.run_once()
        assert sched.last_result.run_id == first.run_id
        answered.set()
        second = await going
    finally:
        st.close()
    assert skipped.status == "skipped"
    assert sched.last_result.run_id == second.run_id


# --------------------------------------------------------------------------- #
# What the dashboard shows
# --------------------------------------------------------------------------- #


def result(status="success", **kw) -> RunResult:
    kw.setdefault("raw_listings_fetched", 144)
    kw.setdefault("new_listings", 96)
    kw.setdefault("price_drops", 1)
    kw.setdefault("ad_pages_read", 25)
    kw.setdefault("notifications_sent", 5)
    return RunResult(run_id="r9", started_at=T0, finished_at=T0 + timedelta(seconds=151), status=status, **kw)


class TestPresenters:
    @pytest.mark.parametrize(("seconds", "text"), [(0, "0:00"), (9, "0:09"), (72, "1:12"), (3601, "60:01"), (None, "0:00")])
    def test_clock(self, seconds, text):
        assert clock(seconds) == text

    def test_finished_summary(self):
        done = finished_check(result())
        assert done["title"] == "Check finished" and done["level"] == "ok" and done["duration"] == "2:31"
        assert done["summary"] == "144 fetched · 96 new · 1 price drop · 25 ad pages read · 5 alerts sent"

    def test_problems_are_counted_and_no_ad_pages_left_out(self):
        done = finished_check(result("partial", ad_pages_read=0, errors=["x", "y"]))
        assert done["title"] == "Check finished with warnings" and done["level"] == "warn"
        assert done["summary"].endswith("5 alerts sent · 2 problems, see Logs")
        assert "ad page" not in done["summary"]

    def test_failed_check_says_why(self):
        done = finished_check(result("failed", errors=["fatal: database is locked"]))
        assert done["title"] == "Check failed" and done["level"] == "err"
        assert done["summary"] == "fatal: database is locked"

    def test_no_scheduler(self):
        assert check_status(None) == {"running": False, "progress": None, "last": None}


class RunningScheduler:
    """A scheduler in the middle of reading ad pages."""

    is_running = True
    active_run_id = "r1"
    last_result = None
    loop = None

    def progress_snapshot(self):
        return {"run_id": "r1", "started_at": T0.isoformat(), "elapsed_seconds": 72, "step": "ad_pages",
                "label": "Reading ad pages", "detail": "7 of 30", "step_number": 3, "steps": 6, "percent": 41}


@pytest.mark.asyncio
async def test_status_json_while_running(storage, config):
    app = create_app(storage=storage, config=config, scheduler=RunningScheduler())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        data = (await c.get("/pipeline/status")).json()
    assert data["running"] is True and data["is_running"] is True and data["active_run_id"] == "r1"
    assert data["progress"]["detail"] == "7 of 30" and data["progress"]["elapsed"] == "1:12"
    assert data["strip"]["monitor"] == "Checking now" and data["strip"]["monitor_on"] is True
    assert data["strip"]["last_run"] is None and data["strip"]["next_check"] == ""


@pytest.mark.asyncio
async def test_status_json_carries_the_last_run_for_the_strip(storage, config):
    from src.models.domain import RunLogEntry

    storage.log_run(RunLogEntry(started_at=T0, finished_at=T0, status="partial", listings_new=7))
    app = create_app(storage=storage, config=config, scheduler=None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        strip = (await c.get("/pipeline/status")).json()["strip"]
    assert strip["last_run"]["status"] == "partial" and strip["last_run"]["level"] == "warn"
    assert strip["last_run"]["new"] == 7 and strip["last_run"]["when"]


@pytest.mark.asyncio
async def test_pages_show_the_bar_while_a_check_runs(storage, config):
    app = create_app(storage=storage, config=config, scheduler=RunningScheduler())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        for path in ("/", "/deals", "/logs"):
            html = (await c.get(path)).text
            assert 'id="check-progress" data-run-id="r1">' in html  # not hidden
            assert 'role="progressbar"' in html and 'aria-valuenow="41"' in html
            assert "Reading ad pages" in html and "7 of 30" in html and "1:12" in html
            assert "Checking…</button>" in html and "data-run-button disabled" in html
            assert "check-progress.js?v=" in html


@pytest.mark.asyncio
async def test_bar_is_hidden_between_checks(client):
    html = (await client.get("/")).text
    assert 'id="check-progress" data-run-id="" hidden>' in html
    assert ">Run Check</button>" in html


@pytest.mark.asyncio
async def test_a_check_started_from_the_page_runs_in_the_background(storage, config):
    release = asyncio.Event()

    class SlowScheduler:
        def __init__(self):
            self._run_lock = asyncio.Lock()
            self.active_run_id = None

        async def run_once(self):
            async with self._run_lock:
                await release.wait()

    sched = SlowScheduler()
    app = create_app(storage=storage, config=config, scheduler=sched)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://x") as c:
        r = await c.post("/pipeline/run", headers={"referer": "http://x/deals"}, follow_redirects=False)
        assert r.headers["location"] == "/deals"  # answered while the check still runs
        assert (await c.get("/pipeline/status")).json()["running"] is True
        again = await c.post("/pipeline/run", headers={"referer": "http://x/deals"}, follow_redirects=False)
        assert "already+running" in again.headers["location"]
        release.set()
        await app.state.check_task
        assert (await c.get("/pipeline/status")).json()["running"] is False
