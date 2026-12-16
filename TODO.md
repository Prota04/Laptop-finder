# TODO

Open tasks in order of importance, most important first. Finished tasks are under [Done](#done).

## 1. Bugs

- [ ] Stopping the app during a check loses the new-deal alerts of every ad that check saved. A check saves the ads it found, then reads new ads' pages, scores and alerts, and an ad is alerted as new only in the check that first saves it. On 16 December 2026 a check at 13:19 saved 74 new ads, read 4 of their pages and stopped at 13:19:50 as the app closed (the next check ran at 21:20). Nothing was scored or alerted, and the next check counted none of the 74 as new. 7 of them now score above the alert score of 70 in Programming and were never alerted, among them a Legion Pro 5 with an RTX 5060 (81.1) and the [Lenovo Legion 7 16AGP11](https://olx.ba/artikal/lenovo-legion-7-16agp11-ryzen-ai-9-hx-47032gb1tb16-wqxga-oled-80675407) (73.4). Keep an ad new until a check that saw it gets through the alerts step, not only until it's saved. The stopped check also looks like a good one: `app.log` says it "finished status=success", as `_run_guarded` (`src/services/scheduler.py`) catches `Exception` and the cancellation is not one. It's missing from the run history (`run_logs`), probably because the database was already closed when `_finalize` wrote to it. Record it as interrupted.
- [ ] An ad whose page isn't read in the check that first sees it can wait a long time for it, and meanwhile it has had its one chance at a new-deal alert without what the page says. A check reads about 12 ad pages (the 60 seconds of `ad_page_seconds_per_run` at one page every 5 seconds; the 30 of `ad_pages_per_run` is never reached): new ads' pages first, then older ads' with what's left, each newest posted first (`_ad_page_phase`). The ads a busy or stopped check leaves over join the older ads' queue behind every newer ad still waiting. On 16 December 2026 at 22:00, 979 ads waited (1,182 before the pre-check). The Legion 7 above, whose description names its GPU, was 82nd after two checks; 14 of the 116 new ads at 21:20 were still waiting too. Read first the ads that missed their new-ad page read, or order the queue by how much the page could change the outcome (the pre-check's best-case score) rather than by posting time, and allow a bigger budget when many ads are new, as after the app was off. Reading every ad's page would not fix this on its own: it lengthens the queue the same pages come from. It would cost about 5.3 hours of requests to catch up on the 3,792 active ads never read (316 checks at 12 pages), then 25–38 minutes a day for the 300–450 ads first seen each day; after an absence, alerts would wait for all new ads' pages (116 ads at 21:20: about 10 minutes).

## 2. Deal quality

- [ ] Many listings have an unknown CPU. Find it for all, or almost all, of them:
  - [x] from the listing itself (title);
  - [x] from the "karakteristike" (characteristics) tab or the description of the ad, which often name the CPU when the title doesn't;
  - [x] from the laptop model named in the listing. (Taken from other ads for the same exact code or model line, `src/services/model_inference.py`: 589 of the 1,341 active ads with no CPU model got one in December 2026.)
  - [x] from the maker's catalog, by the exact code (see Done → Hardware detection). Left in December 2026: 872 of 3,943 ads (22%) had no CPU model, most naming only a model line (238) or nothing a catalog could look up (382).
- [ ] Score what comes with the laptop, such as battery life and screen quality, from the maker's catalog. (Each ad checked against the maker's specs keeps their battery, screen, build and weight in `parsed_specs.catalog.facts`, as the catalog words them, and the deal page shows them; see Done → Hardware detection.)
- [ ] Decide whether a plain "Integrisana" (integrated) should still outweigh a dedicated GPU the description names. One active ad in December 2026 ticks only "Integrisana" for an Acer Nitro V ANV16-42, and its description's RTX 5050 is right (another ad for the same model ticks both); `_pick_gpu` (`src/services/listing_parser.py`) disbelieves it.

## 3. Code health

- [ ] The scheduler checks whether a storage method exists before calling it, in 24 places (`getattr(self.storage, "held_alerts", None)` …), so that the partial `DictStorage` test fake works. A renamed method then turns its feature off without a warning: rename `held_alerts` and owed alerts are never sent, while the tests on `DictStorage` still pass. Call the methods directly and use the real `Storage(tmp_path)` in those tests (`test_scheduler.py` already does in 36 places).

## 4. Cleanup

- [ ] Delete the unused sync HTTP path and converters, which only tests call: `guarded_get`, the sync `client`, `reset_run_state`, `to_domain` and its lazy `RawListingDomain` import (`src/sources/base.py`); the `@rate_limit` decorator, `acquire_sync` and the sync `with` support (`src/utils/rate_limit.py`); the domain `RawListing` (`src/models/domain.py:96`) and the parser branch that reads it. About 210 lines.
- [ ] Delete the empty scaffold files: `src/main.py` (it only raises `NotImplementedError`), `src/api/`, `src/adapters/`, `src/services/parser.py`, `src/services/notifier.py`, `src/models/listing.py`, `src/models/profile.py`, `src/models/score.py`. Drop `api/` and `notifier.py` from the README's file tree.
- [ ] Delete unused functions and options: `run_pipeline_once` (`src/services/scheduler.py:1627`), the scheduler's `profile_modes` / `default_mode` options (never passed), `Storage.last_notification_at`, `Storage.top_scores` (only tests call it), and the `/run-check` route alias (nothing posts to it).
- [ ] Drop the `requests` and `lxml` dependencies: only `scripts/update_benchmarks.py` uses them, and `httpx.Client` and BeautifulSoup's built-in `"html.parser"` do the same.
- [ ] Remove the scratch files from the project folder (`diagnose_*.py`, `probe_*.html`, `extract_card.py`, `test_nuxt_parser_v2.py`).

## 5. Features and speed

- [ ] In "Strict" location mode, filter by place on OLX itself (its search accepts `cities` / `canton`).
- [ ] The pre-check that skips ad pages now rules out 28% of them instead of 52%: until the page names the hardware, any price may turn out a bargain. A best case that keeps a CPU the title names in part (an "i5" stays an i5) would rule out more.
- [ ] Try a shorter delay for ad pages than for search pages (for example 2–3 seconds), watching for blocks. (Needs testing against OLX over some days: a block stops the source for hours.)
- [ ] Show where the scan of older pages is and when it last started over.
- [ ] Make `max_pages`, `older_pages_per_run` and the request delay editable on the settings page.
- [ ] Have the app in multiple languages (English and Serbian): the dashboard, alerts and the digest, with the language chosen in the settings. (Only score explanations have a language setting so far: `scoring.explanation_language`, `en` or `rs`.)

## 6. Someday

- [ ] Search each active profile's budget separately. One search from the lowest to the highest budget wastes pages when budgets are far apart, and OLX's 50-page limit may then not reach back far enough. (Parked in December 2026: the active budgets overlap into one range, 150–2,500 KM, so nothing is wasted, and the logs never show the 50-page limit. 50 pages hold about 6 days of ads in that range, so it matters only after the app is off for longer. Worth it once budgets have a gap: merge overlapping ones and search each range, keeping a scan position per search.)
- [ ] Read ad pages between checks: a separate paced job that reads a few every minute, so a check itself only searches, scores and alerts. (Probably not needed now: alerts no longer wait for older ads' pages, and the time cap keeps checks short. A second job would also share OLX's pace with the checks.)

## Done

### Storage

- [x] Make storage writes that belong together atomic. The connection runs in autocommit mode, so `with self._lock, conn:` opened no transaction: a listing row could be saved while its price history failed, and the next check then never alerted the ad as new. (Every write now goes through `Storage._tx()`, `BEGIN IMMEDIATE` … `COMMIT`, or `ROLLBACK` on error, in `src/storage/database.py`; tested in `tests/unit/test_storage.py::TestAtomicWrites`.)

### Scoring

- [x] A listing with 0% confidence must never be at the top of the list, or anywhere near it.
- [x] Integrated GPUs are not all the same: score them by the actual model, not as one "integrated" class.
- [x] Judge RAM by its type (DDR4, DDR5 or other) and, to a lesser extent, by its speed (MT/s).
- [x] Within any budget the cheapest ads won, even over a dearer ad in the same budget with clearly better hardware. (The price score was a straight line across the profile's budget, so it spanned 0–100 in any budget while hardware scores differ far less there. Now two thirds of it compare the price with what ads with the same hardware ask, learnt each check from the stored ads, `src/services/market_price.py`, and one third is still the budget line. On December 2026 data, in Programming (500–1000 BAM) the top 20 went from 18 cheapest-third ads and none from the dearest third to 7 and 10; an i5-13500H at 900 BAM went from 116th to 11th.)
- [x] Check whether new ads in a low budget score too well. (Partly. The price model didn't know the laptop line: new budget-line ads (Aspire, Vivobook, HP 250/255, V15) came out 12% under their market and new business ones (ThinkPad, ProBook, Yoga...) 12% over it. The fit now reads the line from the title, `src/services/market_price.py`: every line within 2%, typical miss ±22% → ±20%; in Best Value new budget-line ads fell about 126 places on average. New ads still hold 12 of Programming's top 20: they ask well under new laptops of the same line and hardware. A shift per exact model line (`laptop_models`) would narrow the miss to ±18% but barely moves the top 20 (12 → 9).)

### Hardware detection

- [x] Look the hardware up by the exact laptop model in the maker's catalog: HP PartSurfer for HP codes, Icecat's open catalog for Lenovo, ASUS and Acer (needs a free account's username in `catalog.icecat_username`). (`src/sources/spec_catalog.py`; at most 10 codes a check, every answer kept. In December 2026, 252 of the 872 ads with no CPU model named an exact code; Icecat knew 49 of the 134 Lenovo, ASUS and Acer codes, HP's coverage was tried on one code. The rest name only a model line or nothing.)
- [x] Look up every ad that names an exact model code in the maker's catalog, not only those with no CPU, and compare the ad with it part by part: CPU, graphics, memory, storage and screen size. (`src/services/catalog_check.py`. A part the ad leaves out is completed; on a part they disagree on the worse counts and confidence drops by half of what a missing part costs, except that more memory or storage in the ad is an upgrade, which counts at a quarter of that; the screen is the maker's. HP's parts list now also gives the memory, the drive, the panel, the case and a dedicated GPU from the system board; HP model names such as "15-fd0127dx" are no longer asked, as PartSurfer knew none of 17. In a December 2026 re-score with a sample's answers, 322 ads were checked, 196 of them MacBooks.)
- [x] Decide whom to trust when the maker's catalog and the ad disagree. (In a December 2026 sample of 126 codes they disagreed on the memory size in 11 of 84 ads and the storage in 10 of 75, the ad saying more in 7 and 9 of them: mostly shops that upgraded the laptop and say so ("CW5W8EAW/16GB", "C86LSET/1TB"). So more memory or storage in the ad is an upgrade: the ad's counts, at a quarter of the confidence a missing part costs, as they still disagree. Less, and any other part they disagree on, is still the worse of the two at half the confidence a missing part costs: CPU 2 of 73 (near-identical chips), graphics and memory type never; the screen, 5 of 76 each the ad misread, is the maker's. On the live database copy, its 16 upgrades (7 memory, 9 storage) cost 3.75 points each instead of 7.5. Each check logs the counts.)
- [x] Add Apple MacBooks, as the catalogs cover only HP, ASUS, Lenovo and Acer. (Every Apple-silicon model, `src/services/macbooks.py`, from Apple's tech specs and Wikipedia's tables: the model is told from Air, Pro or Neo, the chip, the size and the year, and what all the models that fit share is used. A "MacBook Neo" now takes its A18 Pro and 8 GB as known rather than assumed. Intel MacBooks are left out: one model came with several CPUs.)
- [x] Find the GPU the same way as the CPU (see 2. Deal quality). (Title, characteristics and description: done. The laptop model: a dedicated GPU from other ads for the same exact code, built-in graphics from the CPU taken from other ads.)
- [x] Teach the spec reader Apple's M6 (the November 2026 MacBook Pro 14). (`_APPLE_RE` in `src/services/spec_normalizer.py`. PassMark already listed its CPU: 35,687 over 107 samples, above the Ryzen AI 9 HX 370, so 100. Its GPU, which PassMark doesn't list, is 48.4: the M5's 40.7 moved by Geekbench's Metal averages, M6 89,357 against M5 72,805 (+23%; single reviews say 18–34%). In December 2026 two stored ads named it, the MacBook Pro 14 and a Mac mini; neither had a CPU before.)
- [x] Ads whose graphics type ("Vrsta grafičke") is "Integrisana + Zasebna" (integrated + dedicated) lost the GPU their description names, and their page said Graphics: "Not stated in the ad", for example the [Lenovo Legion 5](https://olx.ba/artikal/lenovo-legion-5-zadnja-cijena-82096928) with an RTX 4060. (Only a plain "Integrisana" now means integrated only; `parse_specs` in `src/services/listing_parser.py` took any type starting with "integr" so. The deal page shows what it knows of a GPU it cannot name, "Dedicated · 8 GB VRAM, model not stated" (or "Integrated, model not stated": 939 active ads whose CPU is unknown), instead of "Not stated in the ad". The spec reader knows the RX 540X-580X, and an RX 540X takes the benchmark of the RX 540 it renames. Re-reading the stored ads with their pages in December 2026 (4,479 of the 4,493; the other 14 are expired and keep no listing) named the GPU of 13 active ads, all "Integrisana + Zasebna", and changed nothing else: 12 from the description (RTX 2050 to 5060, Quadro P3200, T2000 and M600M, GTX 950 and 960M; the Legion 5 is now an RTX 4060 Laptop with 8 GB) and an HP EliteBook 850 G5's RX 540X, read before as the Intel UHD 620. Active ads with a dedicated GPU and no name went from 79 to 67, those with their VRAM from 9 to 4.)

### Profiles

- [x] Add more premade profiles (custom profiles stay). (Ten in a catalog, `src/services/profile_presets.py`; adding one copies it into the config.)
- [x] Give users a simpler way to choose from the premade profiles, for example a survey tab that asks what matters to them. (Profiles → Help me choose: use, budget, priority.)

### Alerts

- [x] Keep the "don't alert twice" rule in one place. (The scheduler's: an ad already announced under any profile, or a look-alike of one, is not announced again; a price drop is, once per cooldown. `NotificationService._should_send`, a per-profile check that never changed anything after the scheduler's, is gone; the service only checks that alerts are on. The README now describes the scheduler's rule.)
- [x] Deals cut by the per-run alert cap (5) are never sent later, because only new listings are alerted. Send them in a later run, or send one summary message. (They are held and sent by later checks while they still qualify; so are alerts no channel could deliver.)
- [x] A daily or weekly digest of the best deals still listed. (Settings → General → Deal Digest: daily or weekly, at a chosen hour, each active profile's best deals; off by default.)
- [x] Remove Telegram entirely. (The notifier is console-only and synchronous: `notify`, `notify_batch` and `send_digest`, which the scheduler calls directly. Gone: the Telegram delivery, its HTTP client handling and the fake transport production code used under pytest, `TelegramChannelConfig`, the settings page's credentials panel, the digest's 4,000-character cap, `python-telegram-bot`. A config that still names Telegram is refused with an error that names the key. Alerts and the digest now go to the terminal and `logs/app.log` only.)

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

- [x] Group reposted ads: shops post the same laptop several times (124 groups, 295 of 3,943 active ads in December 2026; one shop posts each laptop 6 times). (Ads with the same fingerprint, title, price and place, are one row on the deals page and the overview, the best copy in the sort order, marked "Posted 6 times"; its page lists the other copies. `fetch_deals` in `src/web/deal_queries.py`.)
- [x] Decide how to treat promoted ads: the same as any other ad, marked "Promoted" in the deal rows and on the ad's page. (The PRD says they shouldn't count as normal deals. In December 2026 they were 219 of 3,943 active ads (6%, not a quarter), asked 14% less than similar ads, and held 3 of Best Value's 4 ads at alert level, at real prices. OLX's promotion level is kept as `sponsored_level`; `is_sponsored`, which scoring drops, stays unset for OLX ads.)
- [x] A progress bar for the check in progress: which step it is on (searching, reading ad pages, scoring, alerting) and how far along.
- [x] Price history chart per listing (the data is already stored).

### Housekeeping

- [x] Add `*.db.bak` to `.gitignore` so database backups can't be committed by accident.
- [x] Two tests failed because they read the live `config.json`, which the dashboard rewrites. (The `repo_config_path` fixture now points at a copy of the shipped config in `tests/fixtures/config.json`; so does the parser tests' `app` fixture, which read `config.json` from the working directory.)
- [x] Two processes could run checks at the same time (`python main.py` beside `python main.py --web-only`): the run lock only worked inside one process. (Checks and re-scoring also lock a file next to the database, `deals.db.lock`, and are skipped while another process holds it; Linux and macOS only. The README says settings changes reach a running loop only with `--with-web`.)
- [x] Run Check dropped repeated filters: `/deals?ram=le8&ram=12-16` came back as `/deals?ram=12-16`. (`_redirect_back` in `src/web/routes/pipeline.py` keeps the query as a list of pairs.)
