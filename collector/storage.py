"""SQLite storage for TenderScout: sources, opportunities and logs.

Separation rules enforced here:

* Source data lives in ``opportunities`` (+ documents/updates),
* AI interpretation lives in ``opportunity_ai``,
* run/AI telemetry lives in ``source_fetch_logs`` / ``analysis_runs``.
* ``source_url`` is written once on insert and never overwritten.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from filters import (
    escape_like,
    parse_exclude,
    sqlite_exclude_predicates,
    sqlite_status_predicates,
)
from models import NormalizedOpportunity
from search import regexp_match, strict_search_condition
from storage_common import (
    DOCUMENT_PROCESSING_STATUSES,
    NULL_DEADLINE_FILTER,
    PROCESSING_STATUSES,
    TRACKED_FIELDS,
    TRACKED_FIELDS as _TRACKED_FIELDS,
    collect_changes,
    db_value as _db_value,
    document_kind_for_url,
    filename_from_url as _filename_from_url,
    interleave_by_source,
    plan_document_sync,
    sync_report,
    utc_now_iso,
)

if TYPE_CHECKING:
    from storage_postgres import PostgresStorage

logger = logging.getLogger(__name__)

#: One process-wide write lock for SQLite analysis writes. Each worker has
#: its own connection, so a lock serializes their short write transactions
#: and lets SQLite's busy timeout handle any external process.
_DB_WRITE_LOCK = threading.RLock()


def _serialized_write(method: Any) -> Any:
    """Serialize one Storage write method across threads in this process."""

    @functools.wraps(method)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        with _DB_WRITE_LOCK:
            return method(self, *args, **kwargs)

    return wrapper

#: How many queued rows the document queue reads per requested slot so
#: the per-source interleave can fill the batch from every portal.
#: ``var/tenderscout.db`` tops out at 13 sources; the cap keeps the read
#: bounded if a queue ever holds far more sources than that.
_QUEUE_SOURCE_FANOUT = 50

__all__ = [
    "NULL_DEADLINE_FILTER",
    "Storage",
    "open_storage",
    "utc_now_iso",
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    adapter_type TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    robots_allowed INTEGER,
    terms_checked INTEGER,
    requires_authentication INTEGER,
    crawl_frequency TEXT,
    last_crawled_at TEXT,
    base_url TEXT,
    last_status TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id),
    external_id TEXT NOT NULL,
    reference_number TEXT,
    title TEXT,
    organization TEXT,
    description TEXT,
    source_url TEXT NOT NULL,
    source_name TEXT,
    published_at TEXT,
    deadline TEXT,
    location TEXT,
    province TEXT,
    category TEXT,
    sector TEXT,
    secondary_sector TEXT,
    sector_source TEXT,
    sector_confidence REAL,
    department TEXT,
    procurement_type TEXT,
    content_hash TEXT NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 1,
    duplicate_group_id TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_verified_at TEXT NOT NULL,
    last_updated TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    priority INTEGER NOT NULL DEFAULT 0,
    relevance_score INTEGER,
    relevance_reason TEXT,
    failure_reason TEXT,
    source_count INTEGER NOT NULL DEFAULT 1,
    raw_content TEXT,
    UNIQUE (source_id, external_id)
);

CREATE TABLE IF NOT EXISTS opportunity_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    filename TEXT,
    kind TEXT,
    content_hash TEXT,
    storage_path TEXT,
    mime_type TEXT,
    byte_size INTEGER,
    fetched_at TEXT,
    extracted_text TEXT,
    extracted_at TEXT,
    extraction_method TEXT,
    extraction_status TEXT,
    page_count INTEGER,
    ocr_pages INTEGER,
    ocr_confidence REAL,
    page_texts TEXT,
    processing_status TEXT NOT NULL DEFAULT 'pending',
    processing_reason TEXT,
    document_summary TEXT,
    extracted_content_hash TEXT,
    warnings TEXT,
    duplicate_of TEXT,
    UNIQUE (opportunity_id, url)
);

CREATE TABLE IF NOT EXISTS tender_analyses (
    opportunity_id INTEGER PRIMARY KEY REFERENCES opportunities(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending',
    stage TEXT,
    fingerprint TEXT,
    result TEXT,
    sources TEXT,
    provider TEXT,
    model TEXT,
    error_message TEXT,
    research_session_id TEXT,
    research_expires_at TEXT,
    research_progress TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS tender_chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    message TEXT NOT NULL,
    citations TEXT,
    created_at TEXT NOT NULL,
    user_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_tender_chat_opportunity
    ON tender_chat_messages (opportunity_id, id);

CREATE TABLE IF NOT EXISTS tender_document_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    document_id INTEGER REFERENCES opportunity_documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    document_name TEXT NOT NULL,
    page INTEGER NOT NULL,
    section TEXT,
    source_url TEXT NOT NULL,
    text TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    embedding_model TEXT,
    embedding TEXT,
    created_at TEXT NOT NULL,
    source_type TEXT,
    official_source_url TEXT,
    field_name TEXT,
    notice_reference TEXT,
    UNIQUE (document_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_tender_chunks_opportunity
    ON tender_document_chunks (opportunity_id, id);

CREATE TABLE IF NOT EXISTS opportunity_detail_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    value TEXT NOT NULL,
    source_url TEXT,
    fetched_at TEXT NOT NULL,
    UNIQUE (opportunity_id, label)
);

CREATE TABLE IF NOT EXISTS opportunity_fetch_runs (
    id TEXT PRIMARY KEY,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'running',
    page_url TEXT,
    page_text TEXT,
    candidates TEXT,
    results TEXT,
    details TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_fetch_runs_opportunity
    ON opportunity_fetch_runs (opportunity_id, created_at DESC);

CREATE TABLE IF NOT EXISTS opportunity_requirements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    requirement TEXT,
    is_mandatory INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'source',
    created_at TEXT NOT NULL,
    UNIQUE (opportunity_id, label)
);

CREATE TABLE IF NOT EXISTS profile_preferences (
    user_id TEXT PRIMARY KEY,
    sectors TEXT,
    source_ids TEXT,
    buyers TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sector_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    old_sector TEXT,
    new_sector TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opportunity_field_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    field_name TEXT NOT NULL,
    value TEXT,
    page INTEGER,
    source_sentence TEXT,
    method TEXT NOT NULL DEFAULT 'rule',
    confidence REAL,
    created_at TEXT NOT NULL,
    UNIQUE (opportunity_id, field_name)
);

CREATE TABLE IF NOT EXISTS opportunity_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    detected_at TEXT NOT NULL,
    update_type TEXT NOT NULL,
    is_corrigendum INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS source_fetch_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    found INTEGER,
    created INTEGER,
    updated INTEGER,
    failed INTEGER,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS opportunity_ai (
    opportunity_id INTEGER PRIMARY KEY REFERENCES opportunities(id) ON DELETE CASCADE,
    category TEXT,
    subcategory TEXT,
    keywords TEXT,
    procurement_type TEXT,
    requirements TEXT,
    date_conflicts TEXT,
    prompt_version TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS analysis_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    prompt_version TEXT,
    duration_ms INTEGER,
    tokens INTEGER,
    status TEXT NOT NULL,
    error_message TEXT,
    user_id TEXT,
    opportunity_id INTEGER REFERENCES opportunities(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

-- Deduplication review queue: uncertain duplicate pairs are parked here
-- instead of being auto-merged (see collector/dedup.py).
CREATE TABLE IF NOT EXISTS dedup_review_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id_a INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    opportunity_id_b INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    score REAL NOT NULL,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    CHECK (opportunity_id_a < opportunity_id_b),
    UNIQUE (opportunity_id_a, opportunity_id_b)
);

-- Operational alerts raised by the collector (e.g. 3 consecutive failed
-- runs of a source). Separate from the per-user `alerts` table.
CREATE TABLE IF NOT EXISTS operational_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
    alert_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'error',
    message TEXT NOT NULL,
    consecutive_failures INTEGER,
    channel TEXT NOT NULL DEFAULT 'internal',
    created_at TEXT NOT NULL,
    notified_at TEXT,
    acknowledged_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT,
    entity_id TEXT,
    details TEXT
);

-- ===== user-owned tables (mirrors the Supabase contract for offline
-- ===== testing; production RLS lives in supabase/migrations) =====
CREATE TABLE IF NOT EXISTS profiles (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL UNIQUE,
    company_name TEXT,
    plan TEXT NOT NULL DEFAULT 'free',
    alert_threshold INTEGER NOT NULL DEFAULT 60,
    exclude_words TEXT,
    contact_email TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS company_capabilities (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT,
    keywords TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    UNIQUE (user_id, name)
);

CREATE TABLE IF NOT EXISTS target_regions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    province TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, province)
);

CREATE TABLE IF NOT EXISTS target_categories (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    category TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, category)
);

CREATE TABLE IF NOT EXISTS opportunity_matches (
    id TEXT PRIMARY KEY,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    relevance_score INTEGER NOT NULL CHECK (relevance_score BETWEEN 0 AND 100),
    level TEXT NOT NULL CHECK (level IN ('HIGH', 'MEDIUM', 'LOW')),
    reasons TEXT NOT NULL DEFAULT '[]',
    prompt_version TEXT,
    model TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (opportunity_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_matches_user_score
    ON opportunity_matches (user_id, relevance_score DESC);

CREATE TABLE IF NOT EXISTS saved_opportunities (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, opportunity_id)
);

CREATE TABLE IF NOT EXISTS alerts (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    type TEXT NOT NULL CHECK (type IN
        ('new_match', 'deadline_approaching', 'opportunity_updated', 'corrigendum')),
    title TEXT NOT NULL,
    body TEXT,
    channel TEXT NOT NULL DEFAULT 'in_app',
    created_at TEXT NOT NULL,
    read_at TEXT,
    UNIQUE (user_id, opportunity_id, type)
);

CREATE TABLE IF NOT EXISTS rfps (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    opportunity_id INTEGER REFERENCES opportunities(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'in_review', 'reviewed', 'exported')),
    content TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rfp_sections (
    id TEXT PRIMARY KEY,
    rfp_id TEXT NOT NULL REFERENCES rfps(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    heading TEXT NOT NULL,
    content TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (rfp_id, heading)
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    plan TEXT NOT NULL DEFAULT 'free',
    status TEXT NOT NULL DEFAULT 'active',
    provider TEXT,
    provider_ref TEXT,
    current_period_start TEXT,
    current_period_end TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_counters (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    period TEXT NOT NULL,
    feature TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE (user_id, period, feature)
);

CREATE INDEX IF NOT EXISTS idx_opportunities_source_ref
    ON opportunities (source_id, reference_number);

CREATE INDEX IF NOT EXISTS idx_opportunities_deadline ON opportunities (deadline);
CREATE INDEX IF NOT EXISTS idx_opportunities_source ON opportunities (source_id);
"""

#: Hard cap on rows per list_opportunities() page (shared by the API).
#: Kept deliberately loose; the API layer uses a smaller default.
_API_RESULT_LIMIT_MAX = 500

#: Sentinel for list_opportunities(deadline_after=...): "no lower bound".
#: A unique object() so callers can never collide with a real datetime
#: or None; the API maps `deadline_after=False` (POST) / `deadline_after
#: =null` (GET) onto it. Defined (and imported) in storage_common so the
#: Postgres backend compares against the very same object.

#: Columns added after the first schema shipped (applied to pre-existing
#: databases with ALTER TABLE; new databases get them from _SCHEMA).
_COLUMN_MIGRATIONS: dict[str, dict[str, str]] = {
    "sources": {
        "base_url": "TEXT",
        "last_status": "TEXT",
        "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
    },
    "opportunities": {
        "source_name": "TEXT",
        "province": "TEXT",
        "sector": "TEXT",
        "secondary_sector": "TEXT",
        "sector_source": "TEXT",
        "sector_confidence": "REAL",
        "department": "TEXT",
        "source_count": "INTEGER NOT NULL DEFAULT 1",
        "last_updated": "TEXT",
        "status": "TEXT NOT NULL DEFAULT 'pending'",
        "priority": "INTEGER NOT NULL DEFAULT 0",
        "relevance_score": "INTEGER",
        "relevance_reason": "TEXT",
        "failure_reason": "TEXT",
    },
    "opportunity_documents": {
        "kind": "TEXT",
        "content_hash": "TEXT",
        "storage_path": "TEXT",
        "mime_type": "TEXT",
        "byte_size": "INTEGER",
        "fetched_at": "TEXT",
        "extracted_text": "TEXT",
        "extracted_at": "TEXT",
        "extraction_method": "TEXT",
        "extraction_status": "TEXT",
        "page_count": "INTEGER",
        "ocr_pages": "INTEGER",
        "ocr_confidence": "REAL",
        "page_texts": "TEXT",
        "discovered_label": "TEXT",
        "access_status": "TEXT",
        "access_reason": "TEXT",
        "discovered_at": "TEXT",
        "processing_status": "TEXT NOT NULL DEFAULT 'pending'",
        "processing_reason": "TEXT",
        "document_summary": "TEXT",
        "extracted_content_hash": "TEXT",
        "warnings": "TEXT",
        "duplicate_of": "TEXT",
    },
    "tender_analyses": {
        "research_session_id": "TEXT",
        "research_expires_at": "TEXT",
        "research_progress": "TEXT",
    },
    "tender_document_chunks": {
        "section": "TEXT",
        "source_type": "TEXT",
        "official_source_url": "TEXT",
        "field_name": "TEXT",
        "notice_reference": "TEXT",
    },
    "opportunity_updates": {
        "is_corrigendum": "INTEGER NOT NULL DEFAULT 0",
    },
    "profiles": {
        "exclude_words": "TEXT",
    },
    "analysis_runs": {
        "error_message": "TEXT",
        "user_id": "TEXT",
        "opportunity_id": "INTEGER",
    },
    "tender_chat_messages": {
        "user_id": "TEXT",
    },
}


def _append_filter_clause(
    clause: str | None, params: list[Any] | None
) -> tuple[str, list[Any]]:
    """Turn a " WHERE ..." clause into an " AND (...)" suffix.

    Notification buckets have their own WHERE block; the shared filter
    engine's predicate is appended so both use the same rules.
    """
    if not clause:
        return "", []
    inner = clause.strip()
    if inner.upper().startswith("WHERE "):
        inner = inner[len("WHERE ") :]
    return f" AND ({inner})", list(params or [])


class Storage:
    """SQLite-backed persistence for the TenderScout collector.

    A single SQLite file holds sources, opportunities (source data only),
    per-opportunity documents and update history, fetch logs, AI analysis
    results and AI run logs.
    """

    def __init__(
        self,
        db_path: str | Path = "tenderscout.db",
        *,
        check_same_thread: bool = True,
    ) -> None:
        """Open (and create if needed) the database at ``db_path``.

        ``check_same_thread=False`` lifts SQLite's same-thread check so
        one Storage can be shared across threads (the API layer does
        this) -- the caller then owns serializing access to
        :attr:`conn`.
        """
        self.db_path = Path(db_path)
        if str(self.db_path.parent) not in ("", ".") and not self.db_path.parent.exists():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=check_same_thread,
            timeout=30.0,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("REGEXP", 2, regexp_match)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self._create_schema()

    def _create_schema(self) -> None:
        """Create all tables and indexes if they do not exist."""
        self.conn.executescript(_SCHEMA)
        self._ensure_columns()
        self.conn.commit()

    def _ensure_columns(self) -> None:
        """Add columns that shipped after the first schema version.

        ``CREATE TABLE IF NOT EXISTS`` never alters an existing table, so
        databases created before a column existed get it here (guarded by
        PRAGMA table_info, hence idempotent).
        """
        for table, columns in _COLUMN_MIGRATIONS.items():
            existing = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            if not existing:
                continue
            for name, declaration in columns.items():
                if name not in existing:
                    self.conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                    )
        # Older databases made document_id NOT NULL. Web/API notice chunks
        # have no attachment row, so rebuild the table once with a nullable
        # document_id and keep every existing row and index.
        self._ensure_nullable_chunk_document_id()
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tender_chunks_notice "
            "ON tender_document_chunks "
            "(opportunity_id, source_type, chunk_index) "
            "WHERE source_type IS NOT NULL"
        )
        # Created here, after the lifecycle columns are added to older
        # databases, so the index never references a missing column.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_opportunities_processing_queue "
            "ON opportunities (status, priority DESC, last_updated)"
        )
        self.conn.execute(
            "UPDATE opportunities SET last_updated = COALESCE(last_updated, first_seen_at) "
            "WHERE last_updated IS NULL"
        )
        # Created here, after user_id is added to older databases.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tender_chat_user "
            "ON tender_chat_messages (opportunity_id, user_id, id)"
        )

    def _ensure_nullable_chunk_document_id(self) -> None:
        """Rebuild an old chunks table whose document_id is NOT NULL."""
        rows = list(self.conn.execute("PRAGMA table_info(tender_document_chunks)"))
        doc_col = next((row for row in rows if row["name"] == "document_id"), None)
        if doc_col is None or not int(doc_col["notnull"] or 0):
            return
        columns = [
            "id",
            "opportunity_id",
            "document_id",
            "chunk_index",
            "document_name",
            "page",
            "section",
            "source_url",
            "text",
            "content_hash",
            "embedding_model",
            "embedding",
            "created_at",
            "source_type",
            "official_source_url",
            "field_name",
            "notice_reference",
        ]
        existing = {row["name"] for row in rows}
        readable = [name for name in columns if name in existing]
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self.conn.execute(
                "CREATE TABLE tender_document_chunks_new ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "opportunity_id INTEGER NOT NULL REFERENCES opportunities(id) "
                "ON DELETE CASCADE, "
                "document_id INTEGER REFERENCES opportunity_documents(id) "
                "ON DELETE CASCADE, "
                "chunk_index INTEGER NOT NULL, "
                "document_name TEXT NOT NULL, page INTEGER NOT NULL, "
                "section TEXT, source_url TEXT NOT NULL, text TEXT NOT NULL, "
                "content_hash TEXT NOT NULL, embedding_model TEXT, "
                "embedding TEXT, created_at TEXT NOT NULL, source_type TEXT, "
                "official_source_url TEXT, field_name TEXT, "
                "notice_reference TEXT, UNIQUE (document_id, chunk_index))"
            )
            names = ", ".join(readable)
            self.conn.execute(
                f"INSERT INTO tender_document_chunks_new ({names}) "
                f"SELECT {names} FROM tender_document_chunks"
            )
            self.conn.execute("DROP TABLE tender_document_chunks")
            self.conn.execute(
                "ALTER TABLE tender_document_chunks_new "
                "RENAME TO tender_document_chunks"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tender_chunks_opportunity "
                "ON tender_document_chunks (opportunity_id, id)"
            )
            self.conn.commit()
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        """Close the database connection."""
        self.conn.close()

    # ------------------------------------------------------------------
    # sources
    # ------------------------------------------------------------------

    def get_or_create_source(self, name: str, adapter_type: str) -> int:
        """Return the id of the named source row, creating it if needed."""
        row = self.conn.execute(
            "SELECT id FROM sources WHERE name = ?", (name,)
        ).fetchone()
        if row is not None:
            return int(row["id"])
        cur = self.conn.execute(
            "INSERT INTO sources (name, adapter_type) VALUES (?, ?)",
            (name, adapter_type),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def register_source(
        self,
        name: str,
        adapter_type: str,
        *,
        base_url: str | None = None,
        active: bool = True,
        terms_checked: bool = False,
        requires_authentication: bool = False,
        crawl_frequency: str | None = None,
    ) -> int:
        """Insert or refresh a source's compliance facts.

        The registry owns ``base_url``/``active``/``terms_checked``/
        ``requires_authentication``/``crawl_frequency`` and overwrites
        them on every call; runtime columns (``last_crawled_at``,
        ``last_status``, ``consecutive_failures``, ``robots_allowed``)
        are never touched here.
        """
        row = self.conn.execute(
            "SELECT id FROM sources WHERE name = ?", (name,)
        ).fetchone()
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO sources (name, adapter_type, base_url, active, "
                "terms_checked, requires_authentication, crawl_frequency) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    adapter_type,
                    base_url,
                    int(active),
                    int(terms_checked),
                    int(requires_authentication),
                    crawl_frequency,
                ),
            )
            self.conn.commit()
            return int(cur.lastrowid)
        source_id = int(row["id"])
        self.conn.execute(
            "UPDATE sources SET adapter_type = ?, base_url = ?, active = ?, "
            "terms_checked = ?, requires_authentication = ?, crawl_frequency = ? "
            "WHERE id = ?",
            (
                adapter_type,
                base_url,
                int(active),
                int(terms_checked),
                int(requires_authentication),
                crawl_frequency,
                source_id,
            ),
        )
        self.conn.commit()
        return source_id

    def get_source_by_id(self, source_id: int) -> dict[str, Any] | None:
        """Return one source row by id as a plain dict, or None."""
        row = self.conn.execute(
            "SELECT * FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def set_robots_allowed(self, source_id: int, allowed: bool | None) -> None:
        """Record the latest robots.txt verdict for a source."""
        self.conn.execute(
            "UPDATE sources SET robots_allowed = ? WHERE id = ?",
            (None if allowed is None else int(allowed), source_id),
        )
        self.conn.commit()

    def set_source_status(
        self,
        source_id: int,
        *,
        last_status: str,
        last_crawled_at: str,
        consecutive_failures: int,
    ) -> None:
        """Update a source's runtime health fields after a run."""
        self.conn.execute(
            "UPDATE sources SET last_status = ?, last_crawled_at = ?, "
            "consecutive_failures = ? WHERE id = ?",
            (last_status, last_crawled_at, consecutive_failures, source_id),
        )
        self.conn.commit()

    def insert_operational_alert(
        self,
        source_id: int,
        alert_type: str,
        *,
        severity: str = "error",
        message: str,
        consecutive_failures: int = 0,
        channel: str = "internal",
    ) -> int:
        """Write one ``operational_alerts`` row and return its id."""
        cur = self.conn.execute(
            "INSERT INTO operational_alerts "
            "(source_id, alert_type, severity, message, consecutive_failures, "
            "channel, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                source_id,
                alert_type,
                severity,
                message,
                consecutive_failures,
                channel,
                utc_now_iso(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def has_open_operational_alert(self, source_id: int, alert_type: str) -> bool:
        """True when an unacknowledged alert of this type is open."""
        row = self.conn.execute(
            "SELECT 1 FROM operational_alerts WHERE source_id = ? "
            "AND alert_type = ? AND acknowledged_at IS NULL LIMIT 1",
            (source_id, alert_type),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # opportunities
    # ------------------------------------------------------------------

    def upsert_opportunity(
        self,
        normalized: NormalizedOpportunity,
        source_id: int,
        raw_content: str | None = None,
    ) -> str:
        """Insert or update an opportunity, returning the upsert status.

        Returns ``"created"``, ``"unchanged"`` or ``"updated"``:

        * unknown (source_id, external_id) -> insert and return
          ``"created"``.
        * no changed fields -> bump ``last_verified_at`` only and return
          ``"unchanged"``.
        * otherwise -> write one ``opportunity_updates`` row per changed
          field (deadline changes use update_type ``"deadline_change"``),
          update the record, and return ``"updated"``.

        Change detection compares every normalized field (a superset of
        the fields covered by ``content_hash``), so changes in fields
        such as ``location`` are detected too. ``source_url`` is set only
        on insert and is NEVER overwritten.
        """
        now = utc_now_iso()
        new_hash = normalized.content_hash()
        existing = self.conn.execute(
            "SELECT * FROM opportunities WHERE source_id = ? AND external_id = ?",
            (source_id, normalized.external_id),
        ).fetchone()

        if existing is None:
            cur = self.conn.execute(
                """
                INSERT INTO opportunities (
                    source_id, external_id, reference_number, title,
                    organization, description, source_url, source_name,
                    published_at, deadline, location, province, sector,
                    sector_source, sector_confidence, department, category,
                    procurement_type, content_hash,
                    first_seen_at, last_seen_at, last_verified_at, raw_content
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    normalized.external_id,
                    normalized.reference_number,
                    normalized.title,
                    normalized.organization,
                    normalized.description,
                    normalized.source_url,
                    normalized.source_name,
                    _db_value(normalized.published_at),
                    _db_value(normalized.deadline),
                    normalized.location,
                    normalized.province,
                    normalized.sector,
                    normalized.sector_source,
                    normalized.sector_confidence,
                    normalized.department,
                    normalized.category,
                    normalized.procurement_type,
                    new_hash,
                    now,
                    now,
                    now,
                    raw_content,
                ),
            )
            opportunity_id = int(cur.lastrowid)
            self._sync_documents(opportunity_id, normalized.document_urls)
            self.conn.commit()
            return "created"

        opportunity_id = int(existing["id"])
        changes = self._collect_changes(existing, opportunity_id, normalized)

        if not changes:
            # Still listed on the source: refresh both timestamps so the
            # stale no-deadline pruning keeps open rows alive.
            self.conn.execute(
                "UPDATE opportunities SET last_seen_at = ?, last_verified_at = ? "
                "WHERE id = ?",
                (now, now, opportunity_id),
            )
            self.conn.commit()
            return "unchanged"

        # A changed source-content hash means a corrigendum: the cached
        # summary/chunks are stale, so return the tender to the queue.
        # A tracked-field change that does not affect the hash (for
        # example a reclassified sector) must NOT trigger a re-scrape.
        hash_changed = new_hash != str(existing["content_hash"] or "")
        for field_name, old_value, new_value in changes:
            update_type = (
                "deadline_change" if field_name == "deadline" else "field_change"
            )
            self._record_update(
                opportunity_id,
                field_name,
                old_value,
                new_value,
                update_type,
                now,
                is_corrigendum=hash_changed,
            )

        # document_urls has no column on `opportunities` (documents live in
        # opportunity_documents); only tracked scalar fields go into the UPDATE.
        column_changes = [c for c in changes if c[0] in _TRACKED_FIELDS]
        set_clauses = [f"{name} = ?" for name, _, _ in column_changes]
        params = [new_value for _, _, new_value in column_changes]
        set_clauses += ["content_hash = ?", "last_seen_at = ?", "last_verified_at = ?"]
        if hash_changed:
            set_clauses += [
                "status = 'pending'",
                "failure_reason = NULL",
                "last_updated = ?",
            ]
            params.append(now)
        self.conn.execute(
            f"""
            UPDATE opportunities
               SET {", ".join(set_clauses)}
             WHERE id = ?
            """,
            (*params, new_hash, now, now, opportunity_id),
        )
        self._sync_documents(opportunity_id, normalized.document_urls)
        self.conn.commit()
        return "updated"

    def _collect_changes(
        self,
        existing: sqlite3.Row,
        opportunity_id: int,
        normalized: NormalizedOpportunity,
    ) -> list[tuple[str, Any, Any]]:
        """Compare stored values against a normalized listing.

        Delegates to :func:`storage_common.collect_changes` so the
        SQLite and Postgres backends detect changes with identical
        rules. Returns ``(field, old_value, new_value)`` tuples for
        every tracked field and for the document list that differs.
        """
        return collect_changes(
            dict(existing),
            self._stored_document_urls(opportunity_id),
            normalized,
        )

    def _stored_document_urls(self, opportunity_id: int) -> list[str]:
        """Return stored document URLs in insertion order."""
        rows = self.conn.execute(
            "SELECT url FROM opportunity_documents WHERE opportunity_id = ? ORDER BY id",
            (opportunity_id,),
        ).fetchall()
        return [row["url"] for row in rows]

    def _sync_documents(
        self, opportunity_id: int, urls: list[str]
    ) -> dict[str, Any]:
        """Reconcile the stored document list with the latest collection.

        Preserve-upsert, not delete-all: a row whose URL (normalized,
        see :func:`storage_common.normalize_document_url`) is still in
        ``urls`` is left untouched, so its ``content_hash``,
        ``storage_path``, ``fetched_at`` and extracted text survive a
        re-collected listing. New URLs are inserted; only rows whose URL
        disappeared from the list are deleted. An empty list deletes
        nothing - a listing-only pass must never wipe documents that a
        detail page already found. Disk files are never touched here.

        Returns ``{"added": n, "kept": n, "removed": [url, ...]}``.
        """
        rows = self.conn.execute(
            "SELECT id, url FROM opportunity_documents WHERE opportunity_id = ? ORDER BY id",
            (opportunity_id,),
        ).fetchall()
        plan = plan_document_sync(((int(row["id"]), str(row["url"])) for row in rows), urls)
        for document_id in plan["delete"]:
            self.conn.execute("DELETE FROM opportunity_documents WHERE id = ?", (document_id,))
        for url in plan["insert"]:
            self.conn.execute(
                "INSERT INTO opportunity_documents "
                "(opportunity_id, url, filename, kind) VALUES (?, ?, ?, ?)",
                (
                    opportunity_id,
                    url,
                    _filename_from_url(url),
                    document_kind_for_url(url),
                ),
            )
        report = sync_report(
            len(plan["insert"]),
            len(rows) - len(plan["delete"]),
            plan["removed"],
        )
        if report["removed"]:
            logger.warning(
                "opportunity %s: removed %d document row(s) no longer listed: %s",
                opportunity_id,
                len(report["removed"]),
                report["removed"],
            )
        return report

    def detail_coverage(self, source_id: int) -> dict[str, tuple[bool, bool]]:
        """Return ``external_id -> (has description, has documents)``.

        Used to order detail-page fetches so the per-run cap covers
        rows without stored documents first (see
        :meth:`~adapters.base.SourceAdapter.prefer_uncovered_listings`).
        """
        rows = self.conn.execute(
            "SELECT o.external_id, "
            "CASE WHEN o.description IS NOT NULL "
            "AND TRIM(o.description) != '' THEN 1 ELSE 0 END AS has_description, "
            "CASE WHEN COUNT(d.id) > 0 THEN 1 ELSE 0 END AS has_documents "
            "FROM opportunities o "
            "LEFT JOIN opportunity_documents d ON d.opportunity_id = o.id "
            "WHERE o.source_id = ? GROUP BY o.id",
            (source_id,),
        ).fetchall()
        return {
            str(row["external_id"]): (
                bool(row["has_description"]),
                bool(row["has_documents"]),
            )
            for row in rows
        }

    def _record_update(
        self,
        opportunity_id: int,
        field: str,
        old_value: Any,
        new_value: Any,
        update_type: str,
        detected_at: str,
        *,
        is_corrigendum: bool = False,
    ) -> None:
        """Write one row into ``opportunity_updates``."""
        self.conn.execute(
            "INSERT INTO opportunity_updates "
            "(opportunity_id, field, old_value, new_value, detected_at, "
            "update_type, is_corrigendum) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                opportunity_id,
                field,
                old_value,
                new_value,
                detected_at,
                update_type,
                1 if is_corrigendum else 0,
            ),
        )

    # ------------------------------------------------------------------
    # processing lifecycle queue (Stage 2 worker; Step 1 schema/queue)
    # ------------------------------------------------------------------

    def list_tenders_for_processing(
        self,
        limit: int = 0,
        *,
        statuses: tuple[str, ...] = ("pending",),
        source_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return tenders the background worker should process next.

        Higher ``priority`` wins (on-demand prioritisation sets it above
        normal queued work); within a priority the oldest-updated row is
        first so a crashed worker resumes from the front of the queue.
        ``scraping`` rows are excluded: a stale claim is reclaimed only by
        :meth:`claim_tender_processing` with an explicit cutoff.
        """
        if not statuses:
            return []
        unknown = set(statuses) - set(PROCESSING_STATUSES)
        if unknown:
            raise ValueError(f"unknown processing status: {sorted(unknown)}")
        placeholders = ", ".join("?" for _ in statuses)
        sql = (
            "SELECT o.id, o.external_id, o.title, o.source_id, "
            "s.name AS source_name, o.status, o.priority, o.last_updated, "
            "o.source_url, o.content_hash FROM opportunities o "
            "JOIN sources s ON s.id = o.source_id "
            f"WHERE o.status IN ({placeholders})"
        )
        params: list[Any] = list(statuses)
        if source_name:
            sql += " AND s.name = ?"
            params.append(source_name)
        sql += (
            " ORDER BY o.priority DESC, "
            "COALESCE(o.last_updated, o.first_seen_at) ASC, o.id ASC"
        )
        if limit and limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    @_serialized_write
    def claim_tender_processing(
        self, opportunity_id: int, *, stale_before: str
    ) -> bool:
        """Atomically claim one tender for the worker.

        A fresh ``scraping`` row belongs to another worker and is not
        reclaimable. A claim older than ``stale_before`` is treated as
        abandoned (worker crash) and may be taken over. Returns True only
        for the worker that performed the transition.
        """
        now = utc_now_iso()
        cur = self.conn.execute(
            "UPDATE opportunities SET status = 'scraping', "
            "last_updated = ?, failure_reason = NULL "
            "WHERE id = ? AND (status = 'pending' OR "
            "(status = 'scraping' AND last_updated IS NOT NULL "
            "AND last_updated < ?))",
            (now, opportunity_id, stale_before),
        )
        claimed = cur.rowcount > 0
        if claimed:
            self.conn.commit()
        return claimed

    @_serialized_write
    def mark_tender_processing(
        self,
        opportunity_id: int,
        status: str,
        *,
        failure_reason: str | None = None,
        last_updated: str | None = None,
    ) -> None:
        """Record a finished/failed processing stage on one tender."""
        if status not in PROCESSING_STATUSES:
            raise ValueError(f"unknown processing status: {status}")
        self.conn.execute(
            "UPDATE opportunities SET status = ?, last_updated = ?, "
            "failure_reason = ? WHERE id = ?",
            (
                status,
                last_updated or utc_now_iso(),
                failure_reason if status == "failed" else None,
                opportunity_id,
            ),
        )
        self.conn.commit()

    @_serialized_write
    def prioritize_tender(
        self, opportunity_id: int, *, priority: int | None = None
    ) -> int:
        """Put a tender at the front of the queue, returning its priority.

        ``priority=None`` takes the current maximum + 1, so the on-demand
        request always outranks queued work without a hard-coded ceiling.
        """
        if priority is None:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(priority), 0) + 1 AS next FROM opportunities"
            ).fetchone()
            priority = int(row["next"])
        cur = self.conn.execute(
            "UPDATE opportunities SET priority = ?, "
            "status = CASE WHEN status IN ('parsed', 'embedded') "
            "THEN 'pending' ELSE status END, "
            "failure_reason = NULL, last_updated = ? WHERE id = ?",
            (priority, utc_now_iso(), opportunity_id),
        )
        self.conn.commit()
        if not cur.rowcount:
            raise KeyError(opportunity_id)
        return priority

    def processing_queue_counts(self) -> dict[str, int]:
        """Counts per lifecycle status for the future admin endpoint."""
        counts = {status: 0 for status in PROCESSING_STATUSES}
        for row in self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM opportunities GROUP BY status"
        ):
            status = str(row["status"] or "pending")
            counts[status] = counts.get(status, 0) + int(row["n"])
        return counts

    @_serialized_write
    def requeue_failed_tenders(self, limit: int = 0) -> int:
        """Move failed tenders back to pending; returns the row count."""
        sql = "UPDATE opportunities SET status = 'pending', failure_reason = NULL, last_updated = ? WHERE status = 'failed'"
        params: list[Any] = [utc_now_iso()]
        if limit and limit > 0:
            sql += " AND id IN (SELECT id FROM opportunities WHERE status = 'failed' ORDER BY priority DESC, last_updated ASC LIMIT ?)"
            params.append(limit)
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return int(cur.rowcount)

    @_serialized_write
    def mark_document_processing(
        self,
        document_id: int,
        status: str,
        *,
        reason: str | None = None,
        document_summary: str | None = None,
        extracted_content_hash: str | None = None,
        extracted_at: str | None = None,
    ) -> None:
        """Record one document's processing result without failing the tender."""
        if status not in DOCUMENT_PROCESSING_STATUSES:
            raise ValueError(f"unknown document status: {status}")
        self.conn.execute(
            "UPDATE opportunity_documents SET processing_status = ?, "
            "processing_reason = ?, document_summary = ?, "
            "extracted_content_hash = ?, extracted_at = COALESCE(?, extracted_at) "
            "WHERE id = ?",
            (
                status,
                reason if status == "failed" else None,
                document_summary,
                extracted_content_hash,
                extracted_at,
                document_id,
            ),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # read helpers (used by tests and later stages)
    # ------------------------------------------------------------------

    def get_opportunity(self, opportunity_id: int) -> dict[str, Any] | None:
        """Return one opportunity row as a dict, or None."""
        row = self.conn.execute(
            "SELECT * FROM opportunities WHERE id = ?", (opportunity_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def requeue_missing_document_files(
        self, exists: Any
    ) -> int:
        """Clear storage paths whose file is gone, so they queue again.

        ``exists`` is a callable taking the stored relative path and
        returning True when the file is on disk. Rows whose file is
        missing go back to ``storage_path = NULL, fetched_at = NULL``.
        Returns the number of re-queued rows.
        """
        rows = self.conn.execute(
            "SELECT id, storage_path FROM opportunity_documents "
            "WHERE storage_path IS NOT NULL"
        ).fetchall()
        missing = [
            int(row["id"])
            for row in rows
            if not exists(str(row["storage_path"]))
        ]
        for document_id in missing:
            self.conn.execute(
                "UPDATE opportunity_documents SET storage_path = NULL, "
                "fetched_at = NULL, extraction_status = NULL WHERE id = ?",
                (document_id,),
            )
        if missing:
            self.conn.commit()
        return len(missing)

    def get_document(self, document_id: int) -> dict[str, Any] | None:
        """One document row by id, or None."""
        row = self.conn.execute(
            "SELECT * FROM opportunity_documents WHERE id = ?", (document_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def get_documents(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Return the documents attached to an opportunity."""
        rows = self.conn.execute(
            "SELECT * FROM opportunity_documents WHERE opportunity_id = ? ORDER BY id",
            (opportunity_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_updates(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Return the update history of an opportunity, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM opportunity_updates WHERE opportunity_id = ? ORDER BY id",
            (opportunity_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_opportunity_detail_fields(
        self, opportunity_id: int
    ) -> list[dict[str, Any]]:
        """Details last read from this tender's source page."""
        rows = self.conn.execute(
            "SELECT label, value, source_url, fetched_at "
            "FROM opportunity_detail_fields WHERE opportunity_id = ? "
            "ORDER BY id",
            (opportunity_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    @_serialized_write
    def replace_opportunity_detail_fields(
        self, opportunity_id: int, fields: list[dict[str, Any]]
    ) -> int:
        """Replace the detail table of one tender (idempotent)."""
        now = utc_now_iso()
        self.conn.execute(
            "DELETE FROM opportunity_detail_fields WHERE opportunity_id = ?",
            (opportunity_id,),
        )
        seen: set[str] = set()
        for row in fields:
            label = str(row.get("label") or "").strip()
            value = str(row.get("value") or "").strip()
            if not label or not value or label in seen:
                continue
            seen.add(label)
            self.conn.execute(
                "INSERT INTO opportunity_detail_fields "
                "(opportunity_id, label, value, source_url, fetched_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    opportunity_id,
                    label,
                    value,
                    row.get("source_url"),
                    row.get("fetched_at") or now,
                ),
            )
        self.conn.commit()
        return len(seen)

    @_serialized_write
    def apply_opportunity_detail_updates(
        self,
        opportunity_id: int,
        changes: dict[str, tuple[Any, Any]],
        *,
        update_type: str = "detail_refresh",
        detected_at: str | None = None,
    ) -> list[dict[str, Any]]:
        """Write selected column changes and one history row per change."""
        allowed = set(TRACKED_FIELDS)
        filtered = {k: v for k, v in changes.items() if k in allowed}
        if not filtered:
            return []
        now = detected_at or utc_now_iso()
        written: list[dict[str, Any]] = []
        for column, (old, new) in filtered.items():
            self.conn.execute(
                f"UPDATE opportunities SET {column} = ? WHERE id = ?",
                (new, opportunity_id),
            )
            self._record_update(
                opportunity_id, column, old, new, update_type, now
            )
            written.append({"field": column, "old": old, "new": new})
        self.conn.execute(
            "UPDATE opportunities SET last_updated = ? WHERE id = ?",
            (now, opportunity_id),
        )
        self.conn.commit()
        return written

    @_serialized_write
    def create_fetch_run(
        self,
        run_id: str,
        opportunity_id: int,
        *,
        page_url: str | None,
        page_text: str | None,
        candidates: list[dict[str, Any]],
        details: list[dict[str, Any]],
        status: str = "running",
        created_at: str | None = None,
    ) -> None:
        """Create one staged fetch run (state lives in the database)."""
        now = created_at or utc_now_iso()
        self.conn.execute(
            "INSERT INTO opportunity_fetch_runs (id, opportunity_id, status, "
            "page_url, page_text, candidates, results, details, error_message, "
            "created_at, updated_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, '{}', ?, NULL, ?, ?, NULL)",
            (
                run_id,
                opportunity_id,
                status,
                page_url,
                page_text,
                json.dumps(candidates),
                json.dumps(details),
                now,
                now,
            ),
        )
        self.conn.commit()

    def get_fetch_run(self, run_id: str) -> dict[str, Any] | None:
        """One staged fetch run by id, or None."""
        row = self.conn.execute(
            "SELECT * FROM opportunity_fetch_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized_write
    def update_fetch_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        candidates: list[dict[str, Any]] | None = None,
        results: dict[str, Any] | None = None,
        details: list[dict[str, Any]] | None = None,
        error_message: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        """Update the stored stage state of one fetch run."""
        row = self.get_fetch_run(run_id)
        if row is None:
            return
        now = utc_now_iso()
        self.conn.execute(
            "UPDATE opportunity_fetch_runs SET status = ?, candidates = ?, "
            "results = ?, details = ?, error_message = ?, updated_at = ?, "
            "finished_at = ? WHERE id = ?",
            (
                status if status is not None else row.get("status"),
                json.dumps(candidates)
                if candidates is not None
                else row.get("candidates"),
                json.dumps(results) if results is not None else row.get("results"),
                json.dumps(details) if details is not None else row.get("details"),
                error_message if error_message is not None else row.get("error_message"),
                now,
                finished_at if finished_at is not None else row.get("finished_at"),
                run_id,
            ),
        )
        self.conn.commit()

    def latest_completed_fetch_run(
        self, opportunity_id: int
    ) -> dict[str, Any] | None:
        """Most recent finished fetch run for one tender, or None."""
        row = self.conn.execute(
            "SELECT * FROM opportunity_fetch_runs WHERE opportunity_id = ? "
            "AND status = 'complete' ORDER BY finished_at DESC, rowid DESC LIMIT 1",
            (opportunity_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def count_active_fetch_runs(self, *, stale_before: str) -> int:
        """Fresh runs still marked running (concurrency limit)."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM opportunity_fetch_runs "
            "WHERE status = 'running' AND updated_at >= ?",
            (stale_before,),
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    # ------------------------------------------------------------------
    # document pipeline (Stage 5)
    # ------------------------------------------------------------------

    def list_documents_needing_fetch(
        self, limit: int = 0, source_name: str | None = None
    ) -> list[dict[str, Any]]:
        """Return document rows never fetched (or never attempted).

        The queue is round-robin per source: one document from each
        portal in turn, newest tender first inside a source. A plain
        newest-first order let one portal fill the whole batch and kept
        the older sources out of the queue indefinitely.

        ``limit=0`` means every queued document (still interleaved);
        ``source_name`` restricts the queue to one portal, in which case
        the order is simply newest tender first.
        """
        sql = (
            "SELECT d.id, d.opportunity_id, d.url, d.filename, "
            "s.name AS source_name FROM opportunity_documents d "
            "JOIN opportunities o ON o.id = d.opportunity_id "
            "JOIN sources s ON s.id = o.source_id "
            "WHERE d.storage_path IS NULL AND d.fetched_at IS NULL"
        )
        params: list[Any] = []
        if source_name:
            sql += " AND s.name = ?"
            params.append(source_name)
        sql += " ORDER BY d.opportunity_id DESC, d.id"
        if limit and limit > 0:
            # The interleaver trims to the limit, so the SQL must read
            # enough rows to fill it from every source.
            sql += " LIMIT ?"
            params.append(limit * _QUEUE_SOURCE_FANOUT)
        rows = self.conn.execute(sql, params).fetchall()
        return interleave_by_source(
            (dict(row) for row in rows),
            limit=limit,
            source_order=self._queue_source_order(source_name),
        )

    def _queue_source_order(self, source_name: str | None) -> list[str]:
        """Source names in collection order (``sources.id``) for the queue.

        The rotation serves the oldest registered portal first, so a
        portal that has been waiting longest always gets the first slot
        instead of whoever happens to own the highest ids.
        """
        if source_name:
            return [source_name]
        rows = self.conn.execute("SELECT name FROM sources ORDER BY id").fetchall()
        return [str(row["name"]) for row in rows]

    def mark_document_fetched(
        self,
        document_id: int,
        *,
        content_hash: str,
        storage_path: str,
        mime_type: str | None,
        byte_size: int,
        fetched_at: str,
    ) -> None:
        """Record a successful download of one document."""
        self.conn.execute(
            "UPDATE opportunity_documents SET content_hash = ?, storage_path = ?, "
            "mime_type = ?, byte_size = ?, fetched_at = ? WHERE id = ?",
            (content_hash, storage_path, mime_type, byte_size, fetched_at, document_id),
        )
        self.conn.commit()

    def mark_document_failed(self, document_id: int, *, fetched_at: str) -> None:
        """Mark one fetch attempt as done-but-empty (no stored content).

        The row keeps ``storage_path IS NULL`` so failures are visible,
        but ``fetched_at`` set means it will not be auto-retried;
        ``clear_failed_document_fetches`` puts it back in the queue.
        """
        self.conn.execute(
            "UPDATE opportunity_documents SET fetched_at = ? "
            "WHERE id = ? AND storage_path IS NULL",
            (fetched_at, document_id),
        )
        self.conn.commit()

    def mark_document_extracted(
        self,
        document_id: int,
        *,
        extracted_text: str | None,
        extracted_at: str,
        extraction_method: str | None = None,
        extraction_status: str | None = None,
        page_count: int | None = None,
        ocr_pages: int | None = None,
        ocr_confidence: float | None = None,
        page_texts: str | None = None,
    ) -> None:
        """Store extracted text and how each page was read."""
        self.conn.execute(
            "UPDATE opportunity_documents SET extracted_text = ?, "
            "extracted_at = ?, extraction_method = ?, extraction_status = ?, "
            "page_count = ?, ocr_pages = ?, ocr_confidence = ?, "
            "page_texts = ? WHERE id = ?",
            (
                extracted_text,
                extracted_at,
                extraction_method,
                extraction_status,
                page_count,
                ocr_pages,
                ocr_confidence,
                page_texts,
                document_id,
            ),
        )
        self.conn.commit()

    def mark_document_extraction_failed(
        self, document_id: int, *, status: str, extracted_at: str
    ) -> None:
        """Record why a downloaded document could not be read."""
        self.conn.execute(
            "UPDATE opportunity_documents SET extraction_status = ?, "
            "extracted_at = ? WHERE id = ?",
            (status, extracted_at, document_id),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # on-demand tender analysis (Phase A)
    # ------------------------------------------------------------------

    @_serialized_write
    def upsert_tender_analysis(
        self,
        opportunity_id: int,
        *,
        status: str,
        stage: str | None = None,
        fingerprint: str | None = None,
        result: str | None = None,
        sources: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        error_message: str | None = None,
        research_session_id: str | None = None,
        research_expires_at: str | None = None,
        research_progress: str | None = None,
        created_at: str | None = None,
    ) -> None:
        """Insert or update the analysis row for one tender.

        Values not passed keep what the row already has, so a progress
        update never wipes the stored result. Session fields are minimal
        metadata only; document text and embeddings stay in the
        ephemeral session store.
        """
        now = created_at or utc_now_iso()
        self.conn.execute(
            "INSERT INTO tender_analyses (opportunity_id, status, stage, "
            "fingerprint, result, sources, provider, model, error_message, "
            "research_session_id, research_expires_at, research_progress, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (opportunity_id) DO UPDATE SET "
            "status = excluded.status, "
            "stage = COALESCE(excluded.stage, tender_analyses.stage), "
            "fingerprint = COALESCE(excluded.fingerprint, tender_analyses.fingerprint), "
            "result = COALESCE(excluded.result, tender_analyses.result), "
            "sources = COALESCE(excluded.sources, tender_analyses.sources), "
            "provider = COALESCE(excluded.provider, tender_analyses.provider), "
            "model = COALESCE(excluded.model, tender_analyses.model), "
            "error_message = excluded.error_message, "
            "research_session_id = COALESCE(excluded.research_session_id, "
            "tender_analyses.research_session_id), "
            "research_expires_at = COALESCE(excluded.research_expires_at, "
            "tender_analyses.research_expires_at), "
            "research_progress = COALESCE(excluded.research_progress, "
            "tender_analyses.research_progress), "
            "updated_at = excluded.updated_at",
            (
                opportunity_id, status, stage, fingerprint, result, sources,
                provider, model, error_message, research_session_id,
                research_expires_at, research_progress, now, now,
            ),
        )
        self.conn.commit()

    def get_tender_analysis(self, opportunity_id: int) -> dict[str, Any] | None:
        """The analysis row for one tender, or None."""
        row = self.conn.execute(
            "SELECT * FROM tender_analyses WHERE opportunity_id = ?",
            (opportunity_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized_write
    def claim_tender_analysis(
        self, opportunity_id: int, *, stale_before: str
    ) -> bool:
        """Atomically claim one tender's analysis job.

        Returns False only when another worker has a fresh running claim.
        A finished or failed row is claimable again; a stale running row
        (updated before ``stale_before``) is also claimable.
        """
        now = utc_now_iso()
        cur = self.conn.execute(
            "UPDATE tender_analyses SET status = 'running', "
            "stage = 'discovering', error_message = NULL, updated_at = ? "
            "WHERE opportunity_id = ? AND "
            "(status <> 'running' OR updated_at IS NULL OR updated_at < ?)",
            (now, opportunity_id, stale_before),
        )
        if cur.rowcount:
            self.conn.commit()
            return True
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO tender_analyses "
            "(opportunity_id, status, stage, error_message, created_at, "
            "updated_at) VALUES (?, 'running', 'discovering', NULL, ?, ?)",
            (opportunity_id, now, now),
        )
        self.conn.commit()
        return bool(cur.rowcount)

    @_serialized_write
    def add_tender_chat_message(
        self,
        opportunity_id: int,
        *,
        role: str,
        message: str,
        citations: str | None,
        created_at: str,
        user_id: str | None = None,
    ) -> int:
        """Append one chat turn; returns its id."""
        cursor = self.conn.execute(
            "INSERT INTO tender_chat_messages (opportunity_id, role, message, "
            "citations, created_at, user_id) VALUES (?, ?, ?, ?, ?, ?)",
            (opportunity_id, role, message, citations, created_at, user_id),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def list_tender_chat_messages(
        self,
        opportunity_id: int,
        *,
        limit: int = 20,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Recent chat turns for one tender, oldest first.

        When ``user_id`` is given, only that user's turns are returned so
        separate chat histories stay isolated.
        """
        if user_id is not None:
            rows = self.conn.execute(
                "SELECT id, role, message, citations, created_at FROM "
                "tender_chat_messages WHERE opportunity_id = ? AND user_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (opportunity_id, user_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT id, role, message, citations, created_at FROM "
                "tender_chat_messages WHERE opportunity_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (opportunity_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    @_serialized_write
    def replace_tender_document_chunks(
        self,
        opportunity_id: int,
        document_id: int,
        *,
        document_name: str,
        source_url: str,
        chunks: list[dict[str, Any]],
        embedding_model: str | None = None,
        created_at: str | None = None,
    ) -> None:
        """Replace all stored RAG chunks for one document."""
        now = created_at or utc_now_iso()
        self.conn.execute(
            "DELETE FROM tender_document_chunks "
            "WHERE opportunity_id = ? AND document_id = ?",
            (opportunity_id, document_id),
        )
        for chunk in chunks:
            embedding = chunk.get("embedding")
            self.conn.execute(
                "INSERT INTO tender_document_chunks "
                "(opportunity_id, document_id, chunk_index, document_name, "
                "page, section, source_url, text, content_hash, embedding_model, "
                "embedding, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    opportunity_id,
                    document_id,
                    int(chunk["chunk_index"]),
                    document_name,
                    int(chunk["page"]),
                    chunk.get("section"),
                    source_url,
                    str(chunk["text"]),
                    str(chunk["content_hash"]),
                    embedding_model,
                    json.dumps(embedding) if embedding is not None else None,
                    now,
                ),
            )
        self.conn.commit()

    @_serialized_write
    def replace_tender_notice_chunks(
        self,
        opportunity_id: int,
        *,
        chunks: list[dict[str, Any]],
        embedding_model: str | None = None,
        created_at: str | None = None,
    ) -> int:
        """Replace all web/API notice chunks for one tender (idempotent).

        Notice chunks have no attachment row (``document_id`` is NULL) and
        carry source metadata so a citation can point at the official
        World Bank notice.
        """
        now = created_at or utc_now_iso()
        self.conn.execute(
            "DELETE FROM tender_document_chunks "
            "WHERE opportunity_id = ? AND source_type IS NOT NULL",
            (opportunity_id,),
        )
        for chunk in chunks:
            embedding = chunk.get("embedding")
            self.conn.execute(
                "INSERT INTO tender_document_chunks "
                "(opportunity_id, document_id, chunk_index, document_name, "
                "page, section, source_url, text, content_hash, embedding_model, "
                "embedding, created_at, source_type, official_source_url, "
                "field_name, notice_reference) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    opportunity_id,
                    None,
                    int(chunk["chunk_index"]),
                    str(chunk.get("document_name") or "World Bank notice"),
                    int(chunk.get("page") or 1),
                    chunk.get("section") or chunk.get("field_name"),
                    str(chunk.get("source_url") or ""),
                    str(chunk["text"]),
                    str(chunk["content_hash"]),
                    chunk.get("embedding_model") or embedding_model,
                    json.dumps(embedding) if embedding is not None else None,
                    now,
                    chunk.get("source_type"),
                    chunk.get("official_source_url") or chunk.get("source_url"),
                    chunk.get("field_name"),
                    chunk.get("notice_reference"),
                ),
            )
        self.conn.commit()
        return len(chunks)

    @_serialized_write
    def set_tender_chunk_embedding(
        self,
        chunk_id: int,
        embedding: list[float],
        embedding_model: str | None,
    ) -> None:
        """Attach an embedding to one stored chunk (idempotent backfill)."""
        self.conn.execute(
            "UPDATE tender_document_chunks SET embedding = ?, "
            "embedding_model = ? WHERE id = ?",
            (json.dumps(embedding), embedding_model, int(chunk_id)),
        )
        self.conn.commit()

    def get_tender_document_chunks(
        self, opportunity_id: int
    ) -> list[dict[str, Any]]:
        """Stored RAG chunks for one tender only, in document order."""
        rows = self.conn.execute(
            "SELECT id, opportunity_id, document_id, chunk_index, "
            "document_name, page, section, source_url, text, content_hash, "
            "embedding_model, embedding, created_at, source_type, "
            "official_source_url, field_name, notice_reference "
            "FROM tender_document_chunks WHERE opportunity_id = ? "
            "ORDER BY CASE WHEN document_id IS NULL THEN 1 ELSE 0 END, "
            "document_id, chunk_index",
            (opportunity_id,),
        ).fetchall()
        chunks: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw = item.get("embedding")
            if isinstance(raw, str) and raw:
                try:
                    item["embedding"] = json.loads(raw)
                except ValueError:
                    item["embedding"] = None
            chunks.append(item)
        return chunks

    @_serialized_write
    def record_discovered_document(
        self,
        opportunity_id: int,
        *,
        url: str,
        label: str | None,
        mime_type: str | None,
        status: str,
        reason: str | None,
        byte_size: int | None,
        content_hash: str | None,
        fetched_at: str,
        extraction_status: str | None,
        extracted_text: str | None,
        page_count: int | None,
        extraction_method: str | None,
        page_texts: str | None,
        storage_path: str | None = None,
        warnings: str | None = None,
        duplicate_of: str | None = None,
        access_status: str | None = None,
    ) -> int:
        """Store one discovered document and its access/extraction state."""
        from analysis.fetch_docs import status_slug

        slug = access_status or status_slug(status)
        stored_path = storage_path
        if stored_path is None:
            existing_path = self.conn.execute(
                "SELECT storage_path FROM opportunity_documents "
                "WHERE opportunity_id = ? AND url = ?",
                (opportunity_id, url),
            ).fetchone()
            if existing_path is not None:
                stored_path = existing_path["storage_path"]
        self.conn.execute(
            "INSERT INTO opportunity_documents (opportunity_id, url, filename, "
            "mime_type, byte_size, fetched_at, content_hash, storage_path, "
            "extracted_text, extracted_at, extraction_method, extraction_status, "
            "page_count, page_texts, discovered_label, access_status, "
            "access_reason, discovered_at, warnings, duplicate_of) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (opportunity_id, url) DO UPDATE SET "
            "filename = COALESCE(excluded.filename, opportunity_documents.filename), "
            "mime_type = COALESCE(excluded.mime_type, opportunity_documents.mime_type), "
            "byte_size = COALESCE(excluded.byte_size, opportunity_documents.byte_size), "
            "fetched_at = COALESCE(excluded.fetched_at, opportunity_documents.fetched_at), "
            "content_hash = COALESCE(excluded.content_hash, opportunity_documents.content_hash), "
            "storage_path = COALESCE(excluded.storage_path, opportunity_documents.storage_path), "
            "extracted_text = COALESCE(excluded.extracted_text, opportunity_documents.extracted_text), "
            "extracted_at = COALESCE(excluded.extracted_at, opportunity_documents.extracted_at), "
            "extraction_method = COALESCE(excluded.extraction_method, opportunity_documents.extraction_method), "
            "extraction_status = COALESCE(excluded.extraction_status, opportunity_documents.extraction_status), "
            "page_count = COALESCE(excluded.page_count, opportunity_documents.page_count), "
            "page_texts = COALESCE(excluded.page_texts, opportunity_documents.page_texts), "
            "discovered_label = COALESCE(excluded.discovered_label, opportunity_documents.discovered_label), "
            "access_status = excluded.access_status, "
            "access_reason = excluded.access_reason, "
            "discovered_at = COALESCE(excluded.discovered_at, opportunity_documents.discovered_at), "
            "warnings = COALESCE(excluded.warnings, opportunity_documents.warnings), "
            "duplicate_of = COALESCE(excluded.duplicate_of, opportunity_documents.duplicate_of)",
            (
                opportunity_id, url, label, mime_type, byte_size, fetched_at,
                content_hash, stored_path, extracted_text,
                utc_now_iso() if extracted_text else None,
                extraction_method, extraction_status, page_count, page_texts,
                label, slug, reason, fetched_at, warnings, duplicate_of,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM opportunity_documents WHERE opportunity_id = ? "
            "AND url = ?",
            (opportunity_id, url),
        ).fetchone()
        return int(row["id"]) if row is not None else 0

    def list_documents_with_page_texts(
        self, limit: int = 0
    ) -> list[dict[str, Any]]:
        """Downloaded documents that carry page-level text (newest first)."""
        sql = (
            "SELECT id, opportunity_id, page_texts FROM opportunity_documents "
            "WHERE page_texts IS NOT NULL AND page_texts <> '' "
            "ORDER BY opportunity_id DESC, id"
        )
        params: tuple[Any, ...] = ()
        if limit and limit > 0:
            sql += " LIMIT ?"
            params = (limit,)
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def replace_extracted_fields(
        self, opportunity_id: int, fields: dict[str, Any]
    ) -> int:
        """Replace the extracted fields of one opportunity.

        ``fields`` maps a field name to an object with ``value``,
        ``page``, ``sentence``, ``method`` and ``confidence``. Existing
        rows for the same field are replaced, so re-running is
        idempotent.
        """
        created_at = utc_now_iso()
        self.conn.execute(
            "DELETE FROM opportunity_field_provenance WHERE opportunity_id = ?",
            (opportunity_id,),
        )
        for name, field in fields.items():
            self.conn.execute(
                "INSERT INTO opportunity_field_provenance "
                "(opportunity_id, field_name, value, page, source_sentence, "
                "method, confidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    opportunity_id,
                    name,
                    field.value,
                    field.page,
                    field.sentence,
                    field.method,
                    field.confidence,
                    created_at,
                ),
            )
        self.conn.commit()
        return len(fields)

    def add_sector_correction(
        self,
        opportunity_id: int,
        *,
        user_id: str,
        new_sector: str,
    ) -> dict[str, Any] | None:
        """Record a user's industry correction and apply it at once.

        The old value is kept in ``sector_corrections`` for the weekly
        labelled-data export; the opportunity itself is marked
        ``sector_source = "user"`` so ``--reclassify-sector`` never
        overwrites it. Returns the updated row, or None for an unknown id.
        """
        row = self.conn.execute(
            "SELECT sector FROM opportunities WHERE id = ?", (opportunity_id,)
        ).fetchone()
        if row is None:
            return None
        old_sector = row["sector"]
        self.conn.execute(
            "INSERT INTO sector_corrections "
            "(opportunity_id, user_id, old_sector, new_sector, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (opportunity_id, user_id, old_sector, new_sector, utc_now_iso()),
        )
        self.conn.execute(
            "UPDATE opportunities SET sector = ?, sector_source = 'user' "
            "WHERE id = ?",
            (new_sector, opportunity_id),
        )
        self.conn.commit()
        return {
            "opportunity_id": opportunity_id,
            "old_sector": old_sector,
            "sector": new_sector,
            "sector_source": "user",
        }

    def list_sector_corrections(self, limit: int = 200) -> list[dict[str, Any]]:
        """Newest industry corrections (labelled data for tuning)."""
        rows = self.conn.execute(
            "SELECT opportunity_id, user_id, old_sector, new_sector, "
            "created_at FROM sector_corrections "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_extracted_fields(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Extracted fields of one opportunity, in a stable order."""
        rows = self.conn.execute(
            "SELECT field_name, value, page, source_sentence, method, "
            "confidence FROM opportunity_field_provenance "
            "WHERE opportunity_id = ? ORDER BY field_name",
            (opportunity_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def clear_failed_document_fetches(self) -> int:
        """Re-queue every attempted-but-failed document; returns count."""
        cursor = self.conn.execute(
            "UPDATE opportunity_documents SET fetched_at = NULL "
            "WHERE fetched_at IS NOT NULL AND storage_path IS NULL"
        )
        self.conn.commit()
        return cursor.rowcount

    # ------------------------------------------------------------------
    # AI analysis + relevance matching (Stage 6)
    # ------------------------------------------------------------------

    def list_opportunities_needing_ai(self, limit: int = 500) -> list[dict[str, Any]]:
        """Opportunity rows with no ``opportunity_ai`` analysis yet."""
        rows = self.conn.execute(
            "SELECT o.id, o.title, o.description, o.organization, "
            "o.published_at, o.deadline, o.procurement_type, o.category, "
            "o.location, o.province "
            "FROM opportunities o LEFT JOIN opportunity_ai ai "
            "ON ai.opportunity_id = o.id "
            "WHERE ai.opportunity_id IS NULL ORDER BY o.id LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def upsert_opportunity_ai(
        self,
        opportunity_id: int,
        *,
        category: str | None,
        subcategory: str | None,
        keywords: str,
        procurement_type: str | None,
        requirements: str,
        date_conflicts: str,
        prompt_version: str,
        created_at: str,
    ) -> None:
        """Insert or replace the analysis of one opportunity."""
        self.conn.execute(
            "INSERT INTO opportunity_ai (opportunity_id, category, subcategory, "
            "keywords, procurement_type, requirements, date_conflicts, "
            "prompt_version, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (opportunity_id) DO UPDATE SET "
            "category = excluded.category, subcategory = excluded.subcategory, "
            "keywords = excluded.keywords, "
            "procurement_type = excluded.procurement_type, "
            "requirements = excluded.requirements, "
            "date_conflicts = excluded.date_conflicts, "
            "prompt_version = excluded.prompt_version, "
            "created_at = excluded.created_at",
            (
                opportunity_id, category, subcategory, keywords,
                procurement_type, requirements, date_conflicts,
                prompt_version, created_at,
            ),
        )
        self.conn.commit()

    def get_opportunity_ai(self, opportunity_id: int) -> dict[str, Any] | None:
        """Return the analysis row for one opportunity, or None."""
        row = self.conn.execute(
            "SELECT * FROM opportunity_ai WHERE opportunity_id = ?",
            (opportunity_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_serialized_write
    def insert_analysis_run(
        self,
        task: str,
        *,
        status: str,
        provider: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        duration_ms: int | None = None,
        tokens: int | None = None,
        error_message: str | None = None,
        user_id: str | None = None,
        opportunity_id: int | None = None,
        created_at: str,
    ) -> int:
        """Journal one analysis/LLM run; returns the new run id."""
        cursor = self.conn.execute(
            "INSERT INTO analysis_runs (task, provider, model, prompt_version, "
            "duration_ms, tokens, status, error_message, user_id, "
            "opportunity_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task, provider, model, prompt_version, duration_ms, tokens, status,
             error_message, user_id, opportunity_id, created_at),
        )
        self.conn.commit()
        return int(cursor.lastrowid)

    def list_analysis_runs(
        self, *, task: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Recent analysis runs, newest first (optionally one task)."""
        if task is None:
            rows = self.conn.execute(
                "SELECT * FROM analysis_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM analysis_runs WHERE task = ? "
                "ORDER BY id DESC LIMIT ?",
                (task, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_user_signals(self, user_id: str) -> dict[str, Any]:
        """Everything the relevance scorer needs about one user."""
        profile_row = self.conn.execute(
            "SELECT * FROM profiles WHERE user_id = ?", (user_id,)
        ).fetchone()
        capabilities = [
            dict(row)
            for row in self.conn.execute(
                "SELECT name, keywords FROM company_capabilities "
                "WHERE user_id = ? ORDER BY name",
                (user_id,),
            ).fetchall()
        ]
        regions = [
            str(row["province"])
            for row in self.conn.execute(
                "SELECT province FROM target_regions WHERE user_id = ? "
                "ORDER BY province",
                (user_id,),
            ).fetchall()
        ]
        categories = [
            str(row["category"])
            for row in self.conn.execute(
                "SELECT category FROM target_categories WHERE user_id = ? "
                "ORDER BY category",
                (user_id,),
            ).fetchall()
        ]
        return {
            "profile": dict(profile_row) if profile_row is not None else None,
            "capabilities": capabilities,
            "regions": regions,
            "categories": categories,
        }

    def upsert_opportunity_match(
        self,
        opportunity_id: int,
        user_id: str,
        *,
        relevance_score: int,
        level: str,
        reasons: str,
        prompt_version: str,
        model: str,
        created_at: str,
        updated_at: str,
    ) -> None:
        """Insert or update one (opportunity, user) match."""
        self.conn.execute(
            "INSERT INTO opportunity_matches (id, opportunity_id, user_id, "
            "relevance_score, level, reasons, prompt_version, model, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (opportunity_id, user_id) DO UPDATE SET "
            "relevance_score = excluded.relevance_score, "
            "level = excluded.level, reasons = excluded.reasons, "
            "prompt_version = excluded.prompt_version, model = excluded.model, "
            "updated_at = excluded.updated_at",
            (
                uuid4().hex, opportunity_id, user_id, relevance_score, level,
                reasons, prompt_version, model, created_at, updated_at,
            ),
        )
        self.conn.commit()

    def list_matches(
        self, user_id: str, *, min_score: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Best matches first for one user."""
        rows = self.conn.execute(
            "SELECT * FROM opportunity_matches "
            "WHERE user_id = ? AND relevance_score >= ? "
            "ORDER BY relevance_score DESC, updated_at DESC LIMIT ?",
            (user_id, min_score, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_opportunities_for_matching(
        self, user_id: str, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Rows with no match yet, or changed since the last match."""
        rows = self.conn.execute(
            "SELECT o.id, o.last_seen_at, m.updated_at AS matched_at "
            "FROM opportunities o "
            "LEFT JOIN opportunity_matches m "
            "ON m.opportunity_id = o.id AND m.user_id = ? "
            "WHERE m.id IS NULL OR m.updated_at < o.last_seen_at "
            "ORDER BY o.id LIMIT ?",
            (user_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # user-facing alerts (Stage 7)
    # ------------------------------------------------------------------

    def list_profiles(self) -> list[dict[str, Any]]:
        """Every profile (user + alert threshold), stable order."""
        rows = self.conn.execute(
            "SELECT user_id, company_name, plan, alert_threshold, exclude_words "
            "FROM profiles ORDER BY user_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def save_profile_preferences(
        self,
        user_id: str,
        *,
        sectors: list[str] | None = None,
        source_ids: list[int] | None = None,
        buyers: list[str] | None = None,
    ) -> dict[str, Any]:
        """Store the user's saved industry/source/buyer filters.

        An empty list means "no preference of this kind" (match all), not
        "match nothing". Alerts read these lists so a saved filter also
        filters notifications.
        """
        import json

        now = utc_now_iso()
        self.conn.execute(
            "INSERT INTO profile_preferences "
            "(user_id, sectors, source_ids, buyers, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET sectors = excluded.sectors, "
            "source_ids = excluded.source_ids, buyers = excluded.buyers, "
            "updated_at = excluded.updated_at",
            (
                user_id,
                json.dumps(sectors or []),
                json.dumps(source_ids or []),
                json.dumps(buyers or []),
                now,
            ),
        )
        self.conn.commit()
        return self.get_profile_preferences(user_id)

    def get_profile_preferences(self, user_id: str) -> dict[str, Any]:
        """Saved filters for one user; empty lists when none are stored."""
        import json

        row = self.conn.execute(
            "SELECT user_id, sectors, source_ids, buyers, updated_at "
            "FROM profile_preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            return {
                "user_id": user_id,
                "sectors": [],
                "source_ids": [],
                "buyers": [],
                "updated_at": None,
            }
        result = dict(row)
        for field in ("sectors", "source_ids", "buyers"):
            try:
                value = json.loads(result.get(field) or "[]")
            except (TypeError, ValueError):
                value = []
            result[field] = value if isinstance(value, list) else []
        return result

    def list_match_alert_candidates(
        self, user_id: str, *, min_score: int, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Matched opportunities with no ``new_match`` alert yet."""
        rows = self.conn.execute(
            "SELECT o.id, o.title, o.description, o.category, "
            "o.organization, o.sector, o.source_id, "
            "m.relevance_score, m.level, m.reasons "
            "FROM opportunity_matches m "
            "JOIN opportunities o ON o.id = m.opportunity_id "
            "WHERE m.user_id = ? AND m.relevance_score >= ? "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM alerts a WHERE a.user_id = ? "
            "  AND a.opportunity_id = o.id AND a.type = 'new_match')"
            "ORDER BY m.relevance_score DESC, o.id LIMIT ?",
            (user_id, min_score, user_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_watchlist_opportunities(
        self, user_id: str, *, min_score: int, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Deadlined opportunities the user watches (matched or saved)."""
        rows = self.conn.execute(
            "SELECT o.id, o.title, o.description, o.category, o.deadline, "
            "o.organization, o.sector, o.source_id "
            "FROM opportunities o "
            "WHERE o.deadline IS NOT NULL "
            "AND ("
            "  EXISTS (SELECT 1 FROM opportunity_matches m "
            "          WHERE m.opportunity_id = o.id AND m.user_id = ? "
            "          AND m.relevance_score >= ?)"
            "  OR EXISTS (SELECT 1 FROM saved_opportunities s "
            "             WHERE s.opportunity_id = o.id AND s.user_id = ?)"
            ") "
            "ORDER BY o.deadline, o.id LIMIT ?",
            (user_id, min_score, user_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_update_alert_candidates(
        self,
        user_id: str,
        *,
        min_score: int,
        alert_type: str,
        field: str | None = None,
        exclude_field: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Watched opportunities with updates and no alert of this type.

        ``alert_type`` selects which alert kind is de-duplicated;
        ``field``/``exclude_field`` narrow which ``opportunity_updates``
        rows count as evidence (e.g. ``field="document_urls"`` for
        corrigenda).
        """
        rows = self.conn.execute(
            "SELECT o.id, o.title, o.description, o.category, "
            "o.organization, o.sector, o.source_id, "
            "MAX(u.detected_at) AS latest_update "
            "FROM opportunities o "
            "JOIN opportunity_updates u ON u.opportunity_id = o.id "
            "WHERE u.field = COALESCE(?, u.field) "
            "AND u.field <> COALESCE(?, '~~none~~') "
            "AND ("
            "  EXISTS (SELECT 1 FROM opportunity_matches m "
            "          WHERE m.opportunity_id = o.id AND m.user_id = ? "
            "          AND m.relevance_score >= ?)"
            "  OR EXISTS (SELECT 1 FROM saved_opportunities s "
            "             WHERE s.opportunity_id = o.id AND s.user_id = ?)"
            ") "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM alerts a WHERE a.user_id = ? "
            "  AND a.opportunity_id = o.id AND a.type = ?) "
            "GROUP BY o.id, o.title, o.description, o.category, "
            "o.organization, o.sector, o.source_id "
            "ORDER BY o.id LIMIT ?",
            (field, exclude_field, user_id, min_score, user_id,
             user_id, alert_type, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def insert_alert(
        self,
        *,
        user_id: str,
        opportunity_id: int,
        type: str,
        title: str,
        body: str | None,
        channel: str = "in_app",
        created_at: str,
    ) -> int:
        """Insert one alert; returns 1 when created, 0 when it exists."""
        cursor = self.conn.execute(
            "INSERT INTO alerts (id, user_id, opportunity_id, type, title, "
            "body, channel, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id, opportunity_id, type) DO NOTHING",
            (uuid4().hex, user_id, opportunity_id, type, title, body,
             channel, created_at),
        )
        self.conn.commit()
        return int(cursor.rowcount)

    def list_alerts(
        self, user_id: str, *, unread_only: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Newest alerts for one user."""
        if unread_only:
            rows = self.conn.execute(
                "SELECT * FROM alerts WHERE user_id = ? AND read_at IS NULL "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM alerts WHERE user_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]


    def count_opportunities(
        self,
        source_id: int | None = None,
        source_ids: list[int] | None = None,
        deadline_before: datetime | None = None,
        deadline_after: Any = NULL_DEADLINE_FILTER,
        location: str | None = None,
        category: str | None = None,
        organization: str | None = None,
        province: str | None = None,
        deadline_from: str | None = None,
        deadline_to: str | None = None,
        primary_only: bool = True,
        procurement_type: str | None = None,
        sector: str | None = None,
        department: str | None = None,
        exclude_expired: datetime | None = None,
        exclude: str | list[str] | None = None,
        status: str | None = None,
        buyer: str | None = None,
    ) -> int:
        """Count opportunities matching the list_opportunities filters.

        Called without arguments this is the plain total row count
        (the pre-Stage-6 behavior and call sites keep working). When
        ``primary_only`` is True (default) duplicates are excluded, so
        the count matches what the list endpoint shows.
        """
        clause, params = self._opportunity_filter_clause(
            source_id=source_id,
            source_ids=source_ids,
            deadline_before=deadline_before,
            deadline_after=deadline_after,
            location=location,
            category=category,
            organization=organization,
            province=province,
            deadline_from=deadline_from,
            deadline_to=deadline_to,
            primary_only=primary_only,
            procurement_type=procurement_type,
            sector=sector,
            department=department,
            exclude_expired=exclude_expired,
            exclude=exclude,
            status=status,
            buyer=buyer,
        )
        row = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM opportunities{clause}", params
        ).fetchone()
        return int(row["n"])

    def prune_expired(self, now: datetime | None = None) -> int:
        """Delete opportunities whose deadline has passed.

        Deadlines are stored as ISO strings (usually with a UTC offset
        from the adapters); naive values are treated as Karachi local
        time (UTC+5) so a date-only deadline counts as the close of that
        local day. Rows without a deadline are kept. Dependent rows are
        removed by ``ON DELETE CASCADE``; callers should rebuild the
        FTS5 index afterwards.
        """
        now = now or datetime.now(timezone.utc)
        expired_ids: list[int] = []
        for row in self.conn.execute(
            "SELECT id, deadline FROM opportunities WHERE deadline IS NOT NULL"
        ):
            deadline = row["deadline"]
            try:
                parsed = datetime.fromisoformat(str(deadline))
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone(timedelta(hours=5)))
            if parsed.astimezone(timezone.utc) <= now:
                expired_ids.append(row["id"])
        for chunk_start in range(0, len(expired_ids), 500):
            chunk = expired_ids[chunk_start : chunk_start + 500]
            placeholders = ",".join("?" for _ in chunk)
            self.conn.execute(
                f"DELETE FROM opportunities WHERE id IN ({placeholders})", chunk
            )
        # Rows without a deadline stay while the source still lists them,
        # but a row not seen for TENDERSCOUT_STALE_NO_DEADLINE_DAYS (30)
        # days is stale and removed too.
        try:
            stale_days = max(
                1, int(os.environ.get("TENDERSCOUT_STALE_NO_DEADLINE_DAYS", "30"))
            )
        except ValueError:
            stale_days = 30
        stale_cutoff = (now - timedelta(days=stale_days)).isoformat()
        stale_rows = self.conn.execute(
            "SELECT id FROM opportunities WHERE deadline IS NULL "
            "AND last_seen_at < ?",
            (stale_cutoff,),
        ).fetchall()
        stale_ids = [int(row["id"]) for row in stale_rows]
        all_ids = expired_ids + stale_ids
        for chunk_start in range(0, len(all_ids), 500):
            chunk = all_ids[chunk_start : chunk_start + 500]
            placeholders = ",".join("?" for _ in chunk)
            self.conn.execute(
                f"DELETE FROM opportunities WHERE id IN ({placeholders})", chunk
            )
        if all_ids:
            self.conn.commit()
            self.repair_duplicate_groups()
        return len(all_ids)

    def repair_duplicate_groups(self) -> int:
        """Fix duplicate-group bookkeeping broken by pruning.

        Deleting an expired row can leave its group without a primary
        (the deduped view then shows nothing for that notice) or with a
        stale ``source_count``. This ungroups groups that fell back to a
        single member, promotes the oldest remaining member of every
        group that lost its primary, and refreshes ``source_count``.

        Returns how many rows were repaired. Safe to run repeatedly.
        """
        repaired = 0

        # 1. A one-member group is not a duplicate group any more.
        cur = self.conn.execute(
            """
            UPDATE opportunities
            SET duplicate_group_id = NULL, is_primary = 1, source_count = 1
            WHERE duplicate_group_id IN (
                SELECT duplicate_group_id FROM opportunities
                WHERE duplicate_group_id IS NOT NULL
                GROUP BY duplicate_group_id HAVING COUNT(*) = 1
            )
            """
        )
        repaired += max(cur.rowcount, 0)

        # 2. A group whose primary was pruned keeps its other members.
        for row in self.conn.execute(
            """
            SELECT duplicate_group_id FROM opportunities
            WHERE duplicate_group_id IS NOT NULL
            GROUP BY duplicate_group_id HAVING SUM(is_primary) = 0
            """
        ).fetchall():
            member = self.conn.execute(
                "SELECT id FROM opportunities WHERE duplicate_group_id = ? "
                "ORDER BY first_seen_at, id LIMIT 1",
                (row["duplicate_group_id"],),
            ).fetchone()
            if member is not None:
                self.conn.execute(
                    "UPDATE opportunities SET is_primary = 1 WHERE id = ?",
                    (member["id"],),
                )
                repaired += 1

        # 3. source_count always reflects the members still present.
        self.conn.execute(
            """
            UPDATE opportunities
            SET source_count = (
                SELECT COUNT(DISTINCT other.source_id) FROM opportunities other
                WHERE other.duplicate_group_id = opportunities.duplicate_group_id
            )
            WHERE duplicate_group_id IS NOT NULL
            """
        )
        self.conn.commit()
        return repaired

    def count_sources(self) -> int:
        """Return the total number of registered sources."""
        row = self.conn.execute("SELECT COUNT(*) AS n FROM sources").fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------
    # read helpers for the API layer (Stage 6)
    # ------------------------------------------------------------------

    def list_opportunities(
        self,
        limit: int = 20,
        offset: int = 0,
        source_id: int | None = None,
        source_ids: list[int] | None = None,
        deadline_before: datetime | None = None,
        deadline_after: Any = NULL_DEADLINE_FILTER,
        location: str | None = None,
        category: str | None = None,
        organization: str | None = None,
        province: str | None = None,
        deadline_from: str | None = None,
        deadline_to: str | None = None,
        primary_only: bool = True,
        procurement_type: str | None = None,
        sector: str | None = None,
        department: str | None = None,
        sort: str = "newest",
        exclude_expired: datetime | None = None,
        exclude: str | list[str] | None = None,
        status: str | None = None,
        buyer: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return a page of opportunities as plain dicts.

        By default only primary rows are returned (``primary_only``) -
        the same notice found on several sources shows once, under the
        source that reported it first. With ``source_id`` set, the group
        representative of that source's duplicated notices is returned
        instead of nothing, so a source that is always the second
        reporter (POF) still lists its tenders. Rows are ordered newest
        first (``sort`` ``"newest"``). ``sort="closing"`` orders by
        earliest deadline (undated rows last, ties newest first).
        ``limit`` is clamped to [0, :data:`_API_RESULT_LIMIT_MAX`] and
        negative ``limit``/``offset`` raise ``ValueError`` (the same
        contract as :meth:`search.SearchIndex.search`).

        Filtering:

        * ``source_id`` restricts to one source,
        * ``location`` keeps rows whose location, organization, title or
          description contains the given text, case-insensitively (a
          loose match - scraped location strings are free text, and some
          sources state the city only in the title),
        * ``category`` / ``province`` / ``sector`` / ``department`` keep
          rows whose stored value matches case-insensitively (exact
          value after lower()),
        * ``procurement_type`` keeps rows whose stored procurement type
          matches case-insensitively (use
          :meth:`list_distinct_procurement_types` for valid values),
        * ``organization`` keeps rows whose organization contains the
          given text, case-insensitively (loose, like ``location``),
        * ``deadline_before`` / ``deadline_after`` keep rows whose
          deadline (an ISO-8601 string, normalized to UTC) is
          strictly inside the window. By default the window's end is
          open (``deadline_after`` defaults to ``NULL_DEADLINE_FILTER``,
          the sentinel meaning "no lower bound"), so tenders without a
          deadline are NOT silently hidden. Pass a real datetime to
          exclude undated rows; pass the ``NO_DEADLINE`` sentinel to
          hide them while keeping an open lower bound,
        * ``deadline_from`` / ``deadline_to`` are the UI-facing
          date-only window (``YYYY-MM-DD``), inclusive on both ends and
          compared against the first ten characters of the stored ISO
          deadline - the deadline's Pakistan-local date. When either
          bound is given, rows without a deadline drop out (the range
          is meaningless for them).
        """
        limit = int(limit)
        offset = int(offset)
        if limit < 0 or offset < 0:
            raise ValueError("limit and offset must be non-negative")
        limit = min(limit, _API_RESULT_LIMIT_MAX)

        clause, params = self._opportunity_filter_clause(
            source_id=source_id,
            source_ids=source_ids,
            deadline_before=deadline_before,
            deadline_after=deadline_after,
            location=location,
            category=category,
            organization=organization,
            province=province,
            deadline_from=deadline_from,
            deadline_to=deadline_to,
            primary_only=primary_only,
            procurement_type=procurement_type,
            sector=sector,
            department=department,
            exclude_expired=exclude_expired,
            exclude=exclude,
            status=status,
            buyer=buyer,
        )
        if sort == "closing":
            # Earliest open deadline first; undated next; already-closed
            # tenders last; ties newest first so recently discovered
            # tenders surface within a day.
            order_by = (
                "CASE WHEN deadline IS NULL THEN 1 "
                "WHEN julianday(deadline) < julianday('now') THEN 2 "
                "ELSE 0 END ASC, deadline ASC, id DESC"
            )
        else:
            # Newest first = first seen most recently (a re-crawled older
            # tender must not jump above a newly arrived one).
            order_by = "first_seen_at DESC, id DESC"
        rows = self.conn.execute(
            f"SELECT * FROM opportunities{clause} "
            f"ORDER BY {order_by} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        result = [dict(row) for row in rows]
        self._attach_document_summaries(result)
        return result

    def _attach_document_summaries(
        self, rows: list[dict[str, Any]], preview: int = 3
    ) -> None:
        """Add ``documents`` (first ``preview`` links) and ``document_count``.

        One extra query for the whole page - ``opportunity_documents`` is
        read for every listed id in a single ``IN (...)`` statement, never
        once per row. Tenders without documents get ``[]`` and ``0``, so
        the API contract is stable even for sources that publish no files.
        The preview list is the oldest documents first, matching the detail
        view's order.
        """
        if not rows:
            return
        ids = [int(row["id"]) for row in rows]
        placeholders = ",".join("?" for _ in ids)
        documents: dict[int, list[dict[str, Any]]] = {}
        counts: dict[int, int] = {}
        for doc in self.conn.execute(
            "SELECT opportunity_id, url, filename FROM opportunity_documents "
            f"WHERE opportunity_id IN ({placeholders}) "
            "ORDER BY opportunity_id, id",
            ids,
        ):
            opportunity_id = int(doc["opportunity_id"])
            counts[opportunity_id] = counts.get(opportunity_id, 0) + 1
            bucket = documents.setdefault(opportunity_id, [])
            if len(bucket) < preview:
                bucket.append(
                    {"url": doc["url"], "filename": doc["filename"]}
                )
        for row in rows:
            opportunity_id = int(row["id"])
            row["documents"] = documents.get(opportunity_id, [])
            row["document_count"] = counts.get(opportunity_id, 0)

    def opportunity_filter_clause(self, **kwargs: Any) -> tuple[str, list[Any]]:
        """Public alias of :meth:`_opportunity_filter_clause`.

        The full-text search layer reuses the browse filters verbatim, so
        a keyword search narrows inside the same province / city /
        category / source / deadline selection as the list and the two
        produce the same totals.
        """
        return self._opportunity_filter_clause(**kwargs)

    def _fts_index_exists(self) -> bool:
        """True when the FTS5 index table is present (exclude terms use it)."""
        cached = getattr(self, "_fts_exists_cache", None)
        if cached is None:
            row = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'search_fts'"
            ).fetchone()
            cached = row is not None
            self._fts_exists_cache = cached
        return bool(cached)

    def _opportunity_filter_clause(
        self,
        source_id: int | None,
        deadline_before: datetime | None,
        deadline_after: Any,
        location: str | None = None,
        category: str | None = None,
        organization: str | None = None,
        province: str | None = None,
        deadline_from: str | None = None,
        deadline_to: str | None = None,
        primary_only: bool = True,
        procurement_type: str | None = None,
        sector: str | None = None,
        department: str | None = None,
        keyword: str | None = None,
        exclude_expired: datetime | None = None,
        source_ids: list[int] | None = None,
        exclude: str | list[str] | None = None,
        status: str | None = None,
        buyer: str | None = None,
        now: datetime | None = None,
    ) -> tuple[str, list[Any]]:
        """Build the WHERE clause shared by list_opportunities and
        count_opportunities so both always filter identically.

        ``location`` matches the stored location column with ``LIKE``
        (ASCII case-insensitive) around the given substring, falling back
        to title/organization/description only for rows without a stored
        location. ``organization`` uses the same ``LIKE`` substring match
        on its own column; both are bounded to keep the pattern honest. ``category``/``province`` are
        facet-style exact matches after ``lower()`` (their facet values
        come from :meth:`list_distinct_categories` /
        :meth:`list_distinct_provinces`, which are already lowercased).
        ``deadline_after`` uses the :data:`NULL_DEADLINE_FILTER` sentinel
        for "no lower bound"; ``None`` hides rows without a deadline.
        ``exclude_expired`` keeps rows without a deadline and rows whose
        deadline is strictly later than the given instant (the default
        "live tenders only" view; it leaves deadline semantics
        untouched and combines with any explicit window).
        """
        where = []
        params: list[Any] = []
        if source_id is not None:
            if primary_only:
                # One row per notice, resolved through the duplicate group:
                # the selected source's own primary rows plus the group
                # representative of notices it shares with another source
                # (POF's notices are reported by the federal portal first).
                where.append(
                    "(is_primary = 1 AND (source_id = ? OR duplicate_group_id IN "
                    "(SELECT duplicate_group_id FROM opportunities "
                    "WHERE source_id = ? AND duplicate_group_id IS NOT NULL)))"
                )
                params.extend([source_id, source_id])
            else:
                where.append("source_id = ?")
                params.append(source_id)
        if source_ids is not None:
            # Government/Corporate split: the API resolves the requested
            # kinds to source ids from the registry. An empty list means
            # "no source matches", never "ignore the filter".
            ids = [int(value) for value in source_ids]
            if ids:
                placeholders = ", ".join("?" for _ in ids)
                where.append(f"source_id IN ({placeholders})")
                params.extend(ids)
            else:
                where.append("0 = 1")
        if deadline_from:
            # Date-only inclusive lower bound on the deadline's local date.
            where.append("deadline IS NOT NULL AND substr(deadline, 1, 10) >= ?")
            params.append(deadline_from)
        if deadline_to:
            where.append("deadline IS NOT NULL AND substr(deadline, 1, 10) <= ?")
            params.append(deadline_to)
        if location:
            # The city filter reads the scraped location column, so picking
            # Lahore can never surface a tender that merely mentions Lahore
            # in its text while its location says Islamabad. Several portals
            # leave the column empty (federal/national sources), and those
            # rows keep matching on the stated text: otherwise their city
            # could never be filtered at all.
            pattern = f"%{location}%"
            where.append(
                "(location LIKE ? OR ((location IS NULL OR trim(location) = '')"
                " AND (organization LIKE ? OR title LIKE ? "
                "OR description LIKE ?)))"
            )
            params.extend([pattern, pattern, pattern, pattern])
        if category:
            where.append("category IS NOT NULL AND lower(category) = ?")
            params.append(category.lower())
        if organization:
            where.append("organization LIKE ?")
            params.append(f"%{organization}%")
        if province:
            where.append("province IS NOT NULL AND lower(province) = ?")
            params.append(province.lower())
        if deadline_before is not None:
            # Deadlines are stored as ISO strings with a UTC offset; the
            # cutoff is normalized to UTC on both sides (naive values are
            # Karachi local time, mirroring prune_expired) so an instant
            # comparison is exact regardless of the stored offset.
            where.append(
                "deadline IS NOT NULL AND datetime("
                "deadline, CASE WHEN instr(deadline, '+') > 0 OR "
                "instr(deadline, 'Z') > 0 THEN '0 hours' ELSE '-5 hours' END"
                ") < datetime(?)"
            )
            params.append(_db_value(deadline_before))
        if deadline_after is not NULL_DEADLINE_FILTER:
            if deadline_after is None:
                # NO_DEADLINE sentinel: hide undated rows, no lower bound.
                where.append("deadline IS NOT NULL")
            else:
                where.append(
                    "(deadline IS NOT NULL AND datetime("
                    "deadline, CASE WHEN instr(deadline, '+') > 0 OR "
                    "instr(deadline, 'Z') > 0 THEN '0 hours' ELSE '-5 hours' END"
                    ") > datetime(?))"
                )
                params.append(_db_value(deadline_after))
        if exclude_expired is not None:
            # Live view: undated rows stay, past deadlines go. Both sides
            # normalized to UTC so a deadline that already passed earlier
            # today (in its own offset) is excluded right away.
            where.append(
                "(deadline IS NULL OR datetime("
                "deadline, CASE WHEN instr(deadline, '+') > 0 OR "
                "instr(deadline, 'Z') > 0 THEN '0 hours' ELSE '-5 hours' END"
                ") > datetime(?))"
            )
            params.append(_db_value(exclude_expired))
        if buyer:
            # Buyer typeahead: substring on the canonical organisation
            # name the collector stores (the raw name is kept in history).
            where.append("organization LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(buyer)}%")
        exclude_terms = parse_exclude(exclude)
        if exclude_terms:
            exclude_where, exclude_params = sqlite_exclude_predicates(
                exclude_terms, fts_available=self._fts_index_exists()
            )
            where.extend(exclude_where)
            params.extend(exclude_params)
        status_where, status_params = sqlite_status_predicates(status, now=now)
        where.extend(status_where)
        params.extend(status_params)
        if primary_only and source_id is None:
            # One listed tender per notice even when the collector
            # found the same notice on several sources (the primary row
            # is the source that saw it first). A source filter is
            # resolved through the duplicate group above instead.
            where.append("is_primary = 1")
        if procurement_type:
            where.append(
                "procurement_type IS NOT NULL AND "
                "lower(procurement_type) = lower(?)"
            )
            params.append(procurement_type)
        if sector:
            where.append(
                "sector IS NOT NULL AND "
                "lower(sector) = lower(?)"
            )
            params.append(sector)
        if department:
            where.append(
                "department IS NOT NULL AND "
                "lower(department) = lower(?)"
            )
            params.append(department)
        if keyword:
            # Keyword scope for the dropdown options: the exact same strict
            # AND condition the search route uses (title, organization,
            # description, extracted documents), so every facet option
            # appears in that keyword's search results.
            strict_sql, strict_params = strict_search_condition(keyword, "o")
            where.append(f"id IN (SELECT o.id FROM opportunities o WHERE {strict_sql})")
            params.extend(strict_params)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        return clause, params

    def list_distinct_locations(self) -> list[str]:
        """Return every distinct non-empty location string, lowercased
        and sorted.

        Fed directly into the API's city facet; values are the scraped
        source text collapsed case-insensitively (``Karachi,
        Pakistan`` and ``karachi, pakistan`` are the same city), so the
        frontend treats them as opaque labels, never parses them.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT lower(location) AS location FROM opportunities "
            "WHERE location IS NOT NULL AND location <> '' "
            "ORDER BY location"
        ).fetchall()
        return [str(row["location"]) for row in rows]

    def list_distinct_categories(self) -> list[str]:
        """Every distinct non-empty category, lowercased and sorted.

        Fed directly into the API's category facet; like the location
        facet the values are opaque scraped labels collapsed
        case-insensitively (never parsed by the frontend).
        """
        rows = self.conn.execute(
            "SELECT DISTINCT lower(category) AS category FROM opportunities "
            "WHERE category IS NOT NULL AND category <> '' "
            "ORDER BY category"
        ).fetchall()
        return [str(row["category"]) for row in rows]

    def list_distinct_provinces(self) -> list[str]:
        """Every distinct non-empty province, lowercased and sorted.

        Province is written by each adapter (``Sindh``, ``Punjab``, ...)
        so the facet is a small controlled vocabulary; the lowercase
        form matches the ``province`` filter's exact comparison.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT lower(province) AS province FROM opportunities "
            "WHERE province IS NOT NULL AND province <> '' "
            "ORDER BY province"
        ).fetchall()
        return [str(row["province"]) for row in rows]

    def list_distinct_sectors(self) -> list[str]:
        """Every distinct non-empty sector, lowercased and sorted.

        Adapters that know a tender's sector (IT & Telecom, Construction,
        ...) write it; the lowercase form matches the sector filter.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT lower(sector) AS sector FROM opportunities "
            "WHERE sector IS NOT NULL AND sector <> '' "
            "ORDER BY sector"
        ).fetchall()
        return [str(row["sector"]) for row in rows]

    def list_distinct_departments(self) -> list[str]:
        """Every distinct non-empty department, lowercased and sorted.

        Adapters that know the procuring department write it; the
        lowercase form matches the department filter.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT lower(department) AS department FROM opportunities "
            "WHERE department IS NOT NULL AND department <> '' "
            "ORDER BY department"
        ).fetchall()
        return [str(row["department"]) for row in rows]

    def iter_taxonomy_rows(self) -> list[dict[str, Any]]:
        """Return the columns needed by the taxonomy backfill.

        A dedicated projection (not ``SELECT *``) keeps the backfill cheap
        on large tables and independent of unrelated schema changes.
        """
        rows = self.conn.execute(
            "SELECT id, title, organization, description, location, province, "
            "sector, secondary_sector, sector_source, department, category "
            "FROM opportunities"
        ).fetchall()
        return [dict(row) for row in rows]

    def set_taxonomy(self, opportunity_id: int, values: dict[str, str]) -> None:
        """Fill taxonomy columns of one stored opportunity.

        Only known column names are accepted; the backfill builds them
        from :mod:`taxonomy`, never from user input.
        """
        allowed = (
            "location",
            "province",
            "sector",
            "secondary_sector",
            "sector_source",
            "sector_confidence",
            "department",
            "category",
        )
        updates = [
            (key, values[key])
            for key in allowed
            if values.get(key) is not None and values.get(key) != ""
        ]
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key, _ in updates)
        params: list[Any] = [value for _, value in updates]
        params.append(opportunity_id)
        self.conn.execute(
            f"UPDATE opportunities SET {assignments} WHERE id = ?", params
        )
        self.conn.commit()

    def list_sources(self) -> list[dict[str, Any]]:
        """Return every source row plus its tender count, last success and
        the latest run's error.

        ``last_error`` is the error of the **most recent** fetch log row,
        so a source that failed once and later recovered reports ``None``
        instead of a stale message.
        """
        rows = self.conn.execute(
            "SELECT s.*, "
            "(SELECT COUNT(*) FROM opportunities o "
            " WHERE o.source_id = s.id) AS opportunity_count, "
            "(SELECT COUNT(*) FROM opportunities o WHERE o.source_id = s.id "
            " AND (o.deadline IS NULL OR datetime(o.deadline, CASE WHEN "
            "instr(o.deadline, '+') > 0 OR instr(o.deadline, 'Z') > 0 "
            "THEN '0 hours' ELSE '-5 hours' END) > datetime('now'))) "
            "AS open_count, "
            "(SELECT COUNT(*) FROM opportunities o WHERE o.source_id = s.id "
            " AND o.deadline IS NOT NULL AND datetime(o.deadline, CASE WHEN "
            "instr(o.deadline, '+') > 0 OR instr(o.deadline, 'Z') > 0 "
            "THEN '0 hours' ELSE '-5 hours' END) <= datetime('now')) "
            "AS expired_count, "
            "(SELECT l.finished_at FROM source_fetch_logs l "
            " WHERE l.source_id = s.id AND l.failed = 0 "
            " ORDER BY l.id DESC LIMIT 1) AS last_success_at, "
            "(SELECT l.found FROM source_fetch_logs l "
            " WHERE l.source_id = s.id ORDER BY l.id DESC LIMIT 1) AS last_found, "
            "(SELECT l.created FROM source_fetch_logs l "
            " WHERE l.source_id = s.id ORDER BY l.id DESC LIMIT 1) AS last_new, "
            "(SELECT l.updated FROM source_fetch_logs l "
            " WHERE l.source_id = s.id ORDER BY l.id DESC LIMIT 1) AS last_updated, "
            "(SELECT l.error_message FROM source_fetch_logs l "
            " WHERE l.source_id = s.id "
            " ORDER BY l.id DESC LIMIT 1) AS last_error "
            "FROM sources s ORDER BY s.id"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_distinct_procurement_types(self) -> list[str]:
        """Every distinct non-empty procurement type, most common first.

        Values are the raw scraped labels (``Works``, ``Tender Notice``,
        ...) so the frontend treats them as opaque facet labels; the
        ``procurement_type`` filter compares case-insensitively.
        """
        rows = self.conn.execute(
            "SELECT procurement_type AS label, COUNT(*) AS n "
            "FROM opportunities "
            "WHERE procurement_type IS NOT NULL AND procurement_type <> '' "
            "GROUP BY lower(procurement_type) "
            "ORDER BY n DESC, label"
        ).fetchall()
        return [str(row["label"]) for row in rows]

    def list_facets(
        self,
        *,
        source_id: int | None = None,
        source_ids: list[int] | None = None,
        location: str | None = None,
        category: str | None = None,
        province: str | None = None,
        sector: str | None = None,
        department: str | None = None,
        procurement_type: str | None = None,
        keyword: str | None = None,
        deadline_from: str | None = None,
        deadline_to: str | None = None,
        primary_only: bool = True,
        exclude_expired: datetime | None = None,
        exclude: str | list[str] | None = None,
        status: str | None = None,
        buyer: str | None = None,
    ) -> dict[str, list[Any]]:
        """Filter options that still have matches under the other filters.

        Each facet is computed with its own filter left out, so the
        dropdown keeps the user's current choice while every other
        dropdown only offers values that can combine with it. This keeps
        multi-filter browsing honest: any option the UI shows leads to at
        least one tender. ``keyword`` narrows every facet to the rows the
        same text matches in :meth:`SearchIndex.search`, so a search's
        dropdowns never offer a value its results do not contain. Values are lowercased (like the other facet
        helpers) except procurement types, which keep their stored label
        and are ordered most common first.
        """
        filters: dict[str, Any] = {
            "source_id": source_id,
            "source_ids": source_ids,
            "location": location,
            "category": category,
            "province": province,
            "sector": sector,
            "department": department,
            "procurement_type": procurement_type,
            "keyword": keyword,
            "deadline_before": None,
            "deadline_after": NULL_DEADLINE_FILTER,
            "deadline_from": deadline_from,
            "deadline_to": deadline_to,
            "primary_only": primary_only,
            "exclude_expired": exclude_expired,
            "exclude": exclude,
            "status": status,
            "buyer": buyer,
        }
        columns = {
            "province": "province",
            "location": "location",
            "category": "category",
            "sector": "sector",
            "department": "department",
            "procurement_type": "procurement_type",
        }
        # Response keys are plural; each value's own filter is left out.
        facet_keys = {
            "province": "provinces",
            "location": "locations",
            "category": "categories",
            "sector": "sectors",
            "department": "departments",
            "procurement_type": "procurement_types",
        }
        facets: dict[str, Any] = {"counts": {}}
        for field, column in columns.items():
            clause, params = self._opportunity_filter_clause(
                **dict(filters, **{field: None})
            )
            not_empty = f"{column} IS NOT NULL AND {column} <> ''"
            where = f"{clause} AND {not_empty}" if clause else f" WHERE {not_empty}"
            rows = self.conn.execute(
                f"SELECT lower({column}) AS value, MIN({column}) AS label, "
                f"COUNT(*) AS n FROM opportunities{where} "
                f"GROUP BY lower({column}) ORDER BY n DESC, value",
                params,
            ).fetchall()
            if field == "procurement_type":
                ordered_labels = [str(row["label"]) for row in rows]
                counts = {
                    str(row["label"]).lower(): int(row["n"]) for row in rows
                }
                facets[facet_keys[field]] = ordered_labels
                facets["counts"][facet_keys[field]] = counts
            else:
                ordered = sorted(rows, key=lambda row: str(row["value"]))
                facets[facet_keys[field]] = [str(row["value"]) for row in ordered]
                facets["counts"][facet_keys[field]] = {
                    str(row["value"]): int(row["n"]) for row in ordered
                }
        clause, params = self._opportunity_filter_clause(
            **dict(filters, source_id=None)
        )
        source_where = (
            f"{clause} AND source_id IS NOT NULL"
            if clause
            else " WHERE source_id IS NOT NULL"
        )
        rows = self.conn.execute(
            f"SELECT source_id, COUNT(*) AS n FROM opportunities{source_where} "
            "GROUP BY source_id ORDER BY source_id",
            params,
        ).fetchall()
        facets["source_ids"] = [
            int(row["source_id"])
            for row in rows
            if row["source_id"] is not None
        ]
        facets["counts"]["source_ids"] = {
            str(int(row["source_id"])): int(row["n"])
            for row in rows
            if row["source_id"] is not None
        }
        return facets

    def list_duplicates(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Sibling rows in the same duplicate group, newest first.

        The opportunity itself is excluded; rows not in a group (or an
        unknown id) answer an empty list. Each row is the light
        projection used by the UI's "also listed on" panel.
        """
        group_row = self.conn.execute(
            "SELECT duplicate_group_id FROM opportunities WHERE id = ?",
            (opportunity_id,),
        ).fetchone()
        if group_row is None or group_row["duplicate_group_id"] is None:
            return []
        rows = self.conn.execute(
            "SELECT id, source_id, source_name, title, organization, "
            "deadline, source_url, is_primary FROM opportunities "
            "WHERE duplicate_group_id = ? AND id <> ? "
            "ORDER BY first_seen_at, id",
            (group_row["duplicate_group_id"], opportunity_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_new_tenders(
        self,
        days: int,
        limit: int = 50,
        *,
        now: datetime | None = None,
        since: datetime | None = None,
        filter_clause: str | None = None,
        filter_params: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Primary rows first seen within the window (or since ``since``).

        "New" means added to the tracker (``first_seen_at``), not the
        source's own publication date, so the feed lists tenders that
        arrived since the user's last visit. Expired rows never appear.
        """
        now = now or datetime.now(timezone.utc)
        cutoff = (
            since.astimezone(timezone.utc).isoformat()
            if since is not None and since.tzinfo is not None
            else (since.isoformat() if since is not None else (now - timedelta(days=days)).isoformat())
        )
        limit = min(max(int(limit), 0), _API_RESULT_LIMIT_MAX)
        extra, extra_params = _append_filter_clause(filter_clause, filter_params)
        rows = self.conn.execute(
            "SELECT * FROM opportunities "
            "WHERE is_primary = 1 AND first_seen_at >= ? AND "
            "(deadline IS NULL OR datetime(deadline, CASE WHEN "
            "instr(deadline, '+') > 0 OR instr(deadline, 'Z') > 0 "
            "THEN '0 hours' ELSE '-5 hours' END) > datetime(?))" + extra +
            " ORDER BY first_seen_at DESC, id DESC LIMIT ?",
            (cutoff, now.isoformat(), *extra_params, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_closing_soon(
        self,
        days: int,
        limit: int = 50,
        *,
        now: datetime | None = None,
        filter_clause: str | None = None,
        filter_params: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Primary rows whose deadline falls within the next ``days`` days.

        Ordered by deadline, soonest first (undated rows are never
        "closing soon"). Rows whose deadline already passed drop out.
        """
        now = now or datetime.now(timezone.utc)
        today = now.isoformat()
        horizon = (now + timedelta(days=days)).isoformat()
        limit = min(max(int(limit), 0), _API_RESULT_LIMIT_MAX)
        extra, extra_params = _append_filter_clause(filter_clause, filter_params)
        rows = self.conn.execute(
            "SELECT * FROM opportunities "
            "WHERE is_primary = 1 AND deadline IS NOT NULL "
            "AND deadline >= ? AND deadline <= ?" + extra +
            " ORDER BY deadline ASC, id DESC LIMIT ?",
            (today, horizon, *extra_params, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # deduplication
    # ------------------------------------------------------------------

    #: Columns dedup needs to score a candidate pair.
    _DEDUP_PROJECTION = (
        "id, source_id, reference_number, title, organization, deadline, "
        "first_seen_at, duplicate_group_id, is_primary, source_count"
    )

    def list_ungrouped_opportunities(self) -> list[dict[str, Any]]:
        """Return dedup-relevant columns for rows not yet in a group.

        Projection only: raw content and document lists stay out of the
        dedup pass (they are irrelevant to matching and expensive).
        """
        rows = self.conn.execute(
            f"SELECT {self._DEDUP_PROJECTION} FROM opportunities "
            "WHERE duplicate_group_id IS NULL ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_opportunities_in_group(self, group_id: str) -> list[dict[str, Any]]:
        """Return every row belonging to a duplicate group, oldest first."""
        rows = self.conn.execute(
            f"SELECT {self._DEDUP_PROJECTION} FROM opportunities "
            "WHERE duplicate_group_id = ? ORDER BY first_seen_at, id",
            (group_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def update_duplicate_state(
        self,
        opportunity_id: int,
        *,
        duplicate_group_id: str | None,
        is_primary: bool,
        source_count: int,
    ) -> None:
        """Write the three dedup columns for one row in a single update."""
        self.conn.execute(
            "UPDATE opportunities SET duplicate_group_id = ?, is_primary = ?, "
            "source_count = ? WHERE id = ?",
            (duplicate_group_id, int(is_primary), source_count, opportunity_id),
        )
        self.conn.commit()

    def enqueue_dedup_review(
        self,
        opportunity_id_a: int,
        opportunity_id_b: int,
        score: float,
        reason: str | None = None,
    ) -> int:
        """Queue one candidate pair for human review; 0 if already queued.

        The caller guarantees ``opportunity_id_a < opportunity_id_b``
        (the table enforces it too); an already-known pair is left
        untouched so repeated scans never duplicate queue rows.
        """
        low, high = sorted((opportunity_id_a, opportunity_id_b))
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO dedup_review_queue "
            "(opportunity_id_a, opportunity_id_b, score, reason, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (low, high, score, reason, utc_now_iso()),
        )
        self.conn.commit()
        return int(cur.rowcount)

    def list_dedup_reviews(self, status: str = "pending") -> list[dict[str, Any]]:
        """Return dedup review rows for one status, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM dedup_review_queue WHERE status = ? "
            "ORDER BY created_at, id",
            (status,),
        ).fetchall()
        return [dict(row) for row in rows]

    def resolve_dedup_review(
        self, queue_id: int, status: str, *, resolved_at: str | None = None
    ) -> None:
        """Mark a review row resolved (``confirmed`` / ``rejected``)."""
        self.conn.execute(
            "UPDATE dedup_review_queue SET status = ?, resolved_at = ? WHERE id = ?",
            (status, resolved_at or utc_now_iso(), queue_id),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # logs
    # ------------------------------------------------------------------

    def log_fetch(
        self,
        source_id: int,
        started_at: str,
        finished_at: str | None = None,
        found: int = 0,
        created: int = 0,
        updated: int = 0,
        failed: int = 0,
        error_message: str | None = None,
    ) -> int:
        """Write one ``source_fetch_logs`` row and return its id."""
        cur = self.conn.execute(
            "INSERT INTO source_fetch_logs "
            "(source_id, started_at, finished_at, found, created, updated, failed, error_message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source_id,
                started_at,
                finished_at,
                found,
                created,
                updated,
                failed,
                error_message,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)


def open_storage(
    db_path: str | Path | None = None,
    *,
    dsn: str | None = None,
) -> "Storage | PostgresStorage":
    """Open the storage backend selected by the environment.

    When ``dsn`` is given, or the ``DATABASE_URL`` environment variable
    is set, the collector writes to Postgres/Supabase through
    :class:`storage_postgres.PostgresStorage`. Otherwise the SQLite
    backend (:class:`Storage`) is used, which remains the default for
    tests, offline runs and small self-hosted installs.

    ``db_path`` is ignored when a DSN is in effect (kept so call sites
    can pass their CLI value unconditionally).
    """
    dsn = dsn or os.environ.get("DATABASE_URL")
    if dsn:
        from storage_postgres import PostgresStorage

        return PostgresStorage(dsn)
    return Storage(db_path or os.environ.get("TENDERSCOUT_DB_PATH", "tenderscout.db"))
