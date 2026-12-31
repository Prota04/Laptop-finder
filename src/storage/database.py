"""Storage layer — SQLite persistence (PRD §13, §21.7).

Module 2 of the implementation order. Responsibilities:

* Schema creation/migration guard (versioned ``PRAGMA user_version``).
* Listing upsert with dedup by ``listing_id`` (unique key) and fuzzy duplicate
  detection via a normalized fingerprint (title+price+location+seller).
* Price history tracking + change detection (new listing / price drop / raise).
* Score snapshot persistence (for dashboard/history queries).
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

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from src.models.domain import AdDetails, Listing, PricePoint, RunLogEntry, ScoreResult
from src.utils.pacing import Steps, finish

logger = logging.getLogger(__name__)

#: v5: listings.listing_json (re-scoring), scores.is_current / performance_score.
#: A new table needs no new version: CREATE TABLE IF NOT EXISTS adds it, and
#: older code that does not know it still opens the database (ad_details,
#: held_alerts, catalog_specs, unalerted_listings). So for a new column that may
#: be empty: :data:`_ADDED_COLUMNS`.
SCHEMA_VERSION = 6

#: Points a score must move to count as a change. On 24 December 2026 a check
#: rewrote 1,702 scores, of which 28 had moved this much.
SCORE_CHANGE = 1.0

_ADDED_COLUMNS = {"scores": {"score_low": "REAL", "score_high": "REAL"}}

_TABLES_SQL = """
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
    listing_json    TEXT,                  -- v5: whole listing, for re-scoring
    UNIQUE(source, listing_id)
);

CREATE TABLE IF NOT EXISTS price_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL DEFAULT 'olx_ba',
    listing_id  TEXT NOT NULL,
    price_bam   REAL NOT NULL,
    observed_at TEXT NOT NULL,
    FOREIGN KEY(source, listing_id) REFERENCES listings(source, listing_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS scores (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source              TEXT NOT NULL DEFAULT 'olx_ba',
    listing_id          TEXT NOT NULL,
    profile_name        TEXT NOT NULL,
    final_score         REAL NOT NULL,
    confidence          REAL NOT NULL DEFAULT 1.0,
    cpu_score           REAL,                          -- v6: was nanoreview_cpu_score
    gpu_score           REAL,                          -- v6: was nanoreview_gpu_score
    hardware_data_source TEXT,
    explanation         TEXT NOT NULL DEFAULT '',
    components_json     TEXT NOT NULL DEFAULT '[]',
    scored_at           TEXT NOT NULL,
    performance_score   REAL,                          -- v5
    is_current          INTEGER NOT NULL DEFAULT 1,    -- v5: 0 = superseded
    score_low           REAL,                          -- the likely range of final_score
    score_high          REAL,
    FOREIGN KEY(source, listing_id) REFERENCES listings(source, listing_id) ON DELETE CASCADE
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

-- What an ad's own page adds to its search result; read once per ad.
CREATE TABLE IF NOT EXISTS ad_details (
    source          TEXT NOT NULL,
    listing_id      TEXT NOT NULL,
    fetched_at      TEXT NOT NULL,
    found           INTEGER NOT NULL DEFAULT 1,  -- 0: the page no longer exists
    attributes_json TEXT NOT NULL DEFAULT '{}',
    description     TEXT,
    PRIMARY KEY (source, listing_id)
);

-- Alerts a check owed but did not send: over the per-run cap, or no channel
-- delivered them. A later check sends them while they still qualify.
CREATE TABLE IF NOT EXISTS held_alerts (
    source          TEXT NOT NULL,
    listing_id      TEXT NOT NULL,
    event_type      TEXT NOT NULL DEFAULT 'new_deal',  -- 'new_deal' | 'price_drop'
    old_price_eur   REAL,                              -- price_drop: the price it fell from
    held_since      TEXT NOT NULL,
    PRIMARY KEY (source, listing_id)
);

-- Ads saved as new that no check has yet taken through its alerts: the check
-- that saved them stopped first. A later check treats them as new.
CREATE TABLE IF NOT EXISTS unalerted_listings (
    source          TEXT NOT NULL,
    listing_id      TEXT NOT NULL,
    saved_at        TEXT NOT NULL,
    PRIMARY KEY (source, listing_id)
);

-- What a maker's catalog says about an exact model code ("lenovo 21ut000qsc").
CREATE TABLE IF NOT EXISTS catalog_specs (
    code            TEXT PRIMARY KEY,
    source          TEXT NOT NULL,                     -- 'icecat' | 'partsurfer'
    found           INTEGER NOT NULL,                  -- 0: the catalog does not know it
    cpu             TEXT,
    gpu             TEXT,                              -- a dedicated GPU
    parts_json      TEXT NOT NULL DEFAULT '{}',        -- memory, storage, screen size...
    facts_json      TEXT NOT NULL DEFAULT '{}',        -- battery, screen, build, as the catalog says them
    looked_up_at    TEXT NOT NULL
);
"""

# Applied after the migrations: several index columns only older ones add.
_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_listings_fingerprint ON listings(fingerprint);
CREATE INDEX IF NOT EXISTS idx_listings_price ON listings(price_bam);
CREATE INDEX IF NOT EXISTS idx_listings_last_seen ON listings(last_seen_at);
CREATE INDEX IF NOT EXISTS idx_listings_source ON listings(source);
CREATE UNIQUE INDEX IF NOT EXISTS uq_price_history ON price_history(source, listing_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_price_history_listing ON price_history(source, listing_id);
CREATE INDEX IF NOT EXISTS idx_scores_listing ON scores(source, listing_id);
CREATE INDEX IF NOT EXISTS idx_notifications_listing ON notifications(listing_id, sent_at);
CREATE INDEX IF NOT EXISTS idx_notifications_source_listing ON notifications(source, listing_id);
-- Only the rows in use: every check adds to the score history, which through
-- an index of all rows would slow the dashboard down a little more each time.
CREATE INDEX IF NOT EXISTS idx_scores_now ON scores(source, listing_id, profile_name, final_score)
    WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS idx_listings_active ON listings(source, listing_id) WHERE is_active = 1;
DROP INDEX IF EXISTS idx_scores_current;
DROP INDEX IF EXISTS idx_scores_profile_score;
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
                isolation_level=None,  # autocommit; write transactions via _tx()
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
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
                cur.executescript(_TABLES_SQL)
                if version < SCHEMA_VERSION:
                    self._upgrade_tables(cur)
                for table, added in _ADDED_COLUMNS.items():
                    present = {r["name"] for r in cur.execute(f"PRAGMA table_info({table})")}
                    for name in added.keys() - present:
                        cur.execute(f"ALTER TABLE {table} ADD COLUMN {name} {added[name]}")
                cur.executescript(_INDEX_SQL)
                cur.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                cur.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES('created_at', ?)",
                    (_utcnow_iso(),),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"schema initialization failed: {exc}") from exc

    def _upgrade_tables(self, cur: sqlite3.Cursor) -> None:
        """Bring the tables of an older database up to the current layout.

        Up to v2, ``listing_id`` alone identified a listing and the child
        tables referred to it; SQLite cannot alter either, so those tables are
        rebuilt with all their rows. Otherwise only columns are missing. Rows
        from before multi-source support belong to 'olx_ba'. Up to v5, the
        hardware scores were named after NanoReview and its lookups had a
        cache table.
        """
        scores = [r["name"] for r in cur.execute("PRAGMA table_info(scores)")]
        for kind in ("cpu", "gpu"):
            if f"nanoreview_{kind}_score" in scores and f"{kind}_score" not in scores:
                cur.execute(f"ALTER TABLE scores RENAME COLUMN nanoreview_{kind}_score TO {kind}_score")
            if "components_json" in scores:  # the score parts saved with each score
                cur.execute(
                    "UPDATE scores SET components_json = replace(components_json, ?, ?) "
                    "WHERE instr(components_json, ?) > 0",
                    (f'"nanoreview_{kind}_score"', f'"{kind}_score"', f'"nanoreview_{kind}_score"'),
                )
        cur.execute("DROP TABLE IF EXISTS nanoreview_cache")

        tables = ("listings", "price_history", "scores", "notifications")
        with contextlib.closing(sqlite3.connect(":memory:")) as ref:
            ref.executescript(_TABLES_SQL)
            wanted = {t: list(ref.execute(f"PRAGMA table_info({t})")) for t in tables}

        def columns(table: str) -> list[str]:
            return [r["name"] for r in cur.execute(f"PRAGMA table_info({table})")]

        id_is_key = any(
            r["pk"] and r["name"] == "listing_id"
            for r in cur.execute("PRAGMA table_info(listings)")
        )
        old_children = any("source" not in columns(t) for t in ("price_history", "scores"))
        child_refs = {
            fk["to"] for t in ("price_history", "scores")
            for fk in cur.execute(f"PRAGMA foreign_key_list({t})")
        }
        if id_is_key or old_children or child_refs != {"source", "listing_id"}:
            rebuild = ("listings", "price_history", "scores")
            cur.execute("PRAGMA foreign_keys=OFF")
            cur.execute("PRAGMA legacy_alter_table=ON")
            cur.execute("BEGIN")
            try:
                for table in rebuild:
                    cur.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
                for statement in _TABLES_SQL.split(");\n"):
                    if any(f"EXISTS {t} (" in statement for t in rebuild):
                        cur.execute(statement + ")")
                for table in rebuild:
                    shared = [c for c in columns(f"{table}_old") if c in columns(table)]
                    names = ", ".join(shared)
                    cur.execute(
                        f"INSERT INTO {table} ({names}) SELECT {names} FROM {table}_old"
                    )
                    cur.execute(f"DROP TABLE {table}_old")
                cur.execute("COMMIT")
            except sqlite3.Error:
                cur.execute("ROLLBACK")
                raise
            finally:
                cur.execute("PRAGMA legacy_alter_table=OFF")
                cur.execute("PRAGMA foreign_keys=ON")

        for table in tables:
            present = columns(table)
            for _cid, name, sqltype, notnull, default, _pk in wanted[table]:
                if name not in present:
                    ddl = sqltype + (f" NOT NULL DEFAULT {default}" if notnull else "")
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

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

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction: all of its statements are saved, or none.

        The connection is in autocommit mode, where ``with conn:`` groups
        nothing. IMMEDIATE takes the write lock at the start, so another
        process cannot change a row between a read and the write based on it.
        """
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:  # SQLite may have rolled back already
                    conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------ #
    # Listings
    # ------------------------------------------------------------------ #

    def upsert_listing(self, listing: Listing, *, now: datetime | None = None) -> str:
        """Insert or refresh a listing. Returns 'new' | 'unchanged' | 'updated'.

        * First sighting → row inserted, price history seeded, ``first_seen_at``
          stamped (PRD §13.1 "detect new listings"), and the listing marked as
          not yet through a check's alerts (:meth:`unalerted_listings`).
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
        listing_json = listing.model_dump_json(exclude={"raw_payload"})
        specs_json = listing.parsed_specs.model_dump_json()
        ships_flag = (
            None
            if listing.ships_to_target_country is None
            else 1 if listing.ships_to_target_country else 0
        )
        try:
            with self._tx():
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
                            is_active, confidence, raw_json, listing_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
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
                            listing.confidence, raw_json, listing_json,
                        ),
                    )
                    if listing.price_bam is not None:
                        self._record_price(conn, listing.source, listing.listing_id, listing.price_bam, now_iso)
                    conn.execute(
                        "INSERT OR IGNORE INTO unalerted_listings (source, listing_id, saved_at) "
                        "VALUES (?, ?, ?)",
                        (listing.source, listing.listing_id, now_iso),
                    )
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
                        is_active=1, confidence=?, raw_json=?, listing_json=?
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
                        listing.confidence, raw_json, listing_json,
                        listing.source, listing.listing_id,
                    ),
                )
                if listing.price_bam is None:
                    return "unchanged"
                if old_price is None:  # price was withdrawn, or never stated
                    old_price = self.get_latest_price(listing.listing_id, listing.source)
                if old_price is None or abs(listing.price_bam - old_price) > 1e-9:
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
        """Other listings, gone ones included, with the same fingerprint (PRD §16)."""
        conn = self._require_conn()
        fp = normalize_fingerprint(
            listing.title, listing.price_bam, listing.location, listing.seller_name
        )
        with self._lock:
            rows = conn.execute(
                "SELECT * FROM listings WHERE fingerprint = ? "
                "AND NOT (source = ? AND listing_id = ?)",
                (fp, listing.source, listing.listing_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def active_listings(self) -> list[Listing]:
        """Every active listing, as it was last parsed (for re-scoring)."""
        return finish(self.active_listings_steps())

    def active_listings_steps(self) -> Steps[list[Listing]]:
        return self._listings_steps("is_active = 1")

    def gone_listings_steps(self, *, seen_since: datetime) -> Steps[list[Listing]]:
        """The listings no longer for sale that were last seen after ``seen_since``:
        what they asked is still a market price."""
        since = seen_since.astimezone(timezone.utc).isoformat(timespec="seconds")
        return self._listings_steps("is_active = 0 AND last_seen_at >= ?", since)

    def _listings_steps(self, which: str, *params: Any) -> Steps[list[Listing]]:
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute(
                f"SELECT listing_json FROM listings WHERE listing_json IS NOT NULL AND {which}", params
            ).fetchall()
        out: list[Listing] = []
        for row in rows:
            try:
                out.append(Listing.model_validate_json(row["listing_json"]))
            except ValueError as exc:
                logger.warning("stored listing unreadable; skipped: %s", exc)
            yield
        return out

    def all_listings(self) -> list[Listing]:
        """Every stored listing, active or not, as it was last parsed (the
        evidence for hardware taken from other ads for the same laptop)."""
        return finish(self.all_listings_steps())

    def all_listings_steps(self) -> Steps[list[Listing]]:
        return self._listings_steps("1")

    def update_specs(self, listing: Listing) -> None:
        """Store specs read again from a stored listing's text.

        Only what comes from reading the text changes (specs, confidence and
        the description read from the ad's page): not when the listing was
        last seen, nor its price history.
        """
        conn = self._require_conn()
        try:
            with self._tx():
                conn.execute(
                    "UPDATE listings SET parsed_specs_json=?, confidence=?, listing_json=?, "
                    "description=? WHERE source=? AND listing_id=?",
                    (
                        listing.parsed_specs.model_dump_json(),
                        listing.confidence,
                        listing.model_dump_json(exclude={"raw_payload"}),
                        listing.description,
                        listing.source,
                        listing.listing_id,
                    ),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"update_specs({listing.listing_id}) failed: {exc}") from exc

    # ------------------------------------------------------------------ #
    # Ad pages
    # ------------------------------------------------------------------ #

    def save_ad_details(self, details: AdDetails) -> None:
        """Keep what an ad's own page said; a later read replaces it. Once the
        ad is no longer for sale, what its page said before stays."""
        conn = self._require_conn()
        try:
            with self._tx():
                conn.execute(
                    "INSERT INTO ad_details(source, listing_id, fetched_at, found, attributes_json, description) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(source, listing_id) DO UPDATE SET "
                    "fetched_at=excluded.fetched_at, found=excluded.found, "
                    "attributes_json=CASE WHEN excluded.found THEN excluded.attributes_json "
                    "ELSE attributes_json END, "
                    "description=CASE WHEN excluded.found THEN excluded.description "
                    "ELSE description END",
                    (
                        details.source,
                        details.listing_id,
                        details.fetched_at.isoformat(timespec="seconds"),
                        1 if details.found else 0,
                        json.dumps(details.attributes, ensure_ascii=False),
                        details.description,
                    ),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"save_ad_details({details.listing_id}) failed: {exc}") from exc

    def ad_details(self, source: str) -> dict[str, AdDetails]:
        """Every ad page read for ``source``, by listing id."""
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute("SELECT * FROM ad_details WHERE source = ?", (source,)).fetchall()
        out: dict[str, AdDetails] = {}
        for row in rows:
            try:
                out[row["listing_id"]] = AdDetails(
                    source=row["source"],
                    listing_id=row["listing_id"],
                    attributes=json.loads(row["attributes_json"] or "{}"),
                    description=row["description"],
                    fetched_at=datetime.fromisoformat(row["fetched_at"]),
                    found=bool(row["found"]),
                )
            except (ValueError, TypeError) as exc:
                logger.warning("stored ad page of %s unreadable; skipped: %s", row["listing_id"], exc)
        return out

    def save_catalog_answer(
        self, code: str, *, source: str, found: bool, cpu: str | None = None,
        gpu: str | None = None, parts: Mapping[str, Any] | None = None,
        facts: Mapping[str, str] | None = None, looked_up_at: datetime | None = None,
    ) -> None:
        """Keep a catalog's answer about model code ``code``; a later one replaces it."""
        conn = self._require_conn()
        when = (looked_up_at or datetime.now(timezone.utc)).isoformat(timespec="seconds")
        try:
            with self._tx():
                conn.execute(
                    "INSERT INTO catalog_specs(code, source, found, cpu, gpu, parts_json, facts_json, looked_up_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(code) DO UPDATE SET "
                    "source=excluded.source, found=excluded.found, cpu=excluded.cpu, gpu=excluded.gpu, "
                    "parts_json=excluded.parts_json, facts_json=excluded.facts_json, "
                    "looked_up_at=excluded.looked_up_at",
                    (code, source, 1 if found else 0, cpu, gpu, json.dumps(dict(parts or {})),
                     json.dumps(dict(facts or {})), when),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"save_catalog_answer({code}) failed: {exc}") from exc

    def catalog_answers(self) -> dict[str, dict[str, Any]]:
        """Every catalog answer kept, by model code, with its ``parts`` and
        ``facts`` read back."""
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute("SELECT * FROM catalog_specs").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            answer = {k: row[k] for k in ("code", "source", "cpu", "gpu", "looked_up_at")}
            try:
                answer |= {"parts": json.loads(row["parts_json"]), "facts": json.loads(row["facts_json"])}
            except (TypeError, ValueError):
                answer |= {"parts": {}, "facts": {}}
            out[row["code"]] = {**answer, "found": bool(row["found"])}
        return out

    def mark_missing_inactive(
        self,
        seen_ids: Iterable[str] | Iterable[tuple[str, str]],
        source: str | None = None,
        *,
        not_seen_since: datetime | None = None,
    ) -> int:
        """Deactivate listings not seen in this fetch cycle (sold/removed).

        Returns number of rows flipped. We never delete — history is preserved
        (PRD §15). An empty ``seen_ids`` is treated as a suspicious/failed
        fetch and skipped rather than mass-deactivating everything (PRD §17).

        Only the marketplaces concerned are touched: ``source``, or those
        named by ``(source, listing_id)`` tuples in ``seen_ids``. With
        ``not_seen_since``, listings seen after that moment are kept — for
        fetches that read only part of a marketplace.
        """
        conn = self._require_conn()
        seen: set[tuple[str | None, str]] = {
            (str(item[0]), str(item[1])) if isinstance(item, tuple) else (source, str(item))
            for item in seen_ids
        }
        if not seen:
            logger.warning("mark_missing_inactive(%s) called with empty id set; skipping", source)
            return 0
        try:
            with self._tx():
                gone: list[tuple[str, str]] = []
                for src in {s for s, _ in seen}:
                    query = "SELECT source, listing_id FROM listings WHERE is_active = 1"
                    args: list[Any] = []
                    if src is not None:
                        query += " AND source = ?"
                        args.append(src)
                    if not_seen_since is not None:
                        query += " AND last_seen_at < ?"
                        args.append(
                            not_seen_since.astimezone(timezone.utc).isoformat(timespec="seconds")
                        )
                    gone += [
                        (r["source"], r["listing_id"])
                        for r in conn.execute(query, args)
                        if (src, r["listing_id"]) not in seen
                    ]
                conn.executemany(
                    "UPDATE listings SET is_active = 0, status = 'expired' "
                    "WHERE source = ? AND listing_id = ?",
                    gone,
                )
                return len(gone)
        except sqlite3.Error as exc:
            raise StorageError(f"mark_missing_inactive failed: {exc}") from exc

    def seen_on_its_page(self, listing: Listing, *, now: datetime) -> None:
        """The ad's own page still offers ``listing``: note when, and the
        price it asks. A new price joins the price history."""
        conn = self._require_conn()
        now_iso = now.astimezone(timezone.utc).isoformat(timespec="seconds")
        try:
            with self._tx():
                row = conn.execute(
                    "SELECT price_bam FROM listings WHERE source = ? AND listing_id = ?",
                    (listing.source, listing.listing_id),
                ).fetchone()
                if row is None:
                    return
                conn.execute(
                    "UPDATE listings SET last_seen_at=?, status='active', is_active=1, "
                    "fingerprint=?, price_bam=?, price_normalized=?, total_price_normalized=?, "
                    "listing_json=? WHERE source=? AND listing_id=?",
                    (
                        now_iso,
                        normalize_fingerprint(
                            listing.title, listing.price_bam, listing.location, listing.seller_name
                        ),
                        listing.price_bam, listing.price_normalized,
                        listing.total_price_normalized,
                        listing.model_dump_json(exclude={"raw_payload"}),
                        listing.source, listing.listing_id,
                    ),
                )
                price, before = listing.price_bam, row["price_bam"]
                if price is not None and (before is None or abs(price - before) > 1e-9):
                    self._record_price(conn, listing.source, listing.listing_id, price, now_iso)
        except sqlite3.Error as exc:
            raise StorageError(f"seen_on_its_page({listing.listing_id}) failed: {exc}") from exc

    def mark_gone(self, source: str, listing_id: str) -> None:
        """The ad's own page says it is no longer for sale."""
        conn = self._require_conn()
        try:
            with self._tx():
                conn.execute(
                    "UPDATE listings SET is_active = 0, status = 'expired' "
                    "WHERE source = ? AND listing_id = ?",
                    (source, listing_id),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"mark_gone({listing_id}) failed: {exc}") from exc

    def restore_expired(self, source: str, *, seen_since: datetime) -> int:
        """Make the listings of ``source`` that were given up only for not
        being seen active again, if last seen after ``seen_since``; those
        whose own page said they ended stay gone. Returns how many."""
        conn = self._require_conn()
        try:
            with self._tx():
                return conn.execute(
                    "UPDATE listings SET is_active = 1, status = 'active' "
                    "WHERE source = ? AND is_active = 0 AND status = 'expired' "
                    "AND last_seen_at >= ? AND NOT EXISTS (SELECT 1 FROM ad_details d "
                    "WHERE d.source = listings.source AND d.listing_id = listings.listing_id "
                    "AND d.found = 0)",
                    (source, seen_since.astimezone(timezone.utc).isoformat(timespec="seconds")),
                ).rowcount
        except sqlite3.Error as exc:
            raise StorageError(f"restore_expired({source}) failed: {exc}") from exc

    def count_active_listings(self) -> int:
        conn = self._require_conn()
        with self._lock:
            return conn.execute(
                "SELECT COUNT(*) FROM listings WHERE is_active = 1"
            ).fetchone()[0]

    def listing_dates(self, source: str) -> dict[str, datetime | None]:
        """Id → ``posted_at`` of every listing ever stored from ``source``, active or not."""
        conn = self._require_conn()
        with self._lock:
            return {
                row[0]: datetime.fromisoformat(row[1]) if row[1] else None
                for row in conn.execute(
                    "SELECT listing_id, posted_at FROM listings WHERE source = ?", (source,)
                )
            }

    # ------------------------------------------------------------------ #
    # Small app state (the ``meta`` table)
    # ------------------------------------------------------------------ #

    def get_meta(self, key: str) -> str | None:
        conn = self._require_conn()
        with self._lock:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set_meta(self, key: str, value: str) -> None:
        conn = self._require_conn()
        try:
            with self._tx():
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"set_meta failed: {exc}") from exc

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
        """Store a score as the current one for its (listing, profile) pair.

        The history lists real changes: a score that moved less than
        :data:`SCORE_CHANGE` replaces the current one. Every new ad moves the
        prices others are compared with, so nearly all scores move a little in
        every check.
        """
        conn = self._require_conn()
        key = (source, result.listing_id, result.profile_name)
        values = {
            "final_score": result.final_score,
            "confidence": result.confidence,
            "cpu_score": result.cpu_score,
            "gpu_score": result.gpu_score,
            "performance_score": result.performance_score,
            "hardware_data_source": result.hardware_data_source,
            "explanation": result.explanation,
            "components_json": json.dumps(
                [c.model_dump() for c in result.components], ensure_ascii=False, default=str
            ),
            "scored_at": result.scored_at.isoformat(timespec="seconds"),
            "score_low": result.score_low,
            "score_high": result.score_high,
        }
        try:
            with self._tx():
                current = conn.execute(
                    "SELECT id, final_score FROM scores "
                    "WHERE source=? AND listing_id=? AND profile_name=? AND is_current=1 "
                    "ORDER BY id DESC LIMIT 1",
                    key,
                ).fetchone()
                if current is not None and abs(current["final_score"] - result.final_score) < SCORE_CHANGE:
                    conn.execute(
                        f"UPDATE scores SET {', '.join(f'{name}=?' for name in values)} WHERE id=?",
                        (*values.values(), current["id"]),
                    )
                    return
                conn.execute(
                    "UPDATE scores SET is_current=0 "
                    "WHERE source=? AND listing_id=? AND profile_name=? AND is_current=1",
                    key,
                )
                conn.execute(
                    f"INSERT INTO scores (source, listing_id, profile_name, {', '.join(values)}) "
                    f"VALUES ({', '.join('?' * (3 + len(values)))})",
                    (*key, *values.values()),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"save_score({result.listing_id}) failed: {exc}") from exc

    def current_final_scores(self, profile_name: str) -> list[float]:
        """The scores of a profile's ads still for sale, best first."""
        conn = self._require_conn()
        with self._lock:
            return [row[0] for row in conn.execute(
                "SELECT s.final_score FROM scores s "
                "JOIN listings l ON l.source = s.source AND l.listing_id = s.listing_id "
                "WHERE s.profile_name = ? AND s.is_current = 1 AND l.is_active = 1 "
                "ORDER BY s.final_score DESC", (profile_name,)
            )]

    def retire_scores(self, profile_name: str, keys: Iterable[tuple[str, str]]) -> None:
        """Keep the scores of these (source, listing_id) as history only.

        For listings that no longer pass the profile's filters.
        """
        conn = self._require_conn()
        try:
            with self._tx():
                conn.executemany(
                    "UPDATE scores SET is_current=0 "
                    "WHERE source=? AND listing_id=? AND profile_name=? AND is_current=1",
                    [(source, listing_id, profile_name) for source, listing_id in keys],
                )
        except sqlite3.Error as exc:
            raise StorageError(f"retire_scores({profile_name}) failed: {exc}") from exc

    def retire_other_profiles(self, active_names: Iterable[str]) -> None:
        """Keep the scores of every profile not named here as history only."""
        conn = self._require_conn()
        names = list(active_names)
        marks = ",".join("?" * len(names))
        try:
            with self._tx():
                conn.execute(
                    f"UPDATE scores SET is_current=0 WHERE is_current=1 "
                    f"AND profile_name NOT IN ({marks})",
                    names,
                )
        except sqlite3.Error as exc:
            raise StorageError(f"retire_other_profiles failed: {exc}") from exc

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
        first. The scheduler reads it to space out price-drop alerts."""
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute(
                "SELECT listing_id, source, profile_name, channel, score, "
                "price_bam, sent_at, reason FROM notifications "
                "WHERE listing_id = ? ORDER BY sent_at ASC",
                (listing_id,),
            ).fetchall()
        return [dict(r) for r in rows]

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
            with self._tx():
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
    # Held alerts
    # ------------------------------------------------------------------ #

    def held_alerts(self) -> list[dict[str, Any]]:
        """Alerts earlier checks owed but did not send, oldest first."""
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute(
                "SELECT source, listing_id, event_type, old_price_eur, held_since "
                "FROM held_alerts ORDER BY held_since ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def replace_held_alerts(self, alerts: Iterable[Mapping[str, Any]]) -> None:
        """Make ``alerts`` the whole set of held alerts.

        Each needs ``source``, ``listing_id`` and ``held_since`` (ISO 8601);
        ``event_type`` defaults to 'new_deal' and ``old_price_eur`` to none.
        """
        conn = self._require_conn()
        rows = [
            (
                a["source"],
                a["listing_id"],
                a.get("event_type") or "new_deal",
                a.get("old_price_eur"),
                a["held_since"],
            )
            for a in alerts
        ]
        try:
            with self._tx():
                conn.execute("DELETE FROM held_alerts")
                conn.executemany(
                    "INSERT OR REPLACE INTO held_alerts "
                    "(source, listing_id, event_type, old_price_eur, held_since) "
                    "VALUES (?,?,?,?,?)",
                    rows,
                )
        except sqlite3.Error as exc:
            raise StorageError(f"replace_held_alerts failed: {exc}") from exc

    # ------------------------------------------------------------------ #
    # Listings not yet through a check's alerts
    # ------------------------------------------------------------------ #

    def unalerted_listings(self) -> set[tuple[str, str]]:
        """(source, listing id) of the listings saved as new that no check has
        taken through its alerts yet."""
        conn = self._require_conn()
        with self._lock:
            rows = conn.execute("SELECT source, listing_id FROM unalerted_listings").fetchall()
        return {(r["source"], r["listing_id"]) for r in rows}

    def clear_unalerted(self, keys: Iterable[tuple[str, str]]) -> None:
        """Mark ``keys`` as through a check's alerts."""
        conn = self._require_conn()
        try:
            with self._tx():
                conn.executemany(
                    "DELETE FROM unalerted_listings WHERE source = ? AND listing_id = ?",
                    list(keys),
                )
        except sqlite3.Error as exc:
            raise StorageError(f"clear_unalerted failed: {exc}") from exc

    # ------------------------------------------------------------------ #
    # Run logs
    # ------------------------------------------------------------------ #

    def log_run(self, entry: RunLogEntry) -> None:
        conn = self._require_conn()
        try:
            with self._tx():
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
