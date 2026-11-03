"""Storage layer — SQLite persistence (PRD §13, §21.7).

Module 2 of the implementation order. Responsibilities:

* Schema creation/migration guard (versioned ``PRAGMA user_version``).
* Listing upsert with dedup by ``listing_id`` (unique key) and fuzzy duplicate
  detection via a normalized fingerprint (title+price+location+seller).
* Price history tracking + change detection (new listing / price drop / raise).
* Score snapshot persistence (for dashboard/history queries).
* NanoReview cache table (hardware benchmark results with fetched_at for TTL).
* Notification log (prevents re-notifying; supports cooldown queries).
* Run logs (PRD §18) capped at ``max_recent_runs``.

Design notes:
* Stdlib ``sqlite3`` only — no ORM for the MVP.
* WAL journal + busy timeout for safe concurrent read (dashboard) / write
  (scheduler) access on one file.
* All datetimes stored as ISO-8601 UTC strings.
* Every public method raises :class:`StorageError` (wrapping sqlite errors) so
  callers can implement PRD §18 graceful degradation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from src.models.domain import Listing, PricePoint, RunLogEntry, ScoreResult

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 4  # v4: notifications gains `source` for composite (source, listing_id) dedupe scope

# Columns added in schema v2 for the ``listings`` table. Applied idempotently
# by ``_migrate_v1_to_v2`` so pre-existing databases upgrade in place instead
# of being dropped (PRD §13 "maintain history"). The old flat spec columns
# (cpu_model/gpu_model/ram_gb/storage_gb/storage_type/os) are superseded by
# ``parsed_specs_json`` but left untouched on legacy rows for safety.
_V2_LISTING_COLUMNS: tuple[tuple[str, str], ...] = (
    ("category", "TEXT NOT NULL DEFAULT 'laptops'"),
    ("status", "TEXT NOT NULL DEFAULT 'active'"),
    ("currency", "TEXT NOT NULL DEFAULT 'BAM'"),
    ("parsed_specs_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("images_count", "INTEGER"),
    ("seller_rating", "REAL"),
    ("description", "TEXT"),
)

# Columns added in schema v3 (multi-source refactor): marketplace id plus the
# EUR-normalized money fields (price/shipping/customs/total). Idempotent ALTERs
# via ``_migrate_v2_to_v3``; existing rows keep source='olx_ba'.
_V3_LISTING_COLUMNS: tuple[tuple[str, str], ...] = (
    ("source", "TEXT NOT NULL DEFAULT 'olx_ba'"),
    ("price_normalized", "REAL"),
    ("shipping_cost", "REAL"),
    ("shipping_cost_normalized", "REAL"),
    ("estimated_customs_tax", "REAL"),
    ("total_price_normalized", "REAL"),
    ("ships_to_target_country", "INTEGER"),
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS listings (
    listing_id      TEXT NOT NULL,
    source          TEXT NOT NULL DEFAULT 'olx_ba',
    fingerprint     TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL,
    url             TEXT,
    category        TEXT NOT NULL DEFAULT 'laptops',
    location        TEXT,
    posted_at       TEXT,
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active',
    price_bam       REAL,
    currency        TEXT NOT NULL DEFAULT 'BAM',
    price_normalized            REAL,
    shipping_cost               REAL,
    shipping_cost_normalized    REAL,
    estimated_customs_tax       REAL,
    total_price_normalized      REAL,
    ships_to_target_country     INTEGER,
    price_is_negotiable INTEGER NOT NULL DEFAULT 0,
    parsed_specs_json   TEXT NOT NULL DEFAULT '{}',
    condition       TEXT NOT NULL DEFAULT 'unknown',
    images_count    INTEGER,
    seller_rating   REAL,
    description     TEXT,
    is_sponsored    INTEGER NOT NULL DEFAULT 0,
    is_active       INTEGER NOT NULL DEFAULT 1,
    confidence      REAL NOT NULL DEFAULT 1.0,
    raw_json        TEXT NOT NULL DEFAULT '{}',
    UNIQUE(source, listing_id)
);
CREATE INDEX IF NOT EXISTS idx_listings_fingerprint ON listings(fingerprint);
CREATE INDEX IF NOT EXISTS idx_listings_price ON listings(price_bam);
CREATE INDEX IF NOT EXISTS idx_listings_last_seen ON listings(last_seen_at);
CREATE INDEX IF NOT EXISTS idx_listings_source ON listings(source);

CREATE TABLE IF NOT EXISTS price_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL DEFAULT 'olx_ba',
    listing_id  TEXT NOT NULL,
    price_bam   REAL NOT NULL,
    observed_at TEXT NOT NULL,
    FOREIGN KEY(source, listing_id) REFERENCES listings(source, listing_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_price_history ON price_history(source, listing_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_price_history_listing ON price_history(source, listing_id);

CREATE TABLE IF NOT EXISTS scores (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source              TEXT NOT NULL DEFAULT 'olx_ba',
    listing_id          TEXT NOT NULL,
    profile_name        TEXT NOT NULL,
    final_score         REAL NOT NULL,
    confidence          REAL NOT NULL DEFAULT 1.0,
    nanoreview_cpu_score REAL,
    nanoreview_gpu_score REAL,
    hardware_data_source TEXT,
    explanation         TEXT NOT NULL DEFAULT '',
    components_json     TEXT NOT NULL DEFAULT '[]',
    scored_at           TEXT NOT NULL,
    FOREIGN KEY(source, listing_id) REFERENCES listings(source, listing_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_scores_listing ON scores(source, listing_id);
CREATE INDEX IF NOT EXISTS idx_scores_profile_score ON scores(profile_name, final_score DESC);

CREATE TABLE IF NOT EXISTS nanoreview_cache (
    cache_key   TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,             -- 'cpu' | 'gpu' | 'laptop'
    query       TEXT NOT NULL,             -- normalized hardware name
    data_json   TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    hits        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS notifications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id   TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'olx_ba',  -- v4: composite (source, listing_id) dedupe scope
    profile_name TEXT NOT NULL,
    channel      TEXT NOT NULL,
    score        REAL NOT NULL,
    price_bam    REAL,
    sent_at      TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT 'new'   -- 'new' | 'price_drop' | 'recheck'
);
CREATE INDEX IF NOT EXISTS idx_notifications_listing ON notifications(listing_id, sent_at);
CREATE INDEX IF NOT EXISTS idx_notifications_source_listing ON notifications(source, listing_id);

CREATE TABLE IF NOT EXISTS run_logs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    status               TEXT NOT NULL,
    listings_fetched     INTEGER NOT NULL DEFAULT 0,
    listings_new         INTEGER NOT NULL DEFAULT 0,
    price_changes        INTEGER NOT NULL DEFAULT 0,
    deals_above_threshold INTEGER NOT NULL DEFAULT 0,
    notifications_sent   INTEGER NOT NULL DEFAULT 0,
    errors_json          TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class StorageError(Exception):
    """Raised for any persistence failure (wraps sqlite3 errors)."""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_fingerprint(
    title: str,
    price_bam: float | None,
    location: str | None,
    seller_name: str | None,
) -> str:
    """Normalized duplicate-detection fingerprint (PRD §13.2).

    Lowercases and strips punctuation/whitespace noise so the same ad reposted
    with e.g. a trailing "(hitno!!)" collides with the original. This is a
    cheap heuristic *flag*, not semantic dedup — exact ``listing_id`` remains
    the primary unique key.
    """
    parts = [title or "", (location or "").lower(), (seller_name or "").lower()]
    joined = "|".join(parts)
    cleaned = re.sub(r"[\W_]+", " ", joined.lower(), flags=re.UNICODE).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if price_bam is not None:
        cleaned += f"|{int(round(price_bam))}"
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:24]


class Storage:
    """Thread-safe facade over the SQLite database file."""

    def __init__(self, db_path: str | Path, *, max_recent_runs: int = 50) -> None:
        self._db_path = Path(db_path)
        self._max_recent_runs = max_recent_runs
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

        if str(db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(
                str(self._db_path),
                check_same_thread=False,
                isolation_level=None,  # autocommit; transactions via `with conn`
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
        except sqlite3.Error as exc:
            raise StorageError(f"cannot open database {self._db_path}: {exc}") from exc
        self._init_schema()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def _init_schema(self) -> None:
        assert self._conn is not None
        try:
            with self._lock, self._conn:
                cur = self._conn.cursor()
                version = cur.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise StorageError(
                        f"database schema version {version} is newer than this code "
                        f"supports ({SCHEMA_VERSION}); refusing to downgrade"
                    )
                cur.executescript(_SCHEMA_SQL)
                if version < 2:
                    self._migrate_v1_to_v2(cur)
                if version < 3:
                    self._migrate_v2_to_v3(cur, version)
                if version < 4:
                    self._migrate_v3_to_v4(cur)
                cur.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                cur.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES('created_at', ?)",
                    (_utcnow_iso(),),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"schema initialization failed: {exc}") from exc

    def _migrate_v1_to_v2(self, cur: sqlite3.Cursor) -> None:
        """Add the PRD §8 columns introduced in schema v2 to a pre-existing
        ``listings`` table. Idempotent: skips columns that already exist."""
        existing = {r["name"] for r in cur.execute("PRAGMA table_info(listings)")}
        for name, ddl in _V2_LISTING_COLUMNS:
            if name not in existing:
                cur.execute(f"ALTER TABLE listings ADD COLUMN {name} {ddl}")

    def _migrate_v3_to_v4(self, cur: sqlite3.Cursor) -> None:
        """Notification-history multi-source upgrade (schema v4).

        The ``notifications`` table keyed dedupe on bare ``listing_id``, which
        collides across marketplaces once composite ``(source, listing_id)``
        keys arrived in v3. Add the ``source`` column (legacy rows stamped
        'olx_ba', the only marketplace up to v3) plus a lookup index.
        Idempotent: skips an already-present column."""
        existing = {r["name"] for r in cur.execute("PRAGMA table_info(notifications)")}
        if "source" not in existing:
            cur.execute(
                "ALTER TABLE notifications ADD COLUMN "
                "source TEXT NOT NULL DEFAULT 'olx_ba'"
            )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_source_listing "
            "ON notifications(source, listing_id)"
        )

    def _migrate_v2_to_v3(self, cur: sqlite3.Cursor, version: int) -> None:
        """Multi-source upgrade (schema v3).

        * Fresh/empty databases: the composite ``UNIQUE(source, listing_id)``
          already came from :data:`_SCHEMA_SQL`; this only backfills the new
          columns idempotently.
        * Pre-existing v1/v2 databases whose ``listings`` table still has the
          old ``listing_id PRIMARY KEY`` (SQLite cannot ALTER a PK away): the
          table is rebuilt in place preserving all rows — every legacy row is
          stamped ``source='olx_ba'`` (the only marketplace up to v2). Child
          tables (price_history/scores) are rebuilt with the composite FK and
          the same source stamp.
        """
        pk_old = any(
            r["pk"] > 0 and r["name"] == "listing_id"
            for r in cur.execute("PRAGMA table_info(listings)")
        )
        if not pk_old:
            existing = {r["name"] for r in cur.execute("PRAGMA table_info(listings)")}
            for name, ddl in _V3_LISTING_COLUMNS:
                if name not in existing:
                    cur.execute(f"ALTER TABLE listings ADD COLUMN {name} {ddl}")
            return

        # --- table rebuild -------------------------------------------------
        src_cols = [r["name"] for r in cur.execute("PRAGMA table_info(listings)")]
        carry = [c for c in src_cols if c != "source"]  # 'source' gets DEFAULT
        carry_list = ", ".join(carry)
        target = [c for c in src_cols if c != "source"] + ["source"]
        target_list = ", ".join(target)

        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute("BEGIN")
        cur.execute(
            f"""CREATE TABLE listings_new (
                    listing_id      TEXT NOT NULL,
                    source          TEXT NOT NULL DEFAULT 'olx_ba',
                    fingerprint     TEXT NOT NULL DEFAULT '',
                    title           TEXT NOT NULL,
                    url             TEXT,
                    category        TEXT NOT NULL DEFAULT 'laptops',
                    location        TEXT,
                    posted_at       TEXT,
                    first_seen_at   TEXT NOT NULL,
                    last_seen_at    TEXT NOT NULL,
                    status          TEXT NOT NULL DEFAULT 'active',
                    price_bam       REAL,
                    currency        TEXT NOT NULL DEFAULT 'BAM',
                    price_normalized            REAL,
                    shipping_cost               REAL,
                    shipping_cost_normalized    REAL,
                    estimated_customs_tax       REAL,
                    total_price_normalized      REAL,
                    ships_to_target_country     INTEGER,
                    price_is_negotiable INTEGER NOT NULL DEFAULT 0,
                    parsed_specs_json   TEXT NOT NULL DEFAULT '{{}}',
                    condition       TEXT NOT NULL DEFAULT 'unknown',
                    images_count    INTEGER,
                    seller_rating   REAL,
                    description     TEXT,
                    is_sponsored    INTEGER NOT NULL DEFAULT 0,
                    is_active       INTEGER NOT NULL DEFAULT 1,
                    confidence      REAL NOT NULL DEFAULT 1.0,
                    raw_json        TEXT NOT NULL DEFAULT '{{}}',
                    UNIQUE(source, listing_id)
                )"""
        )
        cur.execute(
            f"INSERT INTO listings_new ({target_list}) "
            f"SELECT {carry_list}, 'olx_ba' FROM listings"
        )
        cur.execute("DROP TABLE listings")
        cur.execute("ALTER TABLE listings_new RENAME TO listings")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_fingerprint ON listings(fingerprint)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_price ON listings(price_bam)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_last_seen ON listings(last_seen_at)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_listings_source ON listings(source)"
        )

        # price_history: add source column + composite key semantics
        ph_cols = {r["name"] for r in cur.execute("PRAGMA table_info(price_history)")}
        if "source" not in ph_cols:
            cur.execute(
                "ALTER TABLE price_history ADD COLUMN source TEXT NOT NULL DEFAULT 'olx_ba'"
            )
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_price_history "
            "ON price_history(source, listing_id, observed_at)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_price_history_listing "
            "ON price_history(source, listing_id)"
        )

        # scores: add source column
        sc_cols = {r["name"] for r in cur.execute("PRAGMA table_info(scores)")}
        if "source" not in sc_cols:
            cur.execute(
                "ALTER TABLE scores ADD COLUMN source TEXT NOT NULL DEFAULT 'olx_ba'"
            )
        cur.execute("COMMIT")
        cur.execute("PRAGMA foreign_keys=ON")
        try:
            cur.execute("PRAGMA foreign_key_check")
        except sqlite3.Error as exc:  # pragma: no cover - defensive
            raise StorageError(f"v3 migration left dangling references: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StorageError("storage is closed")
        return self._conn

    # ------------------------------------------------------------------ #
    # Listings
    # ------------------------------------------------------------------ #

    def upsert_listing(self, listing: Listing, *, now: datetime | None = None) -> str:
        """Insert or refresh a listing. Returns 'new' | 'unchanged' | 'updated'.

        * First sighting → row inserted, price history seeded, ``first_seen_at``
          stamped (PRD §13.1 "detect new listings").
        * Repeat sighting → fields refreshed; a price-history row is added only
          when the price actually changed ('updated'), else 'unchanged'.
        """
        conn = self._require_conn()
        now_iso = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
        fp = normalize_fingerprint(
            listing.title, listing.price_bam, listing.location, listing.seller_name
        )
        posted_iso = (
            listing.posted_at.isoformat(timespec="seconds") if listing.posted_at else None
        )
        raw_json = json.dumps(listing.raw_payload, ensure_ascii=False, default=str)
        specs_json = listing.parsed_specs.model_dump_json()
        ships_flag = (
            None
            if listing.ships_to_target_country is None
            else 1 if listing.ships_to_target_country else 0
        )
        try:
            with self._lock, conn:
                existing = conn.execute(
                    "SELECT price_bam FROM listings WHERE source = ? AND listing_id = ?",
                    (listing.source, listing.listing_id),
                ).fetchone()

                if existing is None:
                    conn.execute(
                        """INSERT INTO listings (
                            listing_id, source, fingerprint, title, url, category, location,
                            posted_at, first_seen_at, last_seen_at, status, price_bam,
                            currency, price_normalized, shipping_cost,
                            shipping_cost_normalized, estimated_customs_tax,
                            total_price_normalized, ships_to_target_country,
                            price_is_negotiable, parsed_specs_json, condition,
                            images_count, seller_rating, description, is_sponsored,
                            is_active, confidence, raw_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                        (
                            listing.listing_id, listing.source, fp, listing.title,
                            listing.url, listing.category, listing.location, posted_iso,
                            now_iso, now_iso, listing.status,
                            listing.price_bam, listing.currency,
                            listing.price_normalized, listing.shipping_cost,
                            listing.shipping_cost_normalized,
                            listing.estimated_customs_tax,
                            listing.total_price_normalized, ships_flag,
                            1 if listing.price_is_negotiable else 0,
                            specs_json, listing.condition,
                            listing.images_count, listing.seller_rating,
                            listing.description, 1 if listing.is_sponsored else 0,
                            listing.confidence, raw_json,
                        ),
                    )
                    if listing.price_bam is not None:
                        self._record_price(conn, listing.source, listing.listing_id, listing.price_bam, now_iso)
                    return "new"

                old_price: float | None = existing["price_bam"]
                conn.execute(
                    """UPDATE listings SET
                        fingerprint=?, title=?, url=?, category=?, location=?, posted_at=?,
                        last_seen_at=?, status=?, price_bam=?, currency=?,
                        price_normalized=?, shipping_cost=?,
                        shipping_cost_normalized=?, estimated_customs_tax=?,
                        total_price_normalized=?, ships_to_target_country=?,
                        price_is_negotiable=?, parsed_specs_json=?, condition=?,
                        images_count=?, seller_rating=?, description=?, is_sponsored=?,
                        is_active=1, confidence=?, raw_json=?
                    WHERE source=? AND listing_id=?""",
                    (
                        fp, listing.title, listing.url, listing.category,
                        listing.location, posted_iso, now_iso, listing.status,
                        listing.price_bam, listing.currency,
                        listing.price_normalized, listing.shipping_cost,
                        listing.shipping_cost_normalized,
                        listing.estimated_customs_tax,
                        listing.total_price_normalized, ships_flag,
                        1 if listing.price_is_negotiable else 0,
                        specs_json, listing.condition,
                        listing.images_count, listing.seller_rating,
                        listing.description, 1 if listing.is_sponsored else 0,
                        listing.confidence, raw_json,
                        listing.source, listing.listing_id,
                    ),
                )
                if (
                    listing.price_bam is not None
                    and old_price is not None
                    and abs(listing.price_bam - old_price) > 1e-9
                ):
                    self._record_price(conn, listing.source, listing.listing_id, listing.price_bam, now_iso)
                    return "updated"
                return "unchanged"
        except sqlite3.Error as exc:
            raise StorageError(f"upsert_listing({listing.source}:{listing.listing_id}) failed: {exc}") from exc

    def _record_price(
        self, conn: sqlite3.Connection, source: str, listing_id: str, price: float, now_iso: str
    ) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO price_history(source, listing_id, price_bam, observed_at) "
            "VALUES (?,?,?,?)",
            (source, listing_id, price, now_iso),
        )

    def get_listing(self, listing_id: str, source: str | None = None) -> dict[str, Any] | None:
        """Fetch one listing row. With ``source`` given the lookup is exact;
        without it returns the first match across marketplaces (composite key
        means ids can collide between sources)."""
        conn = self._require_conn()
        with self._lock:
            if source is not None:
                row = conn.execute(
                    "SELECT * FROM listings WHERE source = ? AND listing_id = ?",
                    (source, listing_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM listings WHERE listing_id = ?", (listing_id,)
                ).fetchone()
        return dict(row) if row else None

    def find_duplicates(self, listing: Listing) -> list[dict[str, Any]]:
        """Other active listings sharing the same fingerprint (PRD §13.2)."""
        conn = self._require_conn()
        fp = normalize_fingerprint(
            listing.title, listing.price_bam, listing.location, listing.seller_name
        )
        with self._lock:
            rows = conn.execute(
                "SELECT * FROM listings WHERE fingerprint = ? "
                "AND listing_id != ? AND is_active = 1",
                (fp, listing.listing_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_missing_inactive(
        self, seen_ids: Iterable[str] | Iterable[tuple[str, str]], source: str | None = None
    ) -> int:
        """Deactivate listings not seen in this fetch cycle (sold/removed).

        Returns number of rows flipped. We never delete — history is preserved
        (PRD §13 "maintain history"). An empty ``seen_ids`` is treated as a
        suspicious/failed fetch and skipped rather than mass-deactivating
        everything (PRD §18 graceful degradation).

        Multi-source: pass ``source`` to scope the sweep to one marketplace
        (each adapter reports only its own ids; without scoping, an OLX-only
        run would wrongly expire eBay listings). ``seen_ids`` may also be an
        iterable of ``(source, listing_id)`` tuples for per-source batches.
        """
        conn = self._require_conn()
        pairs: set[tuple[str, str]] = set()
        plain_ids: set[str] = set()
        for item in seen_ids:
            if isinstance(item, tuple):
                pairs.add((str(item[0]), str(item[1])))
            else:
                plain_ids.add(str(item))
        try:
            with self._lock, conn:
                flipped = 0
                if pairs:
                    srcs = sorted({s for s, _ in pairs})
                    sqmarks = ",".join("?" * len(srcs))
                    # sources not represented in this batch at all -> sweep them
                    cur = conn.execute(
                        f"UPDATE listings SET is_active = 0 WHERE is_active = 1 "
                        f"AND source NOT IN ({sqmarks})",
                        srcs,
                    )
                    flipped += cur.rowcount
                    # within the seen sources, flip ids absent from their batch
                    for src in srcs:
                        seen_for_src = sorted({i for s, i in pairs if s == src})
                        smarks = ",".join("?" * len(seen_for_src))
                        cur = conn.execute(
                            f"UPDATE listings SET is_active = 0 WHERE is_active = 1 "
                            f"AND source = ? AND listing_id NOT IN ({smarks})",
                            [src, *seen_for_src],
                        )
                        flipped += cur.rowcount
                elif source is not None:
                    if not plain_ids:
                        logger.warning(
                            "mark_missing_inactive(%s) called with empty id set; skipping",
                            source,
                        )
                        return 0
                    qmarks = ",".join("?" * len(plain_ids))
                    cur = conn.execute(
                        f"UPDATE listings SET is_active = 0 "
                        f"WHERE is_active = 1 AND source = ? AND listing_id NOT IN ({qmarks})",
                        [source, *sorted(plain_ids)],
                    )
                    flipped = cur.rowcount
                else:
                    if not plain_ids:
                        logger.warning("mark_missing_inactive called with empty id set; skipping")
                        return 0
                    qmarks = ",".join("?" * len(plain_ids))
                    cur = conn.execute(
                        f"UPDATE listings SET is_active = 0 "
                        f"WHERE is_active = 1 AND listing_id NOT IN ({qmarks})",
                        sorted(plain_ids),
                    )
                    flipped = cur.rowcount
                return flipped
        except sqlite3.Error as exc:
            raise StorageError(f"mark_missing_inactive failed: {exc}") from exc

    def count_active_listings(self) -> int:
        conn = self._require_conn()
        with self._lock:
            return conn.execute(
                "SELECT COUNT(*) FROM listings WHERE is_active = 1"
            ).fetchone()[0]

    # ------------------------------------------------------------------ #
    # Price history
    # ------------------------------------------------------------------ #

    def get_price_history(
        self, listing_id: str, source: str | None = None
    ) -> list[PricePoint]:
        conn = self._require_conn()
        with self._lock:
            if source is not None:
                rows = conn.execute(
                    "SELECT price_bam, observed_at FROM price_history "
                    "WHERE source = ? AND listing_id = ? ORDER BY observed_at ASC, id ASC",
                    (source, listing_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT price_bam, observed_at FROM price_history "
                    "WHERE listing_id = ? ORDER BY observed_at ASC, id ASC",
                    (listing_id,),
                ).fetchall()
        return [
            PricePoint(
                listing_id=listing_id,
                price_bam=r["price_bam"],
                observed_at=datetime.fromisoformat(r["observed_at"]),
            )
            for r in rows
        ]

    def get_latest_price(self, listing_id: str, source: str | None = None) -> float | None:
        conn = self._require_conn()
        with self._lock:
            if source is not None:
                row = conn.execute(
                    "SELECT price_bam FROM price_history WHERE source = ? AND listing_id = ? "
                    "ORDER BY observed_at DESC, id DESC LIMIT 1",
                    (source, listing_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT price_bam FROM price_history WHERE listing_id = ? "
                    "ORDER BY observed_at DESC, id DESC LIMIT 1",
                    (listing_id,),
                ).fetchone()
        return row["price_bam"] if row else None

    # ------------------------------------------------------------------ #
    # Scores
    # ------------------------------------------------------------------ #

    def save_score(self, result: ScoreResult, source: str = "olx_ba") -> None:
        conn = self._require_conn()
        try:
            with self._lock, conn:
                conn.execute(
                    """INSERT INTO scores (
                        source, listing_id, profile_name, final_score, confidence,
                        nanoreview_cpu_score, nanoreview_gpu_score,
                        hardware_data_source, explanation, components_json, scored_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        source,
                        result.listing_id, result.profile_name, result.final_score,
                        result.confidence, result.nanoreview_cpu_score,
                        result.nanoreview_gpu_score, result.hardware_data_source,
                        result.explanation,
                        json.dumps(
                            [c.model_dump() for c in result.components],
                            ensure_ascii=False, default=str,
                        ),
                        result.scored_at.isoformat(timespec="seconds"),
                    ),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"save_score({result.listing_id}) failed: {exc}") from exc

    def top_scores(self, profile_name: str, limit: int = 10) -> list[dict[str, Any]]:
        """Best current score per listing (latest run wins), active only."""
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute(
                """SELECT s.* FROM scores s
                   JOIN (
                       SELECT source, listing_id, MAX(id) AS max_id FROM scores
                       WHERE profile_name = ? GROUP BY source, listing_id
                   ) latest ON latest.max_id = s.id
                   JOIN listings l
                     ON l.source = s.source AND l.listing_id = s.listing_id
                   WHERE l.is_active = 1
                   ORDER BY s.final_score DESC LIMIT ?""",
                (profile_name, max(1, min(limit, 100))),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # NanoReview cache (table-level; service logic comes in Module 4)
    # ------------------------------------------------------------------ #

    def cache_get(self, cache_key: str) -> tuple[dict[str, Any], str] | None:
        """Return ``(payload, fetched_at_iso)`` or ``None`` on miss."""
        conn = self._require_conn()
        with self._lock:
            row = conn.execute(
                "SELECT data_json, fetched_at FROM nanoreview_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE nanoreview_cache SET hits = hits + 1 WHERE cache_key = ?",
                (cache_key,),
            )
        return json.loads(row["data_json"]), row["fetched_at"]

    def cache_put(self, cache_key: str, kind: str, query: str, payload: dict[str, Any]) -> None:
        conn = self._require_conn()
        try:
            with self._lock, conn:
                conn.execute(
                    """INSERT INTO nanoreview_cache (cache_key, kind, query, data_json, fetched_at)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(cache_key) DO UPDATE SET
                           data_json=excluded.data_json, fetched_at=excluded.fetched_at""",
                    (
                        cache_key, kind, query,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        _utcnow_iso(),
                    ),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"cache_put({cache_key}) failed: {exc}") from exc

    # ------------------------------------------------------------------ #
    # Notification log
    # ------------------------------------------------------------------ #

    def was_notified(
        self,
        listing_id: str,
        channel: str | None = None,
        source: str | None = None,
    ) -> bool:
        """Whether a notification was logged for ``listing_id``.

        Multi-source (schema v4): pass ``source`` to scope the check to one
        marketplace via the composite ``(source, listing_id)`` key; omitting
        it keeps the legacy id-only semantics."""
        conn = self._require_conn()
        q = "SELECT 1 FROM notifications WHERE listing_id = ?"
        args: list[Any] = [listing_id]
        if channel:
            q += " AND channel = ?"
            args.append(channel)
        if source:
            q += " AND source = ?"
            args.append(source)
        with self._lock:
            return conn.execute(q + " LIMIT 1", args).fetchone() is not None

    def notification_history(self, listing_id: str) -> list[dict[str, Any]]:
        """All notification rows for one listing id (any source), oldest
        first. Used by the Notifier to scope duplicate suppression by
        ``(source, listing_id)`` and profile."""
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute(
                "SELECT listing_id, source, profile_name, channel, score, "
                "price_bam, sent_at, reason FROM notifications "
                "WHERE listing_id = ? ORDER BY sent_at ASC",
                (listing_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def last_notification_at(self, listing_id: str) -> datetime | None:
        conn = self._require_conn()
        with self._lock:
            row = conn.execute(
                "SELECT sent_at FROM notifications WHERE listing_id = ? "
                "ORDER BY sent_at DESC LIMIT 1",
                (listing_id,),
            ).fetchone()
        return datetime.fromisoformat(row["sent_at"]) if row else None

    def log_notification(
        self,
        listing_id: str,
        profile_name: str,
        channel: str,
        score: float,
        price_bam: float | None,
        reason: str = "new",
        source: str | None = None,
    ) -> None:
        """Write one notification-history row.

        ``source`` defaults to the legacy 'olx_ba' when omitted so pre-v4
        callers keep working; multi-source callers should always pass it."""
        conn = self._require_conn()
        try:
            with self._lock, conn:
                conn.execute(
                    """INSERT INTO notifications
                       (listing_id, source, profile_name, channel, score,
                        price_bam, sent_at, reason)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        listing_id,
                        source or "olx_ba",
                        profile_name,
                        channel,
                        score,
                        price_bam,
                        _utcnow_iso(),
                        reason,
                    ),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"log_notification({listing_id}) failed: {exc}") from exc

    # ------------------------------------------------------------------ #
    # Run logs
    # ------------------------------------------------------------------ #

    def log_run(self, entry: RunLogEntry) -> None:
        conn = self._require_conn()
        try:
            with self._lock, conn:
                conn.execute(
                    """INSERT INTO run_logs (
                        started_at, finished_at, status, listings_fetched, listings_new,
                        price_changes, deals_above_threshold, notifications_sent, errors_json
                    ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        entry.started_at.isoformat(timespec="seconds"),
                        entry.finished_at.isoformat(timespec="seconds") if entry.finished_at else None,
                        entry.status, entry.listings_fetched, entry.listings_new,
                        entry.price_changes, entry.deals_above_threshold,
                        entry.notifications_sent,
                        json.dumps(entry.errors, ensure_ascii=False),
                    ),
                )
                # Prune beyond configured cap (PRD §23 logging.max_recent_runs)
                conn.execute(
                    """DELETE FROM run_logs WHERE id NOT IN (
                           SELECT id FROM run_logs ORDER BY id DESC LIMIT ?
                       )""",
                    (self._max_recent_runs,),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"log_run failed: {exc}") from exc

    def recent_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute(
                "SELECT * FROM run_logs ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
        return [dict(r) for r in rows]


__all__ = ["Storage", "StorageError", "SCHEMA_VERSION", "normalize_fingerprint"]
