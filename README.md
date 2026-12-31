# OLX Laptop Deal Tracker

Automated laptop deal tracker for the Bosnian market (extensible to others).

## 1. Overview

This application continuously monitors classified-listing sources for new, used and
refurbished laptops, scores their hardware from **PassMark benchmarks kept offline**,
ranks every listing with a **weighted scoring engine** per search profile,
persists everything in **SQLite**, alerts you in the terminal, on the dashboard
and, if you like, with a desktop popup when a genuine deal appears, and serves a **FastAPI web
dashboard** for browsing deals and run logs and editing profiles and settings.

Key features:

- **Multi-source monitoring** — pluggable adapter pattern (`BaseSourceAdapter`); OLX.ba live today, more sources scaffolded.
- **Hardware benchmarks** — CPU and GPU scores from PassMark's lists, saved in `data/benchmarks.json` and scaled for laptops, with estimates from the closest listed chip, or from similar ads, for the rest. No lookups on other sites during a check.
- **Weighted scoring engine** — pure-function scoring with per-profile weights (price value, CPU/GPU scores, RAM, storage, condition, freshness, distance, screen, battery) plus confidence penalties for missing specs.
- **Location** — pick where you are like on OLX (the whole country, a canton or region, or some places in one); keep only ads from there or also from a radius around it, and score nearer ads higher.
- **SQLite persistence** — listings, parsed specs, scores, price history, notification history and run logs with versioned schema migrations.
- **FastAPI web dashboard** — server-rendered Jinja2 pages: overview, filterable deals table, deal detail, logs, and editors for profiles and settings.
- **English or Serbian** — the dashboard, the alerts and the digest, chosen in the settings.
- **Notifications** — in the terminal, the log file and on the dashboard, with desktop popups if you turn them on; each ad announced once (under the profile it suits best, never again for another profile or as a repost), price-drop re-alerts, minimum-score thresholds and per-run caps.

## 2. Prerequisites

- **Python 3.12+** (developed and tested on 3.12; `requirements.txt` targets it)
- **SQLite 3** (bundled with Python's standard library — no separate install needed)
- **Internet connection** (for reading the sources; scoring needs none)

## 3. Installation

```bash
# Clone the repository
git clone <your-repo-url> olx-laptop-tracker
cd olx-laptop-tracker

# Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate          # Linux/macOS
# .venv\Scripts\activate           # Windows

# Install dependencies
pip install -r requirements.txt
```

> **Ubuntu/Debian note:** `python3 -m venv` and `pip` are often shipped as
> separate packages. If either command fails, install them first:
>
> ```bash
> sudo apt update && sudo apt install -y python3-venv python3-pip
> ```

## 4. Configuration

All behaviour is driven by **`config.json`** at the project root. A gitignored
`config.local.json` placed next to it is deep-merged on top for personal
overrides (e.g. real notification thresholds). The config is validated by
Pydantic at load time; all problems are aggregated into one readable error.

You can edit either file while the app runs: it takes the change up when you
open the Settings or Profiles page or save something there, or when it
restarts. While the file has a mistake, the dashboard saves nothing over it.

### Basic settings

```json
{
  "check_interval_minutes": 10,
  "language": "en",
  "currency": "BAM",
  "timezone": "Europe/Sarajevo"
}
```

#### Language

`language` is `en` (English, the default) or `sr` (Serbian, in Latin script
and the ijekavian of OLX.ba's own ads). Choose it under **Settings → General →
Language**; it applies at once, without a restart.

- It covers every dashboard page, the alerts and the deal digest. Score
  explanations are kept in English in the database and translated when shown,
  so the ones saved before a change follow it too.
- These stay in English: the app's own lines in the log file (the alerts in it
  are translated), config errors, and the rarer technical problems on the Logs
  page. Text from ads and from makers' catalogs is shown as it was written.
- A premade profile gets its name and description in the language you add it
  in, and keeps them, since they are yours to edit from then on.

`src/utils/serbian.py` holds the translations, keyed by the English text. A
text missing there is shown in English, and `tests/unit/test_i18n.py` fails
until it is added.

### Sources

Each source is an entry in the `sources` array. Only enabled sources run:

```json
{
  "sources": [
    {
      "name": "olx_ba",
      "adapter_type": "olx",
      "enabled": true,
      "base_url": "https://www.olx.ba",
      "category": "laptops",
      "currency": "BAM",
      "max_pages": 3,
      "older_pages_per_run": 2,
      "ad_pages_per_run": 30,
      "ad_page_seconds_per_run": 60,
      "new_ad_page_seconds_per_run": 180,
      "delay_between_requests_seconds": 5,
      "retry": { "max_retries": 3, "backoff_seconds": [10, 30, 60] }
    }
  ]
}
```

`max_pages`, `older_pages_per_run` and `delay_between_requests_seconds` can also
be changed on the dashboard, under **Settings → General**; the form takes no
delay shorter than 3 seconds.

#### What a run reads from OLX

OLX has tens of thousands of laptop ads at 48 a page, far too many to read on
every run. So the app searches OLX **newest first**, limited to the active
profiles' budgets. Budgets that overlap, or lie less than 100 KM apart, are one
search (300–800 and 700–1,200 KM: one from 300 to 1,200). Budgets further apart
have a search each, so no page is spent on ads between them, and each search
has OLX's 50 pages to itself. OLX's default order is not used, because it puts
every promoted ad first.

Each run then reads:

1. **The newest pages** of each search until one ends with an ad it already
   has, at most `max_pages`. Every 10 minutes that is nearly always one page.
   An ad whose
   OLX date changed since it was stored does not count: its seller renewed it,
   which moves it back to the top, so the ads after it may still be unread.
2. **`older_pages_per_run` older pages**, continuing where the last run stopped.
   The scan starts over once it passes the last page, or once it reaches ads
   older than every active profile's `max_listing_age_hours`. `0` turns it off.
   After a break a run also reads the older pages of the runs it missed, up to
   20 in all, at the same pace, which takes up to two minutes more. On 31
   December 2026, after a week off and with no price limit, such a run reached
   two days back; without it, four hours. Once OLX has blocked the app, it does
   not do so until a restart.
   With several searches, each has a scan of its own, and they take turns: a
   run reads the older pages of one. The **Logs** page shows where each scan is
   and when it last started over.
   In `strict` [location](#location) mode OLX is asked for your places' ads only
   here, so the scan comes round sooner and reaches further back. The newest
   pages stay country-wide, because market prices are learnt from ads
   everywhere: on December 2026 data Mostar's own ads were too few to learn
   from, and Banja Luka's alone moved a typical ad's price score by 6 points.
3. **Ad pages**, at most `ad_pages_per_run` (default 30). New ads' pages
   come first and may take up to `new_ad_page_seconds_per_run` seconds
   (default 180): a check usually has only a few, but after the app was off
   many ads are new, and their alerts wait for their pages. Older ads' pages
   get what is left of `ad_page_seconds_per_run` seconds (default 60, about
   20 pages at 3 seconds apart), newest ads first. While the app runs
   continuously, older ads' pages are read between the checks, a few every
   minute, so a check itself only searches, reads new ads' pages, scores and
   alerts. The pages of new ads that a check had no time for go before them.
   Between checks they have the same limits to themselves: up to
   `ad_pages_per_run` pages that fit `ad_page_seconds_per_run`, however many
   new ads there were. With `--run-now` or `--web-only` a check reads them at
   its end. A
   search result often leaves the processor or graphics out, or names only
   "Core 7". The ad's own page has its characteristics ("Model procesora",
   "Grafička karta") and description, which name them in most ads. A page is
   read only for an ad within some active profile's price range whose CPU
   has no model number or whose GPU is unknown, and only once per ad: what
   it said is kept in the database and added to the ad on every later run.
   `0` turns it off.

   **An ad's page also says whether it is still for sale.** OLX shows only the
   newest 50 result pages, so an ad drops out of the scan within days while it
   is still for sale. An ad not seen for 3 days has its page opened, among the
   older ads' pages: today's deals first, then those unseen the longest. If the
   page is gone or says the ad ended, the ad counts as gone; otherwise it counts
   as seen, at the price the page asks, and a drop in price is alerted by the
   next check. Only with `ad_pages_per_run` at `0` does an ad count as gone just
   for not being seen for 7 days, leaving out breaks of more than a day between
   checks.

   Ad pages are 3 seconds apart (`ad_page_delay_seconds`; `null` keeps them as
   far apart as search pages, 5 seconds). In a trial in December 2026 the app
   read 613 ad pages this way and OLX never blocked it. If OLX does block it
   while ad pages are closer together than search pages, they go back to the
   search pages' delay until the app restarts, and the check's warnings say
   so.

   An ad whose page could not make it a deal is read last. The ad is scored
   as if the page came out as well as possible: the CPU and GPU at the top
   of the benchmark scale (an integrated GPU at most 50, Apple's uncapped),
   unknown RAM and storage large and fast, and full confidence. What the ad
   does state stays: its price, the RAM and storage it names, its condition
   and age, and the hardware it names. A CPU named in part is at most the
   best laptop CPU of that name: 84 for an "i5", 49 for an "i5 11th gen".
   The price is compared with what ads with that best hardware ask (see
   [How a listing is scored](#how-a-listing-is-scored)). If that best case
   still fails every active profile's filters, or stays under each profile's
   alert score, the page cannot make an alert. So it is not read before the
   alerts, and among older ads' pages it gets only what a check leaves once
   every page that could make a deal is read: the page still names the CPU
   and GPU the deals page shows. On December 2026 data this put 29% of the
   unread pages last. Most of the rest name no CPU at all, so their page may
   name any. The ad is checked again on every run, so a price drop can make
   its page worth reading sooner.

With the defaults, a run makes about three search requests, 5 seconds apart (one
more for each further search). OLX serves only the first 50 pages (2,400 ads) of
a search, so the price range has to keep the search small enough. In December 2026, 1500–2500 KM ads reached
240 hours old around page 36, and page 50 was about three weeks back. So the
scan reads all of a 240-hour window again about every 3 hours. That keeps
prices and "still listed" up to date. Ads outside every active profile's price
range or age limit, or outside your places in `strict` mode, are no longer in the
scan, so their own page is asked instead (see **Ad pages** above). The scan
position is kept in the database, so `--run-now` runs continue it too.

A check reads the pages of new ads before scoring, since an ad is alerted as
new only while it is new. An ad stays new until a check gets through its
alerts with what its page says. So if the app is closed during a check, or a
check runs out of time or is blocked before an ad's page, the page is read
later, and the next check after that alerts the ad as new. Newer ads' pages go
first, so many ads waiting after a break do not hold up an ad posted a minute
ago. (An ad whose page was asked for but could not be read is
no longer new; its page is tried again among the older ads'.) What is left of
the time goes to the pages of ads stored earlier, after the alerts, as those
pages cannot make an alert in this check. While the app runs continuously they
are spread over the minutes until the next check, at the same pace as every
other request to OLX. A check that starts meanwhile (**Run Check** included)
waits only for the page being read. If OLX blocks the app between checks, the
next check's run log says so. The specs are saved, and the next check scores
them. The CPU and
GPU are taken from the most specific place that names them: the title, then
the characteristic, then the description. A card the description names counts
even when the ad ticks only "Integrisana" (integrated): in December 2026 every
such ad had the card. The other way round, a card that is ticked but never
named, beside a low-power Ryzen outside the gaming lines, is the Ryzen's own
Radeon graphics.

An ad that names only the CPU's family ("i5", "Ultra 7") or none may still give
the chip's number somewhere: "GeekBook 125U", "Procesor dodatno: 386H". It
counts when exactly one laptop chip of that family has the number.

A gaming laptop (ROG, TUF, Legion, LOQ, Nitro, Victus, Katana...) always has a
graphics card. If the ad gives only its number ("i7, 4060, 16GB"), that is the
card. If it gives only an ASUS or MSI model code, the card comes from the
letters that stand for it: G614P**R** has an RTX 5070 Ti, and the deal page says
"its model code G614PR". Otherwise the card stays unknown, and the CPU's
built-in graphics are never shown in its place.

RAM, storage and screen size are read from all three places separately, and two
that agree outvote the third: a title with 16 GB and a description with 16 GB
beat a characteristic of 32 GB. If only two places give a figure and they
differ, the title's counts, the deal page adds "The ad also says 16 GB", and the
ad loses 5 points of confidence. Drives a few percent apart are one drive (1000
GB and 1 TB, 477 and 512 GB). A characteristic of 12 GB of RAM counts only when
nothing else gives a figure, as many shop ads have it whatever the laptop has.

#### Hardware from other ads for the same laptop

Many shop ads name the laptop but not its processor: "HP ProBook 4 G1i 14
B9YX6ET", "LENOVO IdeaPad Slim 3 15IRH10 83K101N2HV", "Apple MacBook Neo".
Such an ad takes its CPU from the other ads for the same laptop that do name
one, active or expired:

- **The same exact code** (one configuration): a Lenovo or HP part number
  ("83K101N2HV", "B9YX6ET"), an HP product number ("15-fd0127dx"), an ASUS
  or Acer model with its configuration ("X1504VA-BQ1649", "A315-59-76ZH"),
  an Acer part number ("NX.JSVEU.00P", "NH.U3QEU.007"), an MSI part number or model
  ("9S7-15SK21-033", "F2HMG-033"), a Dell configuration ("PV15250_RPLU_001",
  "PC14250 BTO010") or a Gigabyte part number ("9LJR2EEF93SD"). Their CPU is taken if at least two
  thirds of them name it. This is as good as the ad naming it. A dedicated
  GPU is taken the same way, when the other ads for the code all name the
  same one.
- **The same model line**: an HP business model and generation ("ProBook 4
  G1i", "EliteBook 840 G8", "250R G10"), a Lenovo product name ("15IRH10",
  "V15 G4 AMN", "ThinkPad T14 Gen 3") or machine type ("83K1"), an ASUS
  model ("X1504VA"), an Acer model ("A315-59"), a Dell model ("Latitude
  5520", "Pro PV15250"), an MSI model ("A13VEK"), an HP product series ("15-fd0") or a MacBook
  ("MacBook Neo", "MacBook Air 13 2020"). A model line comes with several
  CPUs, so only the CPUs that fit what the ad says count ("Core i5",
  "Ryzen 7", "11th gen"). One of them is assumed if at least two ads name it
  and it is at least half of them. It costs 10 points of confidence, and
  the ad's page is still read when the budget allows.

The ad's built-in graphics come from the CPU it took, as for a named one.
Only what ads themselves say counts: a CPU or GPU taken from other ads is
never passed on. The deal page says where it came from ("Not named in the ad:
assumed from 11 of 21 other ads for the Lenovo 15IRH10"), and so does the
score explanation. In the deal list an assumed CPU has "≈" in front of it.
Every check works it out again, so a CPU is dropped when later ads disagree.

On December 2026 data, 589 of the 1,341 active ads with no CPU model got one
this way, 255 of them from an exact code. Tested against ads that name their
CPU: the CPU from an exact code was right in 235 of 243 ads, and the
benchmark score was off by 0.3 points on average. From a model line it was
the very same CPU in two ads out of three, and the score was off by 3 points
on average (in either direction).

#### Hardware from the maker's catalog

An ad that names an exact code is looked up in the maker's catalog
(`src/sources/spec_catalog.py`), whatever the ad itself says:

- **HP product numbers** ("B9YX4ET"): HP PartSurfer, HP's parts lookup. Its
  product name says the CPU, the memory and the storage in short ("HP
  P4G1i16 U5 225U 16 8GB/512 PC"); its parts list the system board (whether
  the graphics are dedicated, and which), the memory type, the drive, the
  panel, the battery and the case. Where it lists a choice of parts for a
  platform, a part is read only when every choice agrees. PartSurfer does not
  know model names ("15-fd0127dx"), so they are not looked up. This is the
  API PartSurfer's own page uses, not a documented one, so HP may change it.
- **Lenovo and ASUS codes**: Icecat's open catalog, which needs a free
  Open Icecat account (register at icecat.biz) and its username in
  `config.json`: `"catalog": {"icecat_username": "your-name"}`. Without one,
  only HP codes are looked up. It knows a third of the codes; of Acer's it
  knew 1 in 18, and of MSI's, Dell's and Gigabyte's none, so it is not asked
  about those.
- **MacBooks**: the specs of every Apple-silicon MacBook are kept in
  `src/services/macbooks.py`, as no catalog covers Apple. The model is told
  from Air, Pro or Neo, the chip, the size and the year; what all the models
  that fit share is used (the chip, the memory type, the screen...). An Intel
  MacBook's ad says "i7" and the year at most, so its CPU comes from a table by
  size, year and tier: the one with the clock speed the ad gives ("2,6 GHz"),
  else the standard one. That named 60 MacBooks' CPUs in December 2026.

Each check looks up at most 10 codes, 1.5 seconds apart, those of ads that do
not name their CPU first, and HP's before the others (its own list knows 97%
of the codes asked, Icecat a third): new ads' codes before scoring, the others
after the alerts. Every answer is kept: a code is never asked again, or only after 30
days if the catalog did not know it.

The ad is then compared with the maker's specs part by part
(`src/services/catalog_check.py`): the CPU, the graphics, the memory, the
storage and the screen size.

- A part the ad leaves out, or names only in part ("Core i5", "16GB" without
  a type), is completed from them, as good as the ad naming it.
- More memory or storage than the maker gives is an upgrade, which shops
  often make and say so ("C86LSET/1TB"): the ad's counts, and confidence
  drops slightly, by a quarter of what a missing part costs (about 4 points
  with the default penalties), as the two still disagree.
- Any other part they name differently: the worse of the two is scored (the
  slower CPU or GPU, the smaller memory or drive, an HDD over an SSD, older
  memory), and confidence drops by half of what a missing part costs (15
  points for a CPU or GPU, 7.5 for memory or storage, with the default
  penalties). When the worse cannot be told (a CPU the benchmarks do not
  know), the ad's stays.
- The screen size is not scored: the maker's is shown when they differ.
- A memory speed is only completed, never compared: catalogs give a module's
  rated speed, which the laptop may run slower.

The deal page says what came from where ("Completed from HP's parts list for
the HP B9YX4ET", "The ad says 1 TB SSD; HP's parts list says 256 GB SSD. An
upgrade: the ad's counts, at a little confidence."), and shows the battery's capacity, the display
and the build the maker gives. The score explanation names every upgrade and
disagreement. Each check logs how many ads it compared, and the parts
upgraded and disagreed on ("maker's specs: 322 ads checked; disagree on ram
4, ..., upgraded storage 9"). Other ads are not asked for a part the maker's
specs speak to, and a part they contradict is not passed on to other ads.

In December 2026, 1,264 of the 4,112 active ads named an exact code a catalog
can look up (728 codes). In a sample of 126 codes, HP knew all 28 product
numbers asked and Icecat 22 of 81 Lenovo, ASUS and Acer codes. Among the ads
for the codes found, the catalog and the ad disagreed on the CPU in 2 of 73
(near-identical chips: "7445H" against "7445HS"), on the graphics and the
memory type never, on the memory size in 11 of 84 and the storage in 10 of
75, and on the screen in 5 of 76, each time a size misread from the ad. In 7
of the 11 and 9 of the 10 the ad said more, mostly shops that upgraded the
laptop and say so: hence the ad's counts there.

#### Other characteristics on an ad's page

These are read on their own and shown on the deal page: the year made, the
warranty, the weight, how long the battery lasts ("do 3h"), and the day the ad
was first posted, as a renewed ad looks new in the search results. The battery
life counts in the Battery score when the battery's capacity is not known, the
resolution when the ad's text names none, and the clock speed and year help to
tell an Intel MacBook's CPU. The number of cores is not read: it says "1" as
often as the real number.

#### Condition and faults

The condition is the one the seller ticked, with these exceptions:

- **"New" with an old CPU counts as refurbished**, when the CPU came out in 2020
  or before: 37 ads in December 2026, most of them for business laptops
  (EliteBook 840 G5, Latitude 5580). Laptops with CPUs from 2021 are still sold
  new. The year comes from the CPU's model number (`src/services/cpu_age.py`).
- **Sold for parts, or with a broken screen, counts as damaged**, so profiles with
  `exclude_damaged` leave it out.
- **Every other fault the text admits to costs condition points**: a weak or
  missing battery and a part that does not work ("touchpad ne radi") 20, a
  missing charger and a damaged body 10. `src/services/faults.py` holds the
  wordings; "bez oštećenja" and the like do not count.

The ad's page shows the faults in the seller's own words. One ad for several
laptops ("samo u kompletu") loses 15% confidence, as its specs and price may be
those of different ones. Damaged laptops and such ads are left out of the
prices the app learns.

#### Placeholder characteristics

Some characteristics are placeholders that many shop ads carry whatever the
laptop has, and are ignored: a drive of exactly 100 GB ("SSD kapacitet: 100
gb"), a drive under 32 GB (RAM typed into the wrong field), an HDD no larger
than the SSD (the same drive given twice) and the screen-size ranges "više od
19" and "manje od 10.1". So is a size no drive is sold in ("2470 gb"), the
resolutions 1024 × 768 and 2560 × 1440 (ticked for Full HD laptops), and every
number of a page that fills them all in as 100. The ad
still shows them; the specs come from the title and description instead, or
stay unknown.

A source's search and ad pages share one connection and one pace for the
whole check. Ads stored earlier are scored again on every check, but their
specs are read again from their text only after an update to spec reading
(a fingerprint of that code is kept in the database), which saves about 2.5
seconds per check with 1,500 ads.

### Search profiles

A profile = filters + scoring weights. Weights must sum to a positive value
(validation enforces this). Example "Best Value Laptop" profile:

```json
{
  "profiles": [
    {
      "name": "Best Value Laptop",
      "active": true,
      "filters": {
        "price_min": 300,
        "price_max": 900,
        "ram_min_gb": 16,
        "storage_min_gb": 256,
        "storage_type_required": "SSD",
        "condition_allowed": ["used", "refurbished"],
        "max_listing_age_hours": 48
      },
      "weights": {
        "price_value": 35,
        "cpu_score": 20,
        "gpu_score": 15,
        "ram": 10,
        "storage": 10,
        "condition": 10,
        "freshness": 5,
        "distance": 10
      }
    }
  ]
}
```

A drive of the same class meets `storage_min_gb`: 480 and 500 GB count for a
minimum of 512, 240 and 250 GB for 256. Makers sell the same drives under all
these sizes, and Windows shows them smaller still.

An ad that says nothing about its drive counts as having an SSD of 256 GB when its
CPU came out in 2019 or later. Of 3,300 such ads that do say (December 2026), 3
have no SSD and 97 to 99% have 256 GB or more. A minimum of 512 GB still leaves
these ads out, as only 47 to 81% have that.

More filters:

| Filter | Keeps |
|---|---|
| `cpu_min_score`, `gpu_min_score` | Ads whose CPU or graphics score (0–100, as on each ad's page) is at least this. Unknown hardware doesn't pass. |
| `sizes` | Screens that are `small` (up to 14.5″), `medium` (up to 16.5″) or `large`. Ads that don't say pass. |
| `makes`, `excluded_makes` | Only these makers, or all but these (`hp`, `lenovo`, `asus`, `dell`, `acer`, `apple`, `msi`, `fujitsu`, `microsoft`, `toshiba`, `gigabyte`, `casper`, `samsung`). Ads that don't say pass. |

The `size` and `make` weights go to ads that match the profile's
`preferred_sizes` and `preferred_makes`.

`distance` only counts while a location is set (see below); without one it is
ignored and the other weights share the 100%.
`screen` and `battery` can be weighed too; see
[How a listing is scored](#how-a-listing-is-scored).

Inactive examples included in the default config: **Gaming Budget** (GPU-heavy,
dedicated-GPU required) and **Student Basic** (cheap, RAM/storage-focused).

#### Premade profiles and "Help me choose"

You don't have to write a profile yourself. The dashboard's **Profiles** page
has two more tabs:

- **Help me choose** makes one from a few answers. Only the use and the budget
  are needed. Beside the questions it shows, after every answer, how many of the
  stored ads fit and the best three (see below).
- **Premade profiles** lists ten ready ones: Best Value Laptop, Student Basic,
  Cheapest Usable, Office & Business, Programming, Gaming Budget, Gaming
  Performance, Photo & Video Editing, Apple MacBook (ads that name macOS or
  a MacBook) and Most Power for the Money. None has a lowest price or an age
  limit.

**Add and turn on** copies a profile into `config.json` as a normal, active
profile. You can edit it like your own, or open it in the profile editor
first with **Customize**. If the name is taken, a number is added. Your own
profiles are never changed, unless you tick "Turn off my other profiles".
The premade ones are in `src/services/profile_presets.py`.

How "Help me choose" makes a profile (`src/services/profile_builder.py`):

- **What it is for**: several uses can be ticked, and the most demanding sets the
  least memory, drive, CPU and graphics score. Some uses ask how demanding they
  are ("Recent games" or "Older or simple games").
- **What matters**: eight things, each "a little", "normal" or "a lot", count ¼, 1
  or 2 in the weights. The ticked uses set where each starts.
- **Size and make** are nice to have (they raise the score) or a must ("Show no
  others"). An ad that doesn't say stays in, and its explanation says so.
- Nothing else hides an ad. A lowest price, an age limit and "at least as fast as
  my present laptop" are there for those who want them. Gaming leaves out Apple
  laptops unless Apple is ticked.
- **At the least** lists each minimum with the answer it comes from, and lets you
  change it.

What it shows (`src/services/profile_preview.py`), scored just as a check does:

- When under 20 ads fit, **which condition costs the most**, and what asking for
  less would bring ("Drive: 256 GB instead of 512 GB, +34 ads"). One click does it.
- Apart, the ads that would fit but **leave something out**, like the drive's size.
- **"Like this one, but…"** cheaper, faster, smaller or with a better screen, with
  how many ads that finds and an undo. Every ad's own page has the same under
  "Find more like this", up to what such laptops usually cost.
- What the budget usually buys, from the ads at 70 to 100% of it.

A profile keeps its answers, so **Change my answers** opens the page as it was
left. They go once the filters or weights are changed in the full form ("All
settings"). The ads are kept in memory for 10 minutes between answers (about
110 MB with 5,800 ads): the first result takes about a second, the next ones 0.2
to 0.9.

### How a listing is scored

- **CPU and GPU scores** (0–100) come from PassMark's CPU Mark and G3D Mark,
  saved in `data/benchmarks.json` (about 5,800 CPUs and 2,800 GPUs; see
  [Benchmark data](#benchmark-data)). A part that isn't listed gets an
  estimate. For a CPU that is the figure of the closest listed laptop chip:
  the one the name is a slip for ("i7-7700QH", "i7-7200U"), else the one of
  its family, generation and power class with the nearest number. Without
  one, and for a graphics card, it comes from the family, generation and
  power class (an i5 of a given generation, ×1.1 for an i7, ×1.5 for an
  Intel H part …). A part it doesn't recognise counts as unknown.
- **A CPU named only by its family** ("i5", "Ryzen 7") is scored from the
  other ads: the median of the nine nearest in price that name their CPU in
  full, among laptops of the same brand and condition, with or without a
  dedicated card (`src/services/family_cpu.py`). With the name hidden from
  3,575 ads that give it, that was 0.4 points off in the median, against 9.2
  for one fixed figure per family. The price itself is judged without this
  guess, by the median of all those ads.
- The app used to ask
  NanoReview first, but its site refuses automated requests, so that was
  removed; the `nanoreview` section of an older config is ignored, and its
  `nanoreview_cpu_score` / `nanoreview_gpu_score` weights and
  `minimum_nanoreview_*_score` alert settings are read as `cpu_score`,
  `gpu_score` and `minimum_*_score`.
- Each weighted part gets 0–100. A part that can't be judged (unknown CPU or
  GPU, RAM not stated) is left out and its weight goes to the others.
- **Price** (`price_value`) asks two things:
  - Two thirds of it: is the price low for this laptop? Each check learns
    what ads ask (`src/services/market_price.py`) from all the ads it scores
    and those that went in the last 45 days. First from the laptop: the CPU
    and GPU scores, how old the CPU is, RAM (size and type), storage, screen,
    condition, a shop or a private seller, Apple or not, and a budget line
    (Aspire, Vivobook, HP 250...) or a business one (ThinkPad, EliteBook...).
    Then from how much more or less the ads for the same brand, series, model
    and exact code ask; the more there are, the more they count. An ad is not
    compared with itself or its reposts, nor with ads for the same laptop in
    the same city at the same price, most likely the same seller's.

    An ad priced like that gets 50; one a typical miss cheaper (about 18% on
    December 2026 data) 75, and two or more 100; dearer ones lose points the
    same way. The explanation says how it compares: "Strong price: 281 EUR is
    38% below what 4 other ads for the same laptop ask (about 453 EUR)."

    How well it predicts, on 4,696 ads with each left out in turn: half of
    them ask within 11.4% of the prediction (16.5% before the age, the RAM
    type, the seller and the other ads for the same laptop counted), new ones
    within 9.4%, used ones 16.9%, and those naming an exact code 7.7%. The
    age matters most: a laptop from 2012 is worth far less than its CPU score
    says.
  - The other third: where the price sits in the profile's budget, 100 at
    its minimum and 0 at its maximum. Without a maximum, the dearest ad
    scored stands in for it.

  With the same hardware the cheaper ad still wins, but a dearer ad with
  clearly better hardware can now beat a cheap weak one. Before, only the
  budget counted, and in any budget the cheapest ads took the top places:
  on December 2026 data, 18 of the top 20 in a 500–1000 KM profile came
  from its cheapest third and none from its dearest; now 7 and 10. An ad
  whose CPU is unknown counts as priced like similar ads, and with fewer
  than 200 priced ads with a known CPU to learn from, the budget alone
  decides. The `cheapest_acceptable` mode still sorts by price.
- **Confidence** drops for every unknown part (CPU or GPU −30 points, other
  specs −15, a benchmark score −5 for a listed model, −10 for an estimate,
  −20 for a CPU named only by its family). Below 60% the score shrinks with
  it, down to half at 0%, so a listing nothing is known about can't top the list or reach the alert threshold. The two numbers are
  `scoring.full_trust_confidence` (0.6) and
  `scoring.zero_confidence_score_factor` (0.5).
- **Integrated graphics** are looked up for the CPU and scored as that GPU,
  not as one "integrated" class (see *Built-in graphics* below).
- **Memory sticks and power limits** change what a chip does, and its name
  does not tell (`src/services/memory_power.py`):
  - *Sticks.* Built-in graphics with one stick instead of two are far slower:
    the same i5-1235U [gained 48 to 63%](https://nerdzap.com/news/laptop-ram-upgrade-integrated-graphics-dual-channel/)
    from a second one. They come from the ad ("1x16GB", "dual channel", "free
    slot"), the maker's specs, other ads for the same code, or soldered LPDDR
    memory, which fills both channels. Then the graphics score moves: ×0.75
    with one and ×1.10 with two, or ×0.66 and ×1 for Iris Xe and Arc, names
    Intel allows only with two. Chips that come with one kind of memory
    (Apple, Snapdragon, Core Ultra 2xxV, Ryzen 7020, Intel N) stay as they are.
  - *Power.* Three chips did [30 to 41% less](https://www.tomshardware.com/pc-components/cpus/lunar-lake-benchmarks-reveal-good-power-efficiency-and-gpu-performance-core-ultra-7-268v-shows-big-regressions-in-multi-core-performance)
    multi-core work at 15 W than at 28 W. No ad gives the CPU's limit (a "TDP
    45W" is the chip's, not the laptop's), so it only widens the range below. A
    graphics card's ("RTX 3050 (95W)") moves its score by up to −15 or +10%.
  - An ad that says nothing of its sticks or its card's power loses 2 points of
    confidence, once.
- **The range beside a score** ("66.3, 62–68") is where it most likely lies: how
  far each hardware score may be off for the memory and power above, for a CPU
  only estimated, or for a part the ad leaves out. Sorting, filters and alerts
  use the score itself.
- **RAM**: size first, then type (DDR5/LPDDR5 +6, DDR3 −10; an unstated type
  counts as DDR4), then speed against that type's usual speed (±2.5 at most).
- **Screen** and **Battery** (`screen`, `battery` weights; 0 unless a profile
  sets them, as the Office & Business, Student Basic and Photo & Video
  Editing presets do). The maker's specs come first (Icecat, HP's parts
  list, Apple), then what the ad says: resolution ("FHD", "2.8K",
  "2560x1600"), panel (OLED, IPS, TN...), refresh rate, brightness, colour
  gamut, and the battery's watt-hours. Most ads say little: on 17 December
  2026, 33% of active ads had a screen score and 11% a battery score. So an
  ad that says nothing of them is scored on its other parts and loses no
  confidence, and both scales put a typical laptop at 50, so stating an
  ordinary screen costs an ad nothing against stating none.
  - Screen: 50 for a typical 1920 × 1080 IPS 60 Hz screen; resolution
    −25 (1366 × 768) to +25 (3840 × 2400), OLED and mini-LED +15, VA −10,
    TN −20, refresh rate up to +15 (240 Hz), brightness up to +10 (600
    nits), gamut up to +10 (all of DCI-P3). A part nothing names counts as
    typical.
  - Battery: rough hours of light use, 15 hours = 100: the watt-hours,
    times the battery's health when the ad gives it ("85%", "slaba"), times
    how long each watt-hour lasts: 0.29 hours for Apple silicon, Snapdragon
    X and Intel Core Ultra 2xxV, 0.15 for most laptops, 0.11 with an H-class
    CPU, 0.07 with a dedicated GPU. A MacBook Air's 52.6 Wh comes to about
    15 hours, a gaming laptop's 57.5 Wh to 4.
- Each run reads the specs of listings saved by earlier runs again from their
  stored text, so better spec reading reaches them too.

#### Benchmark data

`data/benchmarks.json` holds PassMark's two lists, scaled for laptops. The
Ryzen AI 9 HX 370 (CPUs) and the RTX 4090 Laptop GPU score 100, faster parts
stay at 100, and the rest follow `100 × (PassMark score / ceiling)^0.85`. The
curve spreads the mid-range chips most ads have across the middle of the
scale: i5-8350U 22.6, i5-1135G7 32.4, i5-1235U 41.4, Ryzen 5 5600H 52.3,
Ryzen 7 8845HS 83.4; Iris Xe 13.6, GTX 1650 laptop 31.6, RTX 4060 laptop
68.5.

A score is looked up in this order:

1. `CPU_EXACT_SCORES` / `GPU_EXACT_SCORES` in
   `src/services/hardware_benchmarks.py`: figures set by hand. They win over
   the file. Today they hold what PassMark doesn't list: Apple's GPUs, Radeon
   Vega 7, graphics named without a model ("AMD Radeon Graphics"), Intel's
   shared names by size (see *Built-in graphics*), and three corrections.
2. `data/benchmarks.json`. A GPU in a laptop ad is matched to PassMark's
   laptop entry ("RTX 4060 Laptop GPU", "GTX 1650 (Mobile)") before the
   desktop card, and to the low-power Max-Q build last.
3. The estimate above. Tried on 982 listed laptop chips, each left out in
   turn, the closest chip's figure is 1.1 points off in the median, the
   formula's 2.1.

Both 1 and 2 count as listed models (−5 confidence). On December 2026 data,
90% of the ads that name a CPU got a listed one and nearly all the rest name
no model number ("Core i7", "Ryzen 5"); 99% of the graphics named were listed.

A few of PassMark's laptop figures rest on few results and come out in the
wrong order. Where [Blender's open benchmark](https://opendata.blender.org/)
and the parts' own specs both say otherwise, the figure is set by hand: the
RTX 3050 (40.4) below the 3050 Ti, the Arc 140T (29.8) above the 130T, and the
Radeon 680M (24.7) nearer the 780M.

To refresh the file (PassMark adds new parts every week):

```bash
python scripts/update_benchmarks.py
```

```bash
python scripts/update_benchmarks.py --dry-run
```

```bash
python scripts/update_benchmarks.py --from-html cpu_list.html gpu_list.html
```

The first fetches both lists and writes the file, `--dry-run` only reports,
and `--from-html` reads copies of the two pages saved from a browser. A run
makes two requests, 5 seconds apart, with the app's user agent, and prints
the scores of a few common chips so you can check the scale. The file is
replaced only when both lists were read in full: an HTTP error, a blocked
request, or fewer than 1,000 CPUs or 500 GPUs leaves it as it was. Commit
the new file. Without it the app still runs, with every score estimated (the
log says so).

**Built-in graphics.** Every Core Ultra 5 225H has an Arc 130T, whatever its
ad calls it. So the graphics of a laptop without a card come from one table of
about 1,050 laptop CPUs, `src/services/integrated_graphics.py`, which also names
its sources. It counts above what the ad says ("Intel Arc", or "Iris Xe" for a
chip with UHD), and the deal page shows both. An "i5-1235" or "i7-7700QH" gets
the graphics of the chip its CPU score comes from. If the CPU's model is not
known ("Core i5 11th gen"), what the ad says counts. Intel sells parts four times
apart in size under one name, so the size is added here: "UHD Graphics 48EU" (an
i5-13420H; 16 to 64 execution units), "Graphics 4Xe" (a Core Ultra 5 225U; one to
four Xe cores, "Xe3" for the newest). Each scores by its size. After the benchmark file is
refreshed, a test names the new laptop CPUs the table still lacks.

### Notifications

```json
{
  "notification": {
    "enabled": true,
    "alert_best_percent": 5,
    "minimum_score": 75,
    "notify_only_new_listings": true,
    "notify_price_drops": true,
    "min_price_drop_percent": 5.0,
    "max_notifications_per_run": 5,
    "channels": ["console"],
    "digest": {
      "frequency": "weekly",
      "weekday": "monday",
      "hour": 8,
      "deals_per_profile": 5
    }
  }
}
```

Alerts and the digest go to the `channels`:

- `console`: the terminal the app runs in and the log file (`logs/app.log`),
  whatever `logging.level` is.
- `desktop`: a popup with the score, the price, the title and the link, through
  `notify-send` (most Linux desktops have it). Turn it on under **Settings →
  General → Popups on the Desktop**.

The overview lists the alerts of the last 7 days, with the price each ad asks
now.

**Which ads are announced.** Each profile announces its best
`alert_best_percent` of ads (5 by default): its alert score is the one they
reach, worked out from its current scores (`src/services/alert_threshold.py`).
One fixed score does not mean the same everywhere: in December 2026, 70 let
through 394 of Programming's 901 ads and none of Student Basic's 189; the best 5%
are 46 and 10, from 85.2 and 64.9. A profile's own `notify_min_score` counts
above that. `minimum_score` applies to profiles with fewer than 40 scored ads,
or to all of them with `alert_best_percent` at 0. `batch_notifications: true` sends one summary per run instead of one
message per deal.

An ad is announced once, under the profile it suits best. It is not announced
again for another profile, nor when it is posted again (the same title, price
and place). Only a price drop of at least `min_price_drop_percent` announces it
again, at most once per `cooldown_hours`.

A check sends at most `max_notifications_per_run` alerts, best first. Deals
over that cap, and alerts no channel could deliver, are **held**: a later check
sends them, best first and still within the cap, as long as the laptop is
listed and still qualifies (a held alert whose ad was sold or fell below the
alert score is dropped). The overview shows how many are waiting. Dry runs and
switched-off alerts leave held alerts as they are. The `email` and `webhook` channels are accepted by the
config but not implemented yet.

#### Deal digest

Besides alerts about new deals and price drops, the app can send a **digest**:
one message, daily or weekly, with each active profile's best deals still
listed (`deals_per_profile` of them, best first: score, price, title, place,
when it was posted and the link). It is off by default (`"frequency": "off"`);
set it under **Settings → General → Deal Digest**.

- The first check at or after `hour` (in `timezone`; on `weekday` when weekly)
  sends it, so it can come up to one check interval late. If the app was off at
  that time, the next check sends one digest, not one for each missed day.
- After turning it on, the first digest comes at its next time, not straight
  away.
- It uses the alert channels and the alert CPU/GPU minimums, and leaves out
  accessory ads. A laptop that suits several profiles is listed under each.
- It is not an alert: it writes no notification history, so it never stops a
  later alert about the same laptop. Dry runs and switched-off alerts send no
  digest. If no channel delivers it, the next check tries again; if a profile
  could not be scored, it waits for a check that scores them all.

### Location

Tell the tracker where you are, and nearer laptops score higher:

```json
{
  "location": {
    "places": ["Banja Luka", "Laktaši"],
    "mode": "area",
    "radius_km": 30
  }
}
```

- **`places`** — cities or municipalities (`"Tuzla"`, `"Sarajevo - Centar"`),
  towns (`"Sarajevo"`, i.e. its four municipalities), cantons or regions
  (`"Kanton Sarajevo"`, `"Regija Banja Luka"`) or entities
  (`"Republika Srpska"`, `"FBiH"`). Case, accents and hyphens don't matter. An
  empty list ignores location. The single `"place"` of older configs is still
  read.
- **`mode`** — `"strict"` keeps only ads from inside the places, and has OLX
  itself pick them out when a check [scans the older pages](#what-a-run-reads-from-olx);
  `"area"` also keeps ads within `radius_km` of the nearest place's centre.
- **`radius_km`** — the area's size, and the distance at which an ad has no
  distance points left.

Each profile's `distance` weight scores closeness: 100 points at the centre of
the nearest place (a city's own position, or the middle of a town, region or
entity), falling evenly to 0 at `radius_km` (or at the far edge of the largest
place, if that is farther). Distances are straight-line kilometres, not road
distances. An ad whose location is unknown fails `strict` mode; in `area` mode
it is kept but earns no distance points and gets a lower confidence.

Places and their coordinates come from OLX's own city list, built into
[`src/utils/places.py`](src/utils/places.py). OLX search results carry only a
city id, which is how each ad's place is named.

The **General Settings** page and the **Location** filter on the deals page
pick the location the way OLX's location menu does:

- A search box finds any canton, region or place.
- **All of Bosnia and Herzegovina** turns location off.
- The cantons and regions are listed under their entity: Federacija BiH (10),
  Republika Srpska (6) and Brčko Distrikt.
- Opening one lists its places in alphabetical order. **All places in the
  region** picks the whole region. Ticking some places and pressing **Done**
  picks just those.
- **Also ads within … km** below the menu is the `area` mode. Untick it to keep
  only ads from the picked places.

On the deals page a choice is saved at once. Ads outside the location are never
scored, so they never reach the deals list. Saving a location there therefore
scores the stored ads again straight away, without fetching anything. Hardware
scores come from the cache and the benchmark data. If a check is running, this
waits until it ends. You stay on the same filters. The new location applies to
alerts and the digest too. After a time in `strict` mode the stored ads from
elsewhere are only about the last week's; the next checks read the new places'
older ads from the top.

### Exchange rates & customs

Foreign-currency prices are converted using fixed rates pegged to EUR
(`exchange_rates.rates`, e.g. `"BAM": 0.51129` — the BAM/EUR conversion ratio
of the official currency peg). International listings additionally get a tax
buffer applied via `customs.rates` (e.g. 10% for US/UK, 15% for CN imports
into BA) so cross-border "deals" are scored on their realistic landed cost.

## 5. Running the Application

The CLI entry point is **`main.py`** in the project root:

```bash
# One-time pipeline run (fetch → parse → benchmark → score → notify), then exit
python main.py --run-now

# Continuous monitoring — runs the pipeline every check_interval_minutes (default 10)
python main.py

# Web dashboard only (no scheduler): http://127.0.0.1:8000
python main.py --web-only

# Combined mode — scheduler loop AND dashboard together
python main.py --with-web
```

Useful flags: `--config path/to/config.json`, `--host`, `--port`. Stop any
long-running mode with `Ctrl+C`. A check still running then stops at once and
is logged as `interrupted`; the next check treats the ads it saved as new.

Run one of the long-running modes at a time. A check started while another
process is checking the same database is skipped (a lock file next to the
database, Linux and macOS only). Settings changed on the dashboard reach only
the process that serves it: for the monitoring loop to use them, run it with
`--with-web` rather than `python main.py` beside `--web-only`.

## 6. Web Dashboard

Server-rendered, no login (binds to `127.0.0.1` by default). It can change
`config.json`, so do not expose it beyond your own machine. Form submissions
from other websites are refused, and at its default address it answers only as
`127.0.0.1` or `localhost`, so that no other site's name can lead to it. With
another `--host`, such as `0.0.0.0`, it answers to any name.

The layout follows `DESIGN.md`: dense sortable tables, a filter sidebar,
hairline borders, colour only for meaning (green good, orange warning, red
error), light and dark themes from the system setting, and cards plus a
filter drawer on screens under 768px. A status strip under the top bar shows
on every page whether monitoring is on, how the last run ended and how many
listings are active.

While a check runs, a progress bar under the status strip shows its step
(searching OLX, saving listings, reading new ads' pages, scoring, sending
alerts, reading older ads' pages), how far that
step is (for example "7 of 30" ad
pages), the share of the whole check done and the time taken. The bar is
weighted by time (reading older ads' pages is a step only when no further
checks follow on their own): steps that make paced requests count for the requests they
can make times the delay between them, so reading ad pages fills most of it.
Scheduled checks show it too, when the dashboard runs in the same process
(`--with-web`). When the check ends, the bar says how it went and offers a
reload, since the page's data is from before the check.

| Route | Description |
|---|---|
| `/` | **Overview** — monitoring state, active listings, how many are at alert level, profiles, last good and last failed run, the top 8 deals with their reasons, the alerts of the last 7 days, and the last 5 runs. |
| `/deals` | **Deals catalog** — a filter sidebar with counts beside each option, and a table you sort by clicking its headers. Query params: `sort_by` (`score`, `price`, `age`, `cpu_score`, `gpu_score`, `performance`, `ram`, `confidence`), `order` (`asc`/`desc`), `profile_name`, `min_score`, `price_min`, `price_max`, `ram` (`le8`, `12-16`, `24-32`, `gt32`, `unknown`; repeatable), `storage_min`, `storage_max` (GB; a drive within 3% of a bound counts, as ads give 1 TB as 1000 or 1024 GB), `graphics` (`dedicated`, `integrated`, `unknown`; repeatable), `condition` (repeatable), `age` (days: `1`, `3`, `7`), `confident=1` (hide listings whose confidence is under `scoring.full_trust_confidence`), `q` (text in the title, CPU or GPU), `limit`. A price below the highest price seen is shown as a drop. Copies of one ad (the same title, price and place, as shops post it again) are one row marked "Posted N times", here and on the overview; the ad's page lists the others. Ads a seller paid OLX to show higher are marked "Promoted" and scored like any other. Tick up to four rows to compare them. The sidebar's **Location** filter is the saved location setting, not a query param: a choice in it posts to `/deals/location`, which saves it and scores the stored ads again for it. |
| `/deals/compare?id=source/id&id=…` | **Compare** — two to four listings side by side; the best value in each row is green. |
| `/deals/{source}/{listing_id}` | **Deal detail** — spec sheet with benchmark bars, each profile's score with its reasons tagged Good / Note / Warning / Error and a points breakdown, a price-history chart (with a table view), listing facts and the source link. Returns 404 for unknown listings. |
| `/profiles` | Active and inactive search profiles: mode, alert score, filters and each weight's share. |
| `/profiles/choose` | **Help me choose** — a few questions, with the ads their answers find beside them. The answers are the page's query params: `use` (repeatable), `budget`, and optional ones such as `step_screen=lot` or `limit_ram_min_gb=16`. `/profiles/choose/result` is the results part alone, which the page's script asks for after every answer. `/profiles/choose/like/{source}/{listing_id}` (`?but=cheaper`, `faster`, `smaller`, `screen`) leads to answers that ask for laptops like that ad's. POST `/profiles/choose/add` saves the profile, or changes the one the answers belong to. |
| `/profiles/premade` | Every premade profile, marked when you already have one by that name. **Add and turn on** (POST `/profiles/premade/add`) copies one into the config; **Customize** opens it in the profile editor (`/settings/profiles/new?preset=…`). |
| `/logs` | Recent runs with their status (`success`, `partial`, `interrupted`, `failed`, …) and the warnings and errors each one reported. Under them, where the scan of older pages is: the next page of each search, how many the last whole scan had, and when it last started over. **Accuracy** shows how well ads are read and prices predicted (`src/services/accuracy.py`), measured by one check a day: the share of ads whose CPU, graphics, memory and storage are known, how often the title, the characteristics and the description agree, how often the ad agrees with the maker's specs, and the typical miss of the expected price. A share 3 points under the usual value of the last week, or a miss 15% bigger, is marked and the check warns of it. Below are the 20 ads whose price is furthest from the expected one, often ones read wrong. |
| `/settings` | Summary of sources and notification thresholds. |
| `/settings/profiles`, `/settings/general` | Editors for search profiles and general settings (language, check interval, pages per check and the seconds between requests of each source, alert thresholds, deal digest, location). The digest section shows when the next digest goes and when the last one went. Saved changes reach the running scheduler without a restart. |
| `/pipeline/run` (POST) | The **Run Check** button: starts one pipeline run in the background and returns to the page, which shows its progress. Refused while a check runs. |
| `/pipeline/status` | JSON: whether a check is running, its progress, how the last one ended and the status strip's values. The page asks every second during a check, every 15 seconds otherwise. |

CPU and GPU scores are marked `~`: they come from PassMark's lists or an estimate, whose figures are approximations.

## 7. Architecture Overview

```
sources/adapters ──► parser / spec normalizer ──► benchmark table ──► scoring engine ──► storage (SQLite)
        │                    │                          │                     │                  │
        └──── async I/O ─────┴── pydantic validation ───┴── pure functions ───┴── migrations ────┤
                                                                                                 ▼
                                                            scheduler (APScheduler loop) ──► notification service
                                                            web dashboard (FastAPI)
```

- **Multi-source adapter pattern** — every site implements
  `src/sources/base.BaseSourceAdapter`; the scheduler instantiates adapters
  from the `ADAPTER_REGISTRY` keyed by `adapter_type` in config.
- **Async I/O fetching** — `httpx.AsyncClient` in the adapters, with
  injectable clients for offline testing.
- **Pages open during a check** — checks and the dashboard share one thread
  (`main.py --with-web`), so a check's long work is written as generators
  (`…_steps`) and run in slices of 10 ms, with waiting pages let in between
  (`src/utils/pacing.py`). On a copy of the database with 5,550 ads, the slowest
  page took half a second during a check instead of waiting 10 for it to end.
  Alerts are sent in one go. A second thread would be worse: beside a busy one
  the dashboard took 34 seconds, as a page gives up its turn at every row it
  reads.
- **Honest fetching** — requests carry the configured `user_agent`. If a source
  refuses or answers with a bot-check page, the app does not try to get around
  it and leaves that source alone for 6 hours.
- **Cautious expiry** — a listing missing from a fetch that read every page
  of the whole marketplace is marked expired. After a partial fetch, or one
  that read only part of it (always the case with a price range), only
  listings unseen for 7 days are.
- **Offline benchmarks** — hardware scores come from `data/benchmarks.json`,
  refreshed by hand with `scripts/update_benchmarks.py`, so scoring needs no
  network and is the same in every check.
- **Pydantic config validation** — `src/config.py` aggregates *all* schema and
  semantic errors (unknown fields, bad weight sums, etc.) into one
  `ConfigError` before anything runs.
- **Pure-function scoring engine** — `src/services/scoring_engine.py` takes
  normalized specs + benchmark scores + profile weights and returns scores and
  human-readable explanations; no I/O, trivially testable.
- **Versioned SQLite schema** — single `Storage` facade with forward
  migrations (currently v5) covering listings, specs, scores, price history,
  notification history (source-scoped), cache and run logs.

## 8. Adding New Sources

1. **Create an adapter** in `src/sources/` inheriting from `BaseSourceAdapter`
   and implement `fetch_raw_listings` (plus the parsing hooks your site needs):

   ```python
   from .base import BaseSourceAdapter

   class EkupiAdapter(BaseSourceAdapter):
       name = "ekupi_ba"

       async def fetch_raw_listings(self, ...):
           ...  # page through ekupi.ba category results, yield raw dicts
   ```

2. **Register it** in the adapter registry (`src/services/scheduler.py`):

   ```python
   ADAPTER_REGISTRY: dict[str, type[BaseSourceAdapter]] = {
       "olx": OlxAdapter,
       "ekupi": EkupiAdapter,   # <-- new
   }
   ```

3. **Enable it in `config.json`** with a matching `adapter_type`:

   ```json
   { "name": "ekupi_ba", "adapter_type": "ekupi", "enabled": true,
     "base_url": "https://www.ekupi.ba", "currency": "BAM", "international": false }
   ```

Scaffolds/planned adapters: **ekupi.ba**, **laptopi.ba**, **ebay.com**
(the latter exercising the international price/customs pipeline). Write unit
tests for the adapter against saved HTML fixtures (see
`tests/fixtures/olx/`) before enabling it.

## 9. Testing

```bash
# Full suite (unit + integration), quiet
python -m pytest tests/ -q

# With coverage report
python -m pytest tests/ --cov=src

# One module, verbose
python -m pytest tests/unit/test_web.py -v
```

The suite is fully **offline**: HTTP layers use injected mock transports,
storage uses `tmp_path` SQLite databases, and schedulers use fake clocks.
GitHub also runs it for every pull request (`.github/workflows/tests.yml`).

`tests/fixtures/checked_ads.json` has 200 real ads from December 2026 with what
a person reads in them, without personal data. `tests/unit/test_checked_ads.py`
compares the parser with them part by part and lists its few known mistakes
there: 7 of 1,318 parts. A change to the parser that misreads one more fails.

## 10. Project Structure

```
.
├── main.py                     # CLI entry point (--run-now / loop / --web-only / --with-web)
├── config.json                 # Default configuration (merge config.local.json for overrides)
├── requirements.txt
├── pytest.ini
├── docs/PRD.md                 # Product requirements document
├── data/
│   ├── benchmarks.json         # PassMark CPU/GPU scores, 0–100 (committed)
│   └── deals.db                # SQLite database — created at runtime
├── scripts/
│   └── update_benchmarks.py    # Rebuild data/benchmarks.json from PassMark's lists
├── src/
│   ├── config.py               # Pydantic config loading/validation
│   ├── models/domain.py        # Pydantic domain models (listing, specs, scores, run log)
│   ├── sources/                # BaseSourceAdapter ABC, OLX adapter + page decoder, makers' spec catalogs
│   ├── services/
│   │   ├── scheduler.py        # PipelineScheduler, ADAPTER_REGISTRY, APScheduler loop
│   │   ├── run_progress.py     # How far the check in progress is (the progress bar)
│   │   ├── best_case.py        # Whether reading an ad's page could make it a deal
│   │   ├── listing_parser.py   # Raw listing → structured specs
│   │   ├── spec_normalizer.py  # Unit/format normalization
│   │   ├── laptop_models.py    # Laptop models and part numbers named in an ad
│   │   ├── model_inference.py  # CPU/GPU taken from other ads for the same laptop
│   │   ├── catalog_check.py    # The ad compared with the maker's specs for its laptop
│   │   ├── macbooks.py         # Apple-silicon MacBooks' specs, Intel ones' CPUs and graphics cards
│   │   ├── hardware_benchmarks.py        # CPU/GPU scores: hand-set figures, benchmarks.json, estimates
│   │   ├── family_cpu.py                 # scores a CPU named only by its family from other ads
│   │   ├── integrated_graphics.py        # The graphics built into each laptop CPU
│   │   ├── scoring_engine.py   # Pure weighted scoring + explanations
│   │   ├── market_price.py     # What ads with the same hardware ask (the price score's market side)
│   │   ├── faults.py           # Faults told in the description
│   │   ├── condition.py        # The condition an ad is judged by
│   │   ├── cpu_age.py          # The year a CPU came out
│   │   ├── memory_power.py     # Memory channels and power limits of built-in graphics
│   │   ├── alert_threshold.py  # The score each profile announces from (its best few percent)
│   │   ├── accuracy.py         # Daily figures on how well ads are read and prices predicted
│   │   ├── profile_presets.py  # Premade profiles + the "help me choose" survey
│   │   ├── notification_service.py        # Alerts in the terminal and on the desktop
│   │   └── digest.py           # When the daily/weekly deal digest is due, and its deals
│   ├── storage/database.py     # Storage facade, schema v6 + migrations
│   ├── utils/                  # formatters, logger, rate_limit, places (BiH cities),
│   │                           # pacing (long work in slices, so that pages open meanwhile),
│   │                           # i18n (the chosen language) + serbian (its texts)
│   └── web/                    # FastAPI dashboard (Module 10)
│       ├── app.py              # create_app(storage, config) factory
│       ├── deal_queries.py     # Dashboard SQL
│       ├── kept_market.py      # The ads kept in memory while "Help me choose" is answered
│       ├── catalog.py          # Deals filters and their counts
│       ├── presenters.py       # Status strip, score notes, links, price chart
│       ├── routes/             # dashboard, deals, profiles, premade profiles, logs, settings, editors, run check
│       ├── templates/          # Jinja2 pages (base + 8 views + 404, shared macros)
│       └── static/             # style.css, check-progress.js (the progress bar), profile-helper.js
└── tests/
    ├── conftest.py
    ├── fakes/                  # Scheduler/notification test doubles
    ├── fixtures/checked_ads.json  # 200 ads read by hand
    ├── fixtures/olx/           # Saved HTML pages for adapter tests
    ├── fixtures/benchmarks/    # Trimmed PassMark list pages for the sync script's tests
    ├── unit/                   # Per-module test suites (config … web)
    └── integration/
```

## 11. Troubleshooting

| Problem | Fix |
|---|---|
| `No module named pytest` (or fastapi/httpx) | You're outside the venv or skipped install: `source .venv/bin/activate && pip install -r requirements.txt` |
| A CPU or GPU shows "—" for its score | Neither PassMark's lists nor the estimates know it (the deal page says so). If PassMark has listed it since, run `python scripts/update_benchmarks.py`. Otherwise add it to `CPU_EXACT_SCORES` / `GPU_EXACT_SCORES` in `src/services/hardware_benchmarks.py`, under the key `benchmark_key()` gives its name (`"Apple M1 GPU"` → `"apple m1"`). A figure there also overrides a wrong one from PassMark. |
| `benchmark dataset … not found` (or `unreadable`) in the logs | `data/benchmarks.json` is missing or damaged, so every hardware score is an estimate. Restore it with `git checkout data/benchmarks.json`, or rebuild it with `python scripts/update_benchmarks.py`. |
| `update_benchmarks.py` says `answered HTTP 403` or `only N CPUs read` | PassMark refused the request or changed its page; the old file was kept. Try again later, or save the two list pages from a browser and pass them with `--from-html`. |
| "blocked during fetch" / "blocked the app" in the logs | OLX refused the automated request. The app does not get around this (PRD §3.1) and asks again after 6 hours or a restart. Ask OLX for permission or API access. |
| Config error mentioning "weights must sum to a positive value" | Every active profile needs non-empty `weights` summing > 0 (intentional PRD §5.2 rule). |
| Dashboard shows "No deals found." everywhere | Expected on a fresh DB — run `python main.py --run-now` once (or wait for the scheduler loop). |

## 12. Contributing & License

Contributions follow **test-first development**: add/adjust unit tests under
`tests/unit/` (offline, dependency-injected), keep the full suite green
(`python -m pytest tests/ -q`), and update this README for new behaviour.
Please keep changes scoped per module and avoid weakening config validation
rules without discussion.

Licensed under the **MIT License** (placeholder — see `LICENSE`, to be added).

## 13. Roadmap

- 📱 Mobile push notifications (ntfy/Pushover channels)
- 🐳 Docker containerization (one-command scheduler + dashboard image)
- 🔌 Full implementations of the **eBay**, **ekupi.ba** and **laptopi.ba** adapters
