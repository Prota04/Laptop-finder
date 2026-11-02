"""Storage Layer (PRD §21.7). Scaffold only — no logic.

Planned: SQLite persistence (stdlib sqlite3) at database.path from config.
Tables: listings, price_history, profiles, notifications, nanoreview_cache,
run_logs. Unique key: listing_id. Dedup + price-change detection.
"""
