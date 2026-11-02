## Build an OLX.ba Laptop Deal Monitoring App Using NanoReview for Spec Comparison

You are tasked with designing and building an application that periodically checks **olx.ba**, specifically the laptops category, and identifies the best currently available laptop deals based on user-defined preferences.

The app should run automatically at a configurable interval, for example every **10 minutes**, collect or retrieve laptop listing data, compare it against the user’s preferences, score the listings, and present or notify the user about the best deals.

To determine which laptop has better hardware, better CPU, better GPU, or better overall performance, the app should use **NanoReview** as the primary hardware comparison and benchmark reference whenever possible.

The app must be designed with reliability, configurability, and legal/ethical data access in mind.

---

# 1. Main Goal

Create an automated laptop deal tracker for **olx.ba**.

The app should:

1. Periodically fetch or check laptop listings from olx.ba.
2. Filter listings based on user-provided criteria.
3. Determine which listings are the “best deals” according to configurable rules.
4. Use **NanoReview** to compare laptop hardware, CPUs, GPUs, and overall performance.
5. Store historical listing data to detect new listings and price changes.
6. Notify the user or display results through a user interface.
7. Allow the user to customize what “best” means based on price, performance, condition, battery life, RAM, CPU, GPU, storage, location, urgency, and other factors.

---

# 2. Core Problem

Users looking for good laptop deals on OLX.ba need to refresh the site repeatedly and manually compare many listings.

The app should solve this by continuously monitoring listings and ranking them according to the user’s personal definition of a good deal.

For example:

- A student may want the cheapest usable laptop with at least 16 GB RAM and an SSD.
- A gamer may want the best GPU under a certain price.
- A professional may prioritize battery life, condition, and warranty.
- A reseller may prioritize underpriced listings with high resale potential.

Because laptop names and specifications can be confusing, the app should not rely only on marketing terms such as “i5,” “i7,” “Ryzen 5,” or “RTX.”

Instead, the app should use **NanoReview** to determine which CPU, GPU, or laptop configuration is objectively better when comparing similar listings.

---

# 3. Data Sources

The app should use two main data sources:

## 3.1 Listing Source: OLX.ba

The app should target:

- Website: **olx.ba**
- Category: Computers / Laptops, or equivalent category path
- Region: Bosnia and Herzegovina, unless the user chooses a different filter if available

The app should ideally use:

1. An official OLX API if available.
2. Structured website search endpoints if accessible and permitted.
3. HTML parsing only if allowed by OLX’s terms of service and robots policy.

Important:

- The app must respect olx.ba terms of service.
- Avoid aggressive scraping.
- Use reasonable rate limits.
- Do not bypass anti-bot protections in a way that violates the platform’s rules.
- If direct automated access is not allowed, the app may instead rely on RSS, official API, user-provided export, or browser-assisted retrieval.

## 3.2 Hardware Comparison Source: NanoReview

The app should use **NanoReview** as the primary external reference for comparing hardware performance.

NanoReview may be used to determine:

- Which CPU is better.
- Which GPU is better.
- Which laptop chipset or configuration is better.
- Relative performance scores.
- Gaming performance, if available.
- Productivity performance, if available.
- Battery efficiency or battery-related scores, if available.
- Overall device ranking when comparing laptop models.

The app should use NanoReview whenever a listing contains enough hardware information to make a comparison.

Examples:

```text
Listing A: Intel Core i5-1240P, RTX 3050
Listing B: Intel Core i7-1165G7, Iris Xe

Use NanoReview to determine that Listing A has stronger overall CPU/GPU performance, even though Listing B says “i7.”
```

Or:

```text
Listing A: Ryzen 5 5500U
Listing B: Intel Core i5-10210U

Use NanoReview to determine which CPU is better and by how much.
```

The app should not assume that “i7” is always better than “i5,” or that “RTX” is always better than “GTX,” without checking performance data from NanoReview or another trusted benchmark source.

---

# 4. Scheduling and Monitoring Behavior

The app should run automatically every **X minutes**, where the default is **10 minutes**.

The interval should be configurable.

Example configuration:

```json
{
  "check_interval_minutes": 10
}
```

Each run should perform the following steps:

1. Load active user search profiles.
2. Fetch the latest laptop listings from olx.ba.
3. Parse and normalize listing data.
4. Extract CPU, GPU, RAM, storage, and other specs.
5. Use NanoReview to compare and score detected hardware.
6. Detect new listings.
7. Detect price changes for existing listings.
8. Exclude already-seen listings if the user wants only new deals.
9. Filter out listings that do not meet mandatory requirements.
10. Score remaining listings.
11. Rank listings.
12. Save results.
13. Notify the user or update the dashboard.

The app should handle failures gracefully. If a fetch fails, it should retry with backoff and log the failure.

If NanoReview is temporarily unavailable, the app should fall back to a cached NanoReview database or an internal benchmark table.

---

# 5. User Input and Deal Preferences

The user should be able to define what “best” means through a form, configuration file, or settings screen.

The app should support both mandatory filters and weighted preferences.

## 5.1 Mandatory Filters

These are hard requirements. A laptop must satisfy all of them to be considered.

Possible mandatory filters:

- Minimum price
- Maximum price
- Minimum RAM
- Minimum storage capacity
- Required storage type:
  - SSD required
  - HDD allowed
  - NVMe required
- Minimum CPU performance tier
- Required GPU tier
- Required operating system:
  - Windows 10
  - Windows 11
  - Linux
  - macOS
  - No OS / Free DOS
- Minimum screen size
- Maximum screen size
- Required condition:
  - New
  - Used
  - Refurbished
  - Damaged / for parts allowed or not
- Required warranty
- Required seller type:
  - Private seller
  - Business / store
- Location or shipping preferences
- Must include photos
- Minimum photos count
- Exclude listings with unclear descriptions
- Exclude listings older than a certain age, for example only show listings from the last 24 hours

Example:

```json
{
  "price_min": 300,
  "price_max": 800,
  "ram_min_gb": 16,
  "storage_min_gb": 512,
  "storage_type_required": "SSD",
  "condition_allowed": ["used", "refurbished"],
  "warranty_required": false,
  "listing_max_age_hours": 24
}
```

## 5.2 Weighted Preferences

These determine how “good” a laptop is among those that pass mandatory filters.

The user can assign weights to different attributes.

Example scoring priorities:

- Low price
- High CPU performance according to NanoReview
- High GPU performance according to NanoReview
- High RAM
- Large SSD
- Better battery health
- Better condition
- Warranty included
- Newer listing
- Seller rating
- Good photos
- Detailed description
- Location nearby
- Negotiable price

Example:

```json
{
  "weights": {
    "price_value": 35,
    "nanoreview_cpu_score": 20,
    "nanoreview_gpu_score": 15,
    "ram": 10,
    "storage": 10,
    "battery_health": 5,
    "condition": 5
  }
}
```

The app should normalize these weights so they total 100%.

---

# 6. Use of NanoReview for Determining Better Specs

The app should use **NanoReview** as the primary authority for comparing hardware when determining which laptop has better specs.

This applies especially to:

- CPU comparison
- GPU comparison
- Integrated graphics comparison
- Laptop performance comparison
- Performance-per-price ranking
- Detecting misleading listings where a lower-tier newer chip beats an older “higher branding” chip

The app should not rely only on names like:

```text
i3, i5, i7, i9
Ryzen 3, Ryzen 5, Ryzen 7
GTX, RTX
```

Instead, it should normalize the detected hardware and query NanoReview for relative performance data.

## 6.1 NanoReview Comparison Targets

The app should attempt to retrieve or cache data for:

- CPU model
- GPU model
- Laptop model, if identifiable
- Integrated graphics model
- Performance class
- Benchmark score
- Gaming score
- Productivity score
- Battery efficiency score, if available

Example hardware entries:

```text
Intel Core i5-1240P
Intel Core i7-1165G7
AMD Ryzen 5 5500U
AMD Ryzen 7 5800H
NVIDIA GeForce GTX 1650
NVIDIA GeForce RTX 3050 Laptop
Intel Iris Xe Graphics
AMD Radeon Graphics
```

## 6.2 How NanoReview Should Be Used

For every parsed listing, the app should:

1. Detect CPU and GPU names from title, structured attributes, and description.
2. Normalize the names into a standard format.
3. Check local NanoReview cache.
4. If not cached, query NanoReview for the hardware model.
5. Extract relevant benchmark scores or ranking data.
6. Store the result locally to reduce repeated requests.
7. Use the NanoReview score as part of the final deal score.
8. Compare listings against each other using normalized NanoReview performance values.

Example:

```text
Listing A:
  CPU: Intel Core i5-1240P
  GPU: NVIDIA RTX 3050

Listing B:
  CPU: Intel Core i7-1165G7
  GPU: Intel Iris Xe

NanoReview comparison:
  i5-1240P > i7-1165G7
  RTX 3050 > Iris Xe

Result:
  Listing A should score higher for performance.
```

## 6.3 NanoReview Data Fields

The app should try to store the following NanoReview-derived fields when available:

```json
{
  "hardware_type": "cpu",
  "name": "Intel Core i5-1240P",
  "nanoreview_name": "Intel Core i5-1240P",
  "nanoreview_score": 74.2,
  "performance_class": "upper mid-range",
  "gaming_score": 68.5,
  "productivity_score": 76.1,
  "battery_efficiency_score": 81.3,
  "release_year": 2022,
  "source_url": "https://nanoreview.net/...",
  "fetched_at": "2026-11-03T12:00:00Z"
}
```

For GPUs:

```json
{
  "hardware_type": "gpu",
  "name": "NVIDIA GeForce RTX 3050 Laptop",
  "nanoreview_name": "NVIDIA GeForce RTX 3050 Laptop",
  "nanoreview_score": 61.9,
  "gaming_score": 70.2,
  "performance_class": "entry gaming",
  "source_url": "https://nanoreview.net/...",
  "fetched_at": "2026-11-03T12:00:00Z"
}
```

## 6.4 NanoReview Caching

Because the app may check every 10 minutes, it should not repeatedly query NanoReview for the same CPU or GPU.

The app should cache NanoReview results locally.

Recommended cache behavior:

- Cache CPU scores permanently unless manually refreshed.
- Cache GPU scores permanently unless manually refreshed.
- Cache laptop model scores for a configurable period.
- Refresh cache only when:
  - A new hardware model is encountered.
  - The user manually requests a refresh.
  - The cached entry is older than a configured expiry period.

Example cache setting:

```json
{
  "nanoreview_cache": {
    "cpu_cache_days": 365,
    "gpu_cache_days": 365,
    "laptop_cache_days": 30
  }
}
```

## 6.5 NanoReview Rate Limiting

The app must not overload NanoReview.

Rules:

- Use caching aggressively.
- Only query new or unknown hardware models.
- Add delays between external requests.
- Respect NanoReview terms of service.
- If NanoReview provides an official API, prefer the API over scraping.
- If no API exists, use minimal, polite requests.
- Do not bypass access restrictions.
- Stop querying if rate-limited or blocked.

Example:

```json
{
  "nanoreview_request_delay_seconds": 3,
  "nanoreview_timeout_seconds": 20,
  "nanoreview_max_new_lookups_per_run": 20
}
```

## 6.6 NanoReview Fallback Behavior

If NanoReview cannot be reached, the app should fall back gracefully.

Fallback order:

1. Use locally cached NanoReview data.
2. Use a built-in offline benchmark table.
3. Use heuristic estimation based on CPU family and generation.
4. Mark the listing as having low-confidence hardware comparison.
5. Still display the listing, but reduce the confidence score.

Example fallback message:

```text
NanoReview data unavailable for “Intel Core i5-1240P.”
Using cached benchmark score.
Confidence: Medium.
```

Or:

```text
Unknown GPU detected.
No NanoReview score available.
Listing ranked with reduced confidence.
```

---

# 7. Definition of “Best Deal”

The app should support multiple modes for defining “best.”

## Mode A: Cheapest Acceptable Laptop

The app ranks listings primarily by lowest price while still satisfying minimum hardware requirements.

Useful for users who only need a functional laptop at the lowest cost.

NanoReview should still be used to confirm that the hardware meets a minimum performance threshold.

## Mode B: Best Performance per Price

The app uses NanoReview performance scores and ranks listings by:

```text
nanoreview_performance_score / price
```

Useful for gaming, video editing, programming, or demanding workloads.

Example:

```text
Listing A:
  NanoReview combined score: 78
  Price: 900 BAM
  Performance per price: 0.0867

Listing B:
  NanoReview combined score: 65
  Price: 650 BAM
  Performance per price: 0.1000

Listing B may be ranked higher for value, depending on user weights.
```

## Mode C: Best Value Score

A weighted score combining:

- Price
- NanoReview CPU score
- NanoReview GPU score
- RAM
- Storage
- Condition
- Warranty
- Battery
- Listing freshness
- Seller reliability

This is the recommended default.

## Mode D: Reseller Opportunity

The app estimates market value and looks for underpriced listings.

NanoReview can help determine whether the hardware inside a listing is stronger than the price suggests.

## Mode E: Custom User Formula

Advanced users may define a custom scoring formula or weighted preferences.

---

# 8. Listing Data Model

Each listing should be normalized into a structured object.

Suggested fields:

```json
{
  "listing_id": "unique_olx_listing_id",
  "url": "https://www.olx.ba/...",
  "title": "Laptop Dell Latitude 7490 i5 8th 16GB 512GB SSD",
  "price": 550,
  "currency": "BAM",
  "negotiable": true,
  "condition": "used",
  "category": "laptops",
  "location": "Sarajevo",
  "posted_at": "2026-11-03T10:15:00Z",
  "seller_name": "Seller",
  "seller_type": "private",
  "seller_rating": null,
  "images_count": 5,
  "description": "Full text...",
  "raw_attributes": {
    "RAM": "16 GB",
    "Storage": "512 SSD",
    "CPU": "Intel Core i5-8350U",
    "GPU": "Intel UHD Graphics 620"
  },
  "parsed_specs": {
    "cpu": {
      "raw": "Intel Core i5-8350U",
      "normalized_name": "Intel Core i5-8350U",
      "brand": "Intel",
      "family": "Core i5",
      "generation": 8,
      "model": "8350U",
      "nanoreview_score": null,
      "nanoreview_source_url": null
    },
    "gpu": {
      "raw": "Intel UHD Graphics 620",
      "normalized_name": "Intel UHD Graphics 620",
      "nanoreview_score": null,
      "nanoreview_source_url": null
    },
    "ram_gb": 16,
    "storage_gb": 512,
    "storage_type": "SSD",
    "screen_size_inches": 14.0,
    "battery_health": null,
    "operating_system": null
  },
  "nanoreview_comparison": {
    "cpu_score": null,
    "gpu_score": null,
    "combined_performance_score": null,
    "confidence": "pending"
  },
  "first_seen_at": "2026-11-03T10:20:00Z",
  "last_seen_at": "2026-11-03T10:20:00Z",
  "price_history": [
    {
      "price": 550,
      "seen_at": "2026-11-03T10:20:00Z"
    }
  ],
  "status": "active"
}
```

---

# 9. Parsing Hardware Information

OLX listings may have inconsistent titles and descriptions. The app should attempt to extract important specifications automatically.

It should parse or estimate:

- CPU
- GPU
- RAM
- Storage size
- Storage type: HDD, SSD, NVMe
- Screen size
- Battery condition
- Warranty
- Condition
- Operating system
- Charger included
- Physical defects
- Keyboard backlight
- RAM slots / upgradeability if mentioned

Examples:

```text
"i5 8250U 8GB 256 SSD"
→ CPU: i5-8250U
→ RAM: 8GB
→ Storage: 256GB SSD

"Ryzen 5 5500U 16/512"
→ CPU: Ryzen 5 5500U
→ RAM: 16GB
→ Storage: 512GB

"GeForce GTX 1650"
→ GPU: GTX 1650

"baterija odlična"
→ Battery likely good, but should be treated as text hint, not exact percentage

"oštećen ekran"
→ Damaged screen, should reduce score or filter out if user excludes damaged items
```

After parsing, the app should normalize CPU and GPU names and send them to NanoReview lookup.

Examples:

```text
Raw: "i5 1240P"
Normalized: "Intel Core i5-1240P"

Raw: "R5 5500U"
Normalized: "AMD Ryzen 5 5500U"

Raw: "RTX3050"
Normalized: "NVIDIA GeForce RTX 3050 Laptop"

Raw: "Iris Xe"
Normalized: "Intel Iris Xe Graphics"
```

If the parser cannot confidently extract a specification, the app should:

- Mark that field as unknown.
- Reduce confidence in the NanoReview comparison.
- Optionally still show the listing with a warning.

---

# 10. CPU and GPU Comparison Using NanoReview

The app should use NanoReview to determine which hardware is better.

It should not rely only on branding.

For example:

```text
Intel Core i5-1240P vs Intel Core i7-7500U
```

A simple brand-based assumption might incorrectly favor the older “i7.”

NanoReview comparison should allow the app to recognize that the newer i5 may be significantly faster.

## 10.1 CPU Comparison Example

```text
CPU A: Intel Core i5-1240P
CPU B: Intel Core i7-1165G7

NanoReview result:
  CPU A score: 74
  CPU B score: 63

Winner: CPU A
```

The app should store:

```json
{
  "cpu_comparison": {
    "cpu_a": "Intel Core i5-1240P",
    "cpu_b": "Intel Core i7-1165G7",
    "winner": "cpu_a",
    "score_difference": 11,
    "source": "NanoReview"
  }
}
```

## 10.2 GPU Comparison Example

```text
GPU A: NVIDIA GeForce RTX 3050 Laptop
GPU B: NVIDIA GeForce GTX 1650 Laptop

NanoReview result:
  GPU A score: 62
  GPU B score: 48

Winner: GPU A
```

## 10.3 Combined Laptop Performance Comparison

The app should combine CPU and GPU scores according to the user’s selected use case.

For general use:

```json
{
  "cpu_weight": 0.7,
  "gpu_weight": 0.3
}
```

For gaming:

```json
{
  "cpu_weight": 0.4,
  "gpu_weight": 0.6
}
```

For creative work:

```json
{
  "cpu_weight": 0.6,
  "gpu_weight": 0.4
}
```

Formula:

```text
nanoreview_combined_score =
  cpu_nanoreview_score * cpu_weight +
  gpu_nanoreview_score * gpu_weight
```

The app should then rank listings by:

```text
final_deal_score =
  price_score * weight_price +
  nanoreview_combined_score * weight_performance +
  ram_score * weight_ram +
  storage_score * weight_storage +
  condition_score * weight_condition +
  freshness_score * weight_freshness +
  confidence_score * weight_confidence
```

---

# 11. Deal Scoring Algorithm

The app should produce a final score from 0 to 100.

A suggested formula:

```text
final_score =
  price_score * weight_price +
  nanoreview_performance_score * weight_performance +
  ram_score * weight_ram +
  storage_score * weight_storage +
  condition_score * weight_condition +
  freshness_score * weight_freshness +
  confidence_score * weight_confidence
```

Each component should be normalized from 0 to 100.

## 11.1 Price Score

Price score should favor lower prices relative to the user’s budget and similar listings.

Simple version:

```text
price_score = 100 * (max_price - price) / (max_price - min_price)
```

Better version:

```text
price_score = compare price against estimated fair market value for similar specs and NanoReview performance
```

## 11.2 NanoReview Performance Score

Use normalized NanoReview CPU and GPU data.

Example:

```text
nanoreview_cpu_score = normalized from 0 to 100
nanoreview_gpu_score = normalized from 0 to 100
nanoreview_combined_score = weighted CPU/GPU score
```

The app should not use raw NanoReview numbers directly if they are on a different scale. It should normalize them against known CPU/GPU performance ranges.

Example normalization:

```text
NanoReview CPU score 0–100 → performance score 0–100
```

If NanoReview uses another scale, convert it internally.

## 11.3 RAM Score

Example:

```text
4 GB = low
8 GB = acceptable
16 GB = good
32 GB = excellent
64 GB = very high
```

RAM score can saturate after 16 or 32 GB depending on user needs.

## 11.4 Storage Score

Consider:

- Capacity
- Storage type
- Whether SSD is present

Example:

```text
HDD only = low
256 GB SSD = moderate
512 GB SSD = good
1 TB SSD = excellent
```

## 11.5 Condition Score

Based on listing condition and description.

Examples:

```text
New = 100
Refurbished with warranty = 85
Used, excellent = 75
Used, good = 60
Used, visible wear = 45
Damaged / for parts = 10 or excluded
```

## 11.6 Freshness Score

Newer listings are more likely to still be available.

```text
less than 1 hour = 100
less than 6 hours = 85
less than 24 hours = 70
less than 72 hours = 40
older = 20
```

## 11.7 Confidence Score

If specifications are missing or NanoReview data is unavailable, lower the confidence.

Examples:

- CPU and GPU parsed, NanoReview score available: 100
- CPU parsed, GPU unknown: 75
- Only title available: 40
- Many important fields missing: 20
- NanoReview unavailable and no cache exists: 30

The final app can show:

```text
Deal Score: 87/100
Confidence: High
NanoReview CPU Score: 72
NanoReview GPU Score: 45
Reason: Strong CPU, 16 GB RAM, 512 GB SSD, price below average
```

---

# 12. User Search Profiles

The app should allow multiple saved search profiles.

Example profiles:

1. **Cheap Student Laptop**
   - Max price: 500 BAM
   - Minimum RAM: 8 GB
   - SSD required
   - Prioritize price and condition
   - Use NanoReview to exclude extremely weak CPUs

2. **Programming Laptop**
   - Max price: 1200 BAM
   - Minimum RAM: 16 GB
   - Minimum storage: 512 GB
   - Prioritize CPU and RAM
   - Use NanoReview CPU score as a major ranking factor

3. **Budget Gaming Laptop**
   - Max price: 1500 BAM
   - Minimum GPU: GTX 1650 or equivalent NanoReview GPU score
   - Prioritize GPU and price
   - Use NanoReview GPU score as a major ranking factor

4. **Business / Office Laptop**
   - Max price: 700 BAM
   - Good condition
   - Warranty preferred
   - SSD required
   - Use NanoReview to ensure CPU is not too old or weak

Each profile should have:

- Name
- Active / inactive status
- Mandatory filters
- Scoring weights
- NanoReview minimum thresholds
- Notification preferences
- Minimum score required for notification
- Minimum deal age / maximum deal age
- Whether to include already seen listings

---

# 13. Notification Behavior

The app should notify the user when a new high-quality deal is found.

Notification rules should be configurable.

Possible triggers:

- New listing matches all mandatory filters.
- Deal score exceeds a threshold.
- NanoReview performance score exceeds a threshold.
- Price drops on an existing listing.
- Listing price is below estimated market value.
- Listing has better NanoReview performance than other listings in the same price range.
- New listing contains keywords such as:
  - “hitno”
  - “snizeno”
  - “akcija”
  - “garancija”
  - “novo”
  - “zamjena”

The app should avoid spamming the user.

Options:

- Notify immediately for deals above a high score.
- Batch normal deals into a periodic summary.
- Mute listings below a certain score.
- Only notify if the deal is new.
- Only notify once per listing unless the price changes.

Possible notification channels:

- Desktop notification
- Email
- Telegram bot
- Discord webhook
- Browser dashboard
- SMS, if integrated later

Example notification:

```text
New OLX Deal Found

Title: Lenovo ThinkPad T14 Gen 2, Ryzen 5, 16GB, 512GB SSD
Price: 750 BAM
Deal Score: 91/100
NanoReview CPU Score: 68
NanoReview GPU Score: 35
Reason: Excellent CPU/RAM ratio, SSD, recent listing
Location: Sarajevo
Posted: 18 minutes ago
Link: https://www.olx.ba/...

Matched profile: Programming Laptop
```

---

# 14. User Interface Requirements

The app should provide a simple dashboard.

At minimum, it should show:

1. Active search profiles.
2. Latest matched deals.
3. Deal score.
4. Price.
5. Key specs.
6. NanoReview CPU score.
7. NanoReview GPU score.
8. Combined NanoReview performance score.
9. Listing age.
10. Link to the OLX listing.
11. Reason why this deal is recommended.
12. Confidence level.
13. Whether the listing is new or previously seen.
14. Price history if available.
15. Status of the monitoring service.

Example dashboard table:

```text
Score | Price | Title | CPU | CPU NR Score | GPU | GPU NR Score | RAM | Storage | Age | Link
92    | 650   | ThinkPad T480 | i5-8350U | 34 | UHD 620 | 12 | 16GB | 512 SSD | 12m | Open
88    | 900   | Legion 5 | Ryzen 5 4600H | 58 | GTX 1650 | 48 | 16GB | 512 SSD | 34m | Open
```

Each deal should also show an explanation:

```text
Why this deal?
- Price is 12% below similar listings.
- NanoReview CPU score is higher than average in this price range.
- 16 GB RAM meets requirement.
- SSD and good GPU.
- Posted recently.
- No obvious damage keywords detected.
```

---

# 15. Data Storage

The app should store data persistently.

Recommended storage options:

- SQLite for a lightweight local app.
- PostgreSQL for a more scalable server app.
- JSON files only for prototype mode.

The database should store:

- Listings
- Search profiles
- Score history
- Price history
- NanoReview hardware cache
- Notification history
- Fetch run logs
- Parsing failures
- User preferences

The app should avoid duplicate listings.

Use `listing_id` as the unique key.

If a listing appears again:

- Update `last_seen_at`.
- Update price if changed.
- Add to price history if changed.
- Recalculate score if user preferences changed or listing data changed.
- Reuse cached NanoReview scores for known CPUs/GPUs.

---

# 16. Duplicate and Spam Prevention

The app should prevent repeated notifications for the same listing.

Rules:

- If a listing was already notified, do not notify again unless:
  - Price decreases.
  - Score increases significantly due to user settings change.
  - User explicitly requests re-notification.
- If a listing expires or disappears, mark it inactive.
- If a listing reappears with a different URL but same content, attempt to detect duplicates using:
  - Title similarity
  - Price
  - Location
  - Seller
  - Image hashes if available

---

# 17. Error Handling

The app should handle common issues gracefully.

Potential issues:

- OLX is unreachable.
- Request is blocked or rate limited.
- HTML structure changed.
- Listing price is missing.
- Price is listed as “Gratis,” “Po dogovoru,” or missing.
- Listing is sponsored or promoted and should not be treated as a normal deal.
- Listing is not actually a laptop.
- Listing is in another category.
- Listing has no description.
- Listing is too old.
- Currency parsing fails.
- NanoReview is unavailable.
- NanoReview does not recognize a CPU or GPU.
- NanoReview page structure changes.

Rules:

- Do not crash on malformed listings.
- Log parsing problems.
- Mark missing fields as null.
- Lower confidence score for incomplete listings.
- Exclude listings with unknown price unless user allows “price on request.”
- Treat “Gratis” or “0” prices as suspicious unless user allows them.
- If NanoReview fails, use cached or fallback benchmark data.

---

# 18. Performance and Resource Usage

Because the app checks every 10 minutes, it should be efficient.

Requirements:

- Only fetch necessary OLX pages.
- Only query NanoReview for unknown hardware.
- Respect rate limits for both OLX and NanoReview.
- Cache results where appropriate.
- Avoid repeated requests for unchanged data.
- Use asynchronous processing if checking multiple pages or profiles.
- Keep CPU and memory usage low.
- Use timeouts for all network requests.

Example:

```text
OLX request timeout: 20 seconds
NanoReview request timeout: 20 seconds
Retries: 3
Retry backoff: 10s, 30s, 60s
```

---

# 19. Security and Privacy

The app should:

- Store user preferences locally unless the user chooses cloud notifications.
- Not collect unnecessary personal data.
- Protect notification credentials.
- Allow users to edit/delete profiles.
- Not expose fetched data publicly.
- If using Telegram/Discord/email, store API tokens securely.
- Store cached NanoReview data locally without tracking users.

---

# 20. Legal and Ethical Constraints

The app should operate responsibly.

It must:

- Respect olx.ba terms of service.
- Respect NanoReview terms of service.
- Respect robots.txt where applicable.
- Avoid excessive requests.
- Not scrape personal contact details unless necessary and permitted.
- Not automatically contact sellers.
- Not submit forms or interact with user accounts unless explicitly authorized.
- Provide manual user review before any action is taken.
- Allow the user to click through to OLX manually.

If automated access is not permitted by either OLX or NanoReview, the app should degrade gracefully.

Possible fallback modes:

1. Manual import mode: user pastes search URL or HTML.
2. RSS/feed mode if available.
3. Official API mode.
4. Browser extension mode that reads pages the user already opens.
5. Assisted monitoring mode that only reminds the user to check manually.
6. Offline benchmark mode if NanoReview cannot be accessed.

---

# 21. Suggested Architecture

The app should be modular.

Recommended modules:

## 21.1 Scheduler

Runs checks every configured interval.

Example:

```text
Every 10 minutes:
  fetch_olx_data()
  parse_listings()
  lookup_nanoreview_scores()
  score_data()
  notify_user()
```

## 21.2 OLX Source Adapter

Handles communication with olx.ba.

Responsibilities:

- Fetch listing pages or API responses.
- Normalize raw listing data.
- Handle pagination.
- Detect anti-scraping failures.
- Return structured raw listings.

## 21.3 Parser

Converts raw listing data into normalized laptop objects.

Responsibilities:

- Extract title, price, location, date, images.
- Extract specs from structured fields.
- Extract specs from title and description.
- Identify missing data.

## 21.4 Spec Normalizer

Converts messy text into standard spec fields.

Examples:

```text
"16GB DDR4" → ram_gb = 16
"512 SSD" → storage_gb = 512, storage_type = SSD
"i5 1135G7" → cpu_model = Intel Core i5-1135G7
"RTX3050" → gpu_model = NVIDIA GeForce RTX 3050 Laptop
```

## 21.5 NanoReview Comparison Service

Handles hardware benchmark lookup.

Responsibilities:

- Accept normalized CPU/GPU/laptop names.
- Check local cache.
- Query NanoReview when needed.
- Parse NanoReview scores.
- Normalize scores to internal scale.
- Return performance data to scoring engine.
- Handle missing or unknown hardware.
- Fall back to cached or built-in benchmark data.

## 21.6 Scoring Engine

Calculates deal scores based on user profiles.

Responsibilities:

- Apply mandatory filters.
- Normalize scores.
- Apply weights.
- Use NanoReview performance scores.
- Generate explanation.

## 21.7 Storage Layer

Handles persistence.

Responsibilities:

- Save listings.
- Save price history.
- Save profiles.
- Save notifications.
- Save NanoReview cache.
- Prevent duplicates.

## 21.8 Notification Service

Sends alerts.

Responsibilities:

- Decide whether a notification should be sent.
- Format message.
- Send via selected channel.
- Log notification history.

## 21.9 User Interface

Displays results and settings.

Possible implementations:

- Web dashboard
- Desktop app
- CLI dashboard
- Browser extension

---

# 22. Recommended Technology Stack

For a first version, use a simple and reliable stack.

Option A: Python backend with web dashboard

- Python 3.11+
- APScheduler or Celery Beat for scheduling
- Requests or HTTPX for fetching
- BeautifulSoup or Playwright if necessary
- SQLite or PostgreSQL
- FastAPI for API
- Jinja templates or simple frontend framework
- Telegram/Discord/email notifications optional

Option B: Node.js app

- Node.js
- TypeScript
- node-cron
- Axios
- Cheerio or Playwright
- SQLite or PostgreSQL
- Express or Fastify
- React dashboard optional

Option C: Desktop app

- Python or Electron
- Local SQLite
- Tray notifications
- Simple settings UI

For the first working version, prefer:

```text
Python + SQLite + local dashboard + console logs + optional Telegram notification
```

---

# 23. Configuration File Example

The app should be configurable through a file such as `config.json` or `settings.yaml`.

Example:

```json
{
  "app_name": "OLX Laptop Deal Tracker",
  "check_interval_minutes": 10,
  "currency": "BAM",
  "source": {
    "base_url": "https://www.olx.ba",
    "category": "laptops",
    "max_pages": 3,
    "request_timeout_seconds": 20,
    "delay_between_requests_seconds": 5,
    "respect_rate_limits": true
  },
  "nanoreview": {
    "enabled": true,
    "use_cache": true,
    "cache_directory": "cache/nanoreview",
    "request_delay_seconds": 3,
    "timeout_seconds": 20,
    "max_new_lookups_per_run": 20,
    "fallback_to_internal_benchmarks": true
  },
  "notification": {
    "enabled": true,
    "minimum_score": 75,
    "minimum_nanoreview_cpu_score": null,
    "minimum_nanoreview_gpu_score": null,
    "notify_only_new_listings": true,
    "notify_price_drops": true,
    "channels": ["console", "telegram"]
  },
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
        "exclude_damaged": true,
        "max_listing_age_hours": 48
      },
      "weights": {
        "price_value": 35,
        "nanoreview_cpu_score": 20,
        "nanoreview_gpu_score": 15,
        "ram": 10,
        "storage": 10,
        "condition": 10,
        "freshness": 5
      }
    }
  ]
}
```

---

# 24. Example User Flow

1. User opens the app.
2. User creates a new search profile.
3. User enters price range: 400–900 BAM.
4. User selects minimum RAM: 16 GB.
5. User selects storage: 256 GB SSD minimum.
6. User selects condition: Used or Refurbished.
7. User selects priority: Best value.
8. User enables NanoReview-based hardware comparison.
9. User enables notifications for deals with score above 80.
10. App starts checking olx.ba every 10 minutes.
11. When a matching laptop is found, the app parses CPU and GPU.
12. The app checks NanoReview for hardware performance.
13. The app scores the listing using NanoReview data and user preferences.
14. If the score is above threshold, user receives notification.
15. User clicks link and reviews the listing manually on OLX.

---

# 25. Example Output

After each run, the app could display:

```text
Run started: 2026-11-03 14:30:00
Fetched listings: 87
New listings: 6
Updated price changes: 2
Matched mandatory filters: 11
NanoReview lookups performed: 4
NanoReview cache hits: 7
Scored listings: 11
Deals above threshold: 3

Top deals:

1. Score: 93
   Title: Lenovo ThinkPad T14 Ryzen 5 PRO 16GB 512SSD
   Price: 790 BAM
   Age: 25 minutes
   NanoReview CPU Score: 68
   NanoReview GPU Score: 31
   Reason: Strong CPU, 16GB RAM, excellent price-to-performance ratio
   URL: https://www.olx.ba/...

2. Score: 88
   Title: Dell Latitude 7420 i5-1145G7 16GB 512GB
   Price: 850 BAM
   Age: 1 hour
   NanoReview CPU Score: 61
   NanoReview GPU Score: 24
   Reason: Modern CPU, good condition, recently posted
   URL: https://www.olx.ba/...

3. Score: 84
   Title: HP EliteBook 840 G8 i5 16GB 512 SSD
   Price: 890 BAM
   Age: 3 hours
   NanoReview CPU Score: 59
   NanoReview GPU Score: 22
   Reason: Good build quality, acceptable price, SSD and 16GB RAM
   URL: https://www.olx.ba/...
```

---

# 26. Edge Cases

The app should handle:

- Listings with no price.
- Listings with price in text.
- Listings that say “cijena po dogovoru.”
- Listings that are actually accessories, not laptops.
- Listings for broken laptops.
- Listings with misleading titles.
- Sponsored listings.
- Duplicate listings posted multiple times by the same seller.
- Listings removed between checks.
- OLX layout changes.
- Temporary network failures.
- Too many results requiring pagination.
- User settings that match zero listings.
- CPU/GPU models not found on NanoReview.
- Very old laptops with no meaningful NanoReview score.
- NanoReview unavailable.
- Conflicting hardware information in title and description.

---

# 27. Minimum Viable Product

The first working version should include:

1. A configuration file with price range and minimum specs.
2. A scheduled checker every 10 minutes.
3. A parser for OLX laptop listings.
4. A database to store seen listings.
5. A NanoReview lookup and cache module.
6. A simple scoring system using NanoReview CPU/GPU scores.
7. Console output showing top deals.
8. Optional desktop or Telegram notification.

The MVP does not need:

- Perfect hardware parsing.
- Machine learning.
- Full user account system.
- Advanced market value estimation.
- Mobile app.
- Multi-user cloud dashboard.

---

# 28. Future Enhancements

After the MVP, possible improvements:

- Machine learning score based on user behavior.
- Estimated market value using historical listings.
- Automatic detection of underpriced deals.
- Deeper NanoReview integration, including laptop model rankings.
- User feedback: mark deal as good/bad to improve ranking.
- Browser extension for easier data access.
- Multi-city filtering.
- Saved favorite sellers.
- Blocked sellers.
- Keyword alerts.
- Price drop graphs.
- Email digest.
- Mobile push notifications.
- Integration with other marketplaces if desired.

---

# 29. Final Instruction for Implementation

Build the app as a modular, configurable laptop deal monitor for olx.ba.

The most important requirements are:

1. Do not hardcode assumptions about what makes a deal good.
2. Let the user define mandatory filters and scoring weights.
3. Parse laptop specifications as reliably as possible.
4. Use **NanoReview** to determine which CPU, GPU, or laptop configuration is better.
5. Cache NanoReview data to avoid repeated requests.
6. Fall back gracefully if NanoReview is unavailable or a hardware model is unknown.
7. Score deals transparently.
8. Explain why a listing is recommended, including NanoReview comparison results where available.
9. Store history to avoid duplicates and detect price drops.
10. Run every 10 minutes by default.
11. Notify the user only when meaningful deals are found.
12. Respect the source websites’ rules and rate limits, including OLX and NanoReview.
13. Fail safely if website structures change or requests are blocked.

The final product should feel like a smart assistant that watches OLX continuously and tells the user:

> “These are currently the best laptop deals for your requirements, based on price, specs, and NanoReview performance comparison.”

