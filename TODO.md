# TODO

Open tasks in order of importance, most important first. Finished tasks are under [Done](#done).

## 1. Remove Telegram

- [ ] Remove Telegram entirely: the channel and everything that exists only for it. Not a refactor.
  - `src/services/notification_service.py`: Telegram delivery and its credentials lookup, the HTTP client handling (`_get_client`, `_maybe_async_cm`, `_default_http_client_factory`), and the fake Telegram transport that production code switches to when it detects pytest (`_is_offline_test_environment`, `_OfflineTelegramTransport`).
  - With the console as the only channel, the notifier needs no async path. Replace `notify` (it returns either a result or a coroutine), its aliases `send` / `send_batch` / `notify_all_async` and `_dispatch_sync` with one entry point, and have the scheduler call it directly instead of trying four method names (`src/services/scheduler.py:1529-1539`).
  - `src/config.py`: `TelegramChannelConfig`, `"telegram"` among the channels, and the missing-credentials warning. `config.json`: the `telegram` section and channel. Decide whether a config that still has a `telegram` key fails with a clear error or is ignored.
  - `requirements.txt`: `python-telegram-bot` (never imported).
  - The settings page's Telegram panel (`src/web/routes/settings.py`, `src/web/templates/settings.html`), the README (setup, notifications, the troubleshooting row), the Telegram comments in `src/utils/formatters.py` and `src/utils/logger.py`, and the Telegram tests (`test_notification_service.py`, `test_digest.py`, `test_config.py` and others).
  - Afterwards, alerts and the digest only print to the console and the log file.

## 2. Bugs

- [ ] Two tests fail because they read the live `config.json`, which the dashboard rewrites (`tests/unit/test_config.py:26-31, 251-255`; with the interval set to 30 in the dashboard: 2 failed, 1127 passed). Point the `repo_config_path` fixture at a copy in `tests/fixtures/config.json`.
- [ ] Two processes can run checks at the same time. The run lock is an `asyncio.Lock` (`src/services/scheduler.py:351`), which only works inside one process, so `python main.py` plus `python main.py --web-only` (which also gets a scheduler, `main.py:113`) can both check OLX at once, doubling the requests. Profile edits made in the web process never reach the loop process, and its next check retires the new profile's scores (`retire_other_profiles`). Fix: an `fcntl.flock` lock file next to the database around `run_once` and `rescore`, skipping the check while another process holds it; and say in the README that settings changes reach a running loop only with `--with-web`.
- [ ] Run Check drops repeated filters: `dict(parse_qsl(...))` in `src/web/routes/pipeline.py:35` keeps only the last value of each parameter, so `/deals?ram=le8&ram=12-16` comes back as `/deals?ram=12-16`. Keep the list of pairs instead.

## 3. Deal quality

- [ ] New ads in a low budget may now score too well (a follow-up to the market price score, see Done → Scoring). New laptops with a given CPU usually ask far more than used ones (median about 1,750 BAM for a Ryzen 5 5625U class with 16 GB / 512 GB, against about 890 BAM used), so the few new ones under a 1,000 BAM limit all look like bargains: in Programming they went from 1 to 11 of the top 20, from 44 of its 260 ads. Partly true, partly what the model can't see (cheaper chassis, screen, brand line). Screen size and OS are rarely stated (OS in 22% of ads), so they can't tell it yet.
- [ ] Many listings have an unknown CPU. Find it for all, or almost all, of them:
  - [x] from the listing itself (title);
  - [x] from the "karakteristike" (characteristics) tab or the description of the ad, which often name the CPU when the title doesn't;
  - [x] from the laptop model named in the listing. (Taken from other ads for the same exact code or model line, `src/services/model_inference.py`: 589 of the 1,341 active ads with no CPU model got one in December 2026.)
- [ ] Search each active profile's budget separately. One search from the lowest to the highest budget wastes pages when budgets are far apart, and OLX's 50-page limit may then not reach back far enough.
- [ ] Detect reposted and duplicate ads (shops post the same laptop several times); the fingerprint code exists, so group the copies on the dashboard.
- [ ] Decide how to treat promoted ads. The PRD says they shouldn't count as normal deals, but about a quarter of in-budget ads are promoted shop ads.

## 4. Code health

- [ ] The "don't alert twice" rule is in two places, with different rules. The scheduler skips any ad already alerted under any profile, and its look-alike duplicates (`src/services/scheduler.py:1497-1510`); the notifier checks again, per profile (`src/services/notification_service.py:309-390`). The scheduler's stricter rule always runs first, so the notifier's check never changes anything, yet the README describes the per-profile rule. Keep the scheduler's rule, cut `_should_send` down to the "notifications enabled" check, and fix the README. (Easier once Telegram is gone.)
- [ ] The scheduler checks whether a storage method exists before calling it, in 24 places (`getattr(self.storage, "held_alerts", None)` …), so that the partial `DictStorage` test fake works. A renamed method then turns its feature off without a warning: rename `held_alerts` and owed alerts are never sent, while the tests on `DictStorage` still pass. Call the methods directly and use the real `Storage(tmp_path)` in those tests (`test_scheduler.py` already does in 36 places).

## 5. Cleanup

- [ ] Delete the unused sync HTTP path and converters, which only tests call: `guarded_get`, the sync `client`, `reset_run_state`, `to_domain` and its lazy `RawListingDomain` import (`src/sources/base.py`); the `@rate_limit` decorator, `acquire_sync` and the sync `with` support (`src/utils/rate_limit.py`); the domain `RawListing` (`src/models/domain.py:96`) and the parser branch that reads it. About 210 lines.
- [ ] Delete the empty scaffold files: `src/main.py` (it only raises `NotImplementedError`), `src/api/`, `src/adapters/`, `src/services/parser.py`, `src/services/notifier.py`, `src/models/listing.py`, `src/models/profile.py`, `src/models/score.py`. Drop `api/` and `notifier.py` from the README's file tree.
- [ ] Delete unused functions and options: `run_pipeline_once` (`src/services/scheduler.py:1646`), the scheduler's `profile_modes` / `default_mode` options (never passed), `Storage.last_notification_at`, `Storage.top_scores` (only tests call it), and the `/run-check` route alias (nothing posts to it).
- [ ] Drop the `requests` and `lxml` dependencies: only `scripts/update_benchmarks.py` uses them, and `httpx.Client` and BeautifulSoup's built-in `"html.parser"` do the same.
- [ ] Remove the scratch files from the project folder (`diagnose_*.py`, `probe_*.html`, `extract_card.py`, `test_nuxt_parser_v2.py`).

## 6. Features and speed

- [ ] In "Strict" location mode, filter by place on OLX itself (its search accepts `cities` / `canton`).
- [ ] The pre-check that skips ad pages now rules out 28% of them instead of 52%: until the page names the hardware, any price may turn out a bargain. A best case that keeps a CPU the title names in part (an "i5" stays an i5) would rule out more.
- [ ] Try a shorter delay for ad pages than for search pages (for example 2–3 seconds), watching for blocks. (Needs testing against OLX over some days: a block stops the source for hours.)
- [ ] Show where the scan of older pages is and when it last started over.
- [ ] Make `max_pages`, `older_pages_per_run` and the request delay editable on the settings page.
- [ ] Have the app in multiple languages (English and Serbian): the dashboard, alerts and the digest, with the language chosen in the settings. (Only score explanations have a language setting so far: `scoring.explanation_language`, `en` or `rs`.)

## 7. Someday

- [ ] Full spec lookup by the exact laptop model (from the title or description, if given). If that works, also score things that come with the laptop, such as battery life and screen quality. (Blocked: needs an online catalog. Icecat's open API answered no tried code without an account, and Lenovo PSREF refuses scripted requests.)
- [ ] Read ad pages between checks: a separate paced job that reads a few every minute, so a check itself only searches, scores and alerts. (Probably not needed now: alerts no longer wait for older ads' pages, and the time cap keeps checks short. A second job would also share OLX's pace with the checks.)

## Done

### Storage

- [x] Make storage writes that belong together atomic. The connection runs in autocommit mode, so `with self._lock, conn:` opened no transaction: a listing row could be saved while its price history failed, and the next check then never alerted the ad as new. (Every write now goes through `Storage._tx()`, `BEGIN IMMEDIATE` … `COMMIT`, or `ROLLBACK` on error, in `src/storage/database.py`; tested in `tests/unit/test_storage.py::TestAtomicWrites`.)

### Scoring

- [x] A listing with 0% confidence must never be at the top of the list, or anywhere near it.
- [x] Integrated GPUs are not all the same: score them by the actual model, not as one "integrated" class.
- [x] Judge RAM by its type (DDR4, DDR5 or other) and, to a lesser extent, by its speed (MT/s).
- [x] Within any budget the cheapest ads won, even over a dearer ad in the same budget with clearly better hardware. (The price score was a straight line across the profile's budget, so it spanned 0–100 in any budget while hardware scores differ far less there. Now two thirds of it compare the price with what ads with the same hardware ask, learnt each check from the stored ads, `src/services/market_price.py`, and one third is still the budget line. On December 2026 data, in Programming (500–1000 BAM) the top 20 went from 18 cheapest-third ads and none from the dearest third to 7 and 10; an i5-13500H at 900 BAM went from 116th to 11th.)

### Hardware detection

- [x] Find the GPU the same way as the CPU (see 3. Deal quality). (Title, characteristics and description: done. The laptop model: a dedicated GPU from other ads for the same exact code, built-in graphics from the CPU taken from other ads.)

### Profiles

- [x] Add more premade profiles (custom profiles stay). (Ten in a catalog, `src/services/profile_presets.py`; adding one copies it into the config.)
- [x] Give users a simpler way to choose from the premade profiles, for example a survey tab that asks what matters to them. (Profiles → Help me choose: use, budget, priority.)

### Alerts

- [x] Deals cut by the per-run alert cap (5) are never sent later, because only new listings are alerted. Send them in a later run, or send one summary message. (They are held and sent by later checks while they still qualify; so are alerts no channel could deliver.)
- [x] A daily or weekly digest of the best deals still listed. (Settings → General → Deal Digest: daily or weekly, at a chosen hour, each active profile's best deals; off by default.)

### Fetching

- [x] For in-budget ads with missing specs, read the ad page itself (the "karakteristike" data is only there), paced, one request per ad.

### Speed

Where a check's time goes: about 3 search pages and the ad pages, 5 seconds apart. Ad pages were most of it (up to 2.5 minutes); they now get at most 60 seconds, so a check takes about 70 seconds while stored ads are being read, and about 15–40 seconds after that, depending on how many new ads need their page read.

- [x] Don't read an ad's page when the ad already shows it can't be a deal: even with the best CPU and GPU, it fails a profile's filters on what it states (RAM, storage, age...) or stays under every profile's alert score. On December 2026 data this rules out 40% of the page reads.
- [x] Cap the time a check spends on ad pages (for example 60 seconds) instead of only their number, or lower `ad_pages_per_run` from 30, so a check stays short while the backlog of stored ads is read over more checks. (`ad_page_seconds_per_run`, default 60.)
- [x] Send alerts before reading ad pages, so a new deal is not held up by up to 30 page reads (the ad page then refines the score on the next check). (Done for older ads' pages. New ads' pages still come first: an ad is alerted as new only in the check that first sees it, so reading its page later would lose the alert.)
- [x] Re-read the specs of stored ads only when the parser has changed (keep a parser version); every check now re-parses all of them, about 2.5 seconds for 1,500 ads. (A fingerprint of the spec-reading code is kept in the database.)
- [x] Name the CPU and GPU from the laptop model code in the title (for example a Lenovo part number such as "83K101HVHV" stands for one exact configuration), so fewer ads need their page read at all. (When another ad names the hardware for the same code; a CPU assumed from the model line still has its page read.)
- [x] Use one HTTP connection for a check's search and ad pages instead of a new client for each, saving a connection setup.

### Data quality

- [x] Ignore placeholder attributes such as "SSD kapacitet: 100 gb" that many shop ads carry. (Also drives under 32 GB, an HDD no larger than the SSD, and the screen ranges "više od 19" / "manje od 10.1". On December 2026 data it changes the specs of 80 of 2,078 active ads.)

### Dashboard and settings

- [x] A progress bar for the check in progress: which step it is on (searching, reading ad pages, scoring, alerting) and how far along.
- [x] Price history chart per listing (the data is already stored).

### Housekeeping

- [x] Add `*.db.bak` to `.gitignore` so database backups can't be committed by accident.
