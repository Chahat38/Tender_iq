"""Postgres/Supabase storage backend for the TenderScout collector.

Activated by the ``DATABASE_URL`` environment variable (see
:func:`storage.open_storage`). The class mirrors the collector-facing
behaviour of :class:`storage.Storage` -- same method names, same
"created"/"updated"/"unchanged" upsert contract, same change-detection
rules (shared through :mod:`storage_common`), ``source_url`` written
once and never overwritten -- against Postgres instead of SQLite.

SQLite stays the default for tests and offline runs; this backend is
exercised live by the ``postgres``-marked test suite
(``collector/tests/test_postgres_storage.py``), which needs a real
database URL (a local ``postgres``/``supabase start`` container or a
Supabase project).

Row values are serialised to the same storage form SQLite produces
(datetimes as ISO-8601 strings) so callers cannot tell the backends
apart by inspecting returned dicts.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from filters import (
    normalize_status,
    parse_exclude,
    postgres_exclude_predicates,
)
from models import NormalizedOpportunity
from search import (
    _QUERY_MAX_TOKENS as _PG_QUERY_MAX_TOKENS,
    _TOKEN_RE as _PG_TOKEN_RE,
    SearchResult,
)
from storage_common import (
    DOCUMENT_PROCESSING_STATUSES,
    NULL_DEADLINE_FILTER,
    PROCESSING_STATUSES,
    TRACKED_FIELDS as _TRACKED_FIELDS,
    collect_changes,
    db_value,
    document_kind_for_url,
    filename_from_url,
    interleave_by_source,
    plan_document_sync,
    sync_report,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

#: Queue read multiplier so the per-source interleave can fill the batch
#: from every portal; same value and reasoning as the SQLite backend.
_QUEUE_SOURCE_FANOUT = 50

_INSERT_COLUMNS = (
    "source_id",
    "external_id",
    "reference_number",
    "title",
    "organization",
    "description",
    "source_url",
    "source_name",
    "published_at",
    "deadline",
    "location",
    "province",
    "sector",
    "sector_source",
    "sector_confidence",
    "department",
    "category",
    "procurement_type",
    "content_hash",
    "first_seen_at",
    "last_seen_at",
    "last_verified_at",
    "raw_content",
)

#: Text columns the SQLite FTS5 backend indexes (search.py). The
#: Postgres search fallback matches in exactly these columns so both
#: backends agree on what a query can hit.
_PG_SEARCH_COLUMNS = (
    "title",
    "organization",
    "description",
    "category",
    "location",
    "reference_number",
)

#: Hard cap on results per search() call, mirroring search.py.
_PG_RESULT_LIMIT_MAX = 200


def _pg_append_filter(
    clause: str | None, params: list[Any] | None
) -> tuple[str, list[Any]]:
    """Turn a " WHERE ..." clause into an " AND (...)" suffix (Postgres)."""
    if not clause:
        return "", []
    inner = clause.strip()
    if inner.upper().startswith("WHERE "):
        inner = inner[len("WHERE ") :]
    return f" AND ({inner})", list(params or [])


def _escape_like(text: str) -> str:
    """Escape the ILIKE wildcards a user token could smuggle in."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresStorage:
    """Collector-side persistence on Postgres (psycopg 3).

    One instance owns one connection. Like the SQLite backend, callers
    share a single instance across threads only if they serialise
    access themselves (``check_same_thread`` does not apply here; the
    psycopg connection is not thread-safe for concurrent use).
    """

    def __init__(self, dsn: str | None = None, *, connection: Any = None) -> None:
        """Connect to ``$DATABASE_URL`` (or an explicit ``dsn``).

        ``connection`` injects an existing psycopg connection (tests).
        """
        dsn = dsn or os.environ.get("DATABASE_URL")
        if not dsn:
            raise ValueError(
                "PostgresStorage requires a DSN: pass dsn=... or set DATABASE_URL"
            )
        if connection is not None:
            self.conn = connection
            self._owns_connection = False
        else:
            import psycopg
            from psycopg.rows import dict_row

            self.conn = psycopg.connect(dsn, row_factory=dict_row)
            self._owns_connection = True
        # Timestamps round-trip as UTC so serialised values always carry
        # the same +00:00 offset regardless of the server timezone.
        with self.conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'UTC'")
        self.conn.commit()
        self.dsn = _redact_dsn(dsn)

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close the connection (no-op for injected connections)."""
        if self._owns_connection and not self.conn.closed:
            self.conn.close()

    def __enter__(self) -> "PostgresStorage":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # sources
    # ------------------------------------------------------------------

    def get_or_create_source(
        self, name: str, adapter_type: str, base_url: str | None = None
    ) -> int:
        """Return the id of the named source row, creating it if needed."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM procurement_sources WHERE name = %s", (name,)
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO procurement_sources (name, adapter_type, base_url) "
                    "VALUES (%s, %s, %s) ON CONFLICT (name) DO UPDATE "
                    "SET name = excluded.name RETURNING id",
                    (name, adapter_type, base_url),
                )
                row = cur.fetchone()
            source_id = int(row["id"])
        self.conn.commit()
        return source_id

    def get_source(self, name: str) -> dict[str, Any] | None:
        """Return one source row by name as a dict, or None."""
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM procurement_sources WHERE name = %s", (name,))
            row = cur.fetchone()
        return _serialise(row)

    def list_sources(self) -> list[dict[str, Any]]:
        """Return every source row plus tender counts and latest run health."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT s.*, "
                "(SELECT COUNT(*) FROM opportunities o "
                " WHERE o.source_id = s.id) AS opportunity_count, "
                "(SELECT COUNT(*) FROM opportunities o WHERE o.source_id = s.id "
                " AND (o.deadline IS NULL OR o.deadline > NOW())) AS open_count, "
                "(SELECT COUNT(*) FROM opportunities o WHERE o.source_id = s.id "
                " AND o.deadline IS NOT NULL AND o.deadline <= NOW()) AS expired_count, "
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
                "FROM procurement_sources s ORDER BY s.id"
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    # ------------------------------------------------------------------
    # deduplication
    # ------------------------------------------------------------------

    #: Columns dedup needs to score a candidate pair.
    _DEDUP_PROJECTION = (
        "id, source_id, reference_number, title, organization, deadline, "
        "first_seen_at, duplicate_group_id, is_primary, source_count"
    )

    def list_ungrouped_opportunities(self) -> list[dict[str, Any]]:
        """Return dedup-relevant columns for rows not yet in a group."""
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._DEDUP_PROJECTION} FROM opportunities "
                "WHERE duplicate_group_id IS NULL ORDER BY id"
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def list_opportunities_in_group(self, group_id: str) -> list[dict[str, Any]]:
        """Return every row belonging to a duplicate group, oldest first."""
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._DEDUP_PROJECTION} FROM opportunities "
                "WHERE duplicate_group_id = %s ORDER BY first_seen_at, id",
                (group_id,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def update_duplicate_state(
        self,
        opportunity_id: int,
        *,
        duplicate_group_id: str | None,
        is_primary: bool,
        source_count: int,
    ) -> None:
        """Write the three dedup columns for one row in a single update."""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunities SET duplicate_group_id = %s, "
                "is_primary = %s, source_count = %s WHERE id = %s",
                (duplicate_group_id, bool(is_primary), int(source_count), opportunity_id),
            )
        self.conn.commit()

    def enqueue_dedup_review(
        self,
        opportunity_id_a: int,
        opportunity_id_b: int,
        score: float,
        reason: str | None = None,
    ) -> int:
        """Queue one candidate pair for human review; 0 if already queued."""
        low, high = sorted((opportunity_id_a, opportunity_id_b))
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO dedup_review_queue "
                "(opportunity_id_a, opportunity_id_b, score, reason, status, created_at) "
                "VALUES (%s, %s, %s, %s, 'pending', %s) "
                "ON CONFLICT (opportunity_id_a, opportunity_id_b) DO NOTHING",
                (low, high, score, reason, utc_now_iso()),
            )
            inserted = cur.rowcount
        self.conn.commit()
        return int(inserted or 0)

    def list_dedup_reviews(self, status: str = "pending") -> list[dict[str, Any]]:
        """Return dedup review rows for one status, oldest first."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM dedup_review_queue WHERE status = %s "
                "ORDER BY created_at, id",
                (status,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def resolve_dedup_review(
        self, queue_id: int, status: str, *, resolved_at: str | None = None
    ) -> None:
        """Mark a review row resolved (``confirmed`` / ``rejected``)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE dedup_review_queue SET status = %s, resolved_at = %s "
                "WHERE id = %s",
                (status, resolved_at or utc_now_iso(), queue_id),
            )
        self.conn.commit()

    # ------------------------------------------------------------------
    # sources (registry + runtime health) / operational alerts
    # ------------------------------------------------------------------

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

        Mirrors :meth:`storage.Storage.register_source`: the registry
        owns the compliance columns and overwrites them; runtime health
        columns are never touched.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM procurement_sources WHERE name = %s", (name,)
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO procurement_sources "
                    "(name, adapter_type, base_url, active, terms_checked, "
                    "requires_authentication, crawl_frequency) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (
                        name,
                        adapter_type,
                        base_url,
                        active,
                        terms_checked,
                        requires_authentication,
                        crawl_frequency,
                    ),
                )
                source_id = int(cur.fetchone()["id"])
            else:
                source_id = int(row["id"])
                cur.execute(
                    "UPDATE procurement_sources SET adapter_type = %s, "
                    "base_url = %s, active = %s, terms_checked = %s, "
                    "requires_authentication = %s, crawl_frequency = %s "
                    "WHERE id = %s",
                    (
                        adapter_type,
                        base_url,
                        active,
                        terms_checked,
                        requires_authentication,
                        crawl_frequency,
                        source_id,
                    ),
                )
        self.conn.commit()
        return source_id

    def get_source_by_id(self, source_id: int) -> dict[str, Any] | None:
        """Return one source row by id as a plain dict, or None."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM procurement_sources WHERE id = %s", (source_id,)
            )
            row = cur.fetchone()
        return _serialise(row)

    def set_robots_allowed(self, source_id: int, allowed: bool | None) -> None:
        """Record the latest robots.txt verdict for a source."""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE procurement_sources SET robots_allowed = %s WHERE id = %s",
                (allowed, source_id),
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
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE procurement_sources SET last_status = %s, "
                "last_crawled_at = %s, consecutive_failures = %s WHERE id = %s",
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
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO operational_alerts "
                "(source_id, alert_type, severity, message, "
                "consecutive_failures, channel, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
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
            alert_id = int(cur.fetchone()["id"])
        self.conn.commit()
        return alert_id

    def has_open_operational_alert(self, source_id: int, alert_type: str) -> bool:
        """True when an unacknowledged alert of this type is open."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM operational_alerts WHERE source_id = %s "
                "AND alert_type = %s AND acknowledged_at IS NULL LIMIT 1",
                (source_id, alert_type),
            )
            row = cur.fetchone()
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

        Identical contract to :meth:`storage.Storage.upsert_opportunity`:
        ``"created"`` / ``"unchanged"`` / ``"updated"``, change detection
        via :func:`storage_common.collect_changes`, one
        ``opportunity_updates`` row per changed field, and ``source_url``
        set only on insert.
        """
        now = utc_now_iso()
        new_hash = normalized.content_hash()
        existing = self._select_opportunity(source_id, normalized.external_id)

        if existing is None:
            values = {
                "source_id": source_id,
                "external_id": normalized.external_id,
                "reference_number": normalized.reference_number,
                "title": normalized.title,
                "organization": normalized.organization,
                "description": normalized.description,
                "source_url": normalized.source_url,
                "source_name": normalized.source_name,
                "published_at": db_value(normalized.published_at),
                "deadline": db_value(normalized.deadline),
                "location": normalized.location,
                "province": normalized.province,
                "sector": normalized.sector,
                "sector_source": normalized.sector_source,
                "sector_confidence": normalized.sector_confidence,
                "department": normalized.department,
                "category": normalized.category,
                "procurement_type": normalized.procurement_type,
                "content_hash": new_hash,
                "first_seen_at": now,
                "last_seen_at": now,
                "last_verified_at": now,
                "raw_content": raw_content,
            }
            placeholders = ", ".join(["%s"] * len(_INSERT_COLUMNS))
            columns = ", ".join(_INSERT_COLUMNS)
            with self.conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO opportunities ({columns}) VALUES ({placeholders}) "
                    "ON CONFLICT (source_id, external_id) DO NOTHING "
                    "RETURNING id",
                    [values[c] for c in _INSERT_COLUMNS],
                )
                row = cur.fetchone()
                if row is None:
                    # Lost a race with a concurrent writer: fall through
                    # to the update path with the row the other writer
                    # inserted.
                    self.conn.commit()
                    existing = self._select_opportunity(
                        source_id, normalized.external_id
                    )
                    assert existing is not None
                else:
                    opportunity_id = int(row["id"])
                    self._sync_documents(cur, opportunity_id, normalized.document_urls)
                    self.conn.commit()
                    return "created"

        opportunity_id = int(existing["id"])
        stored_docs = self._document_urls(opportunity_id)
        changes = collect_changes(existing, stored_docs, normalized)
        # Same corrigendum rule as SQLite: only a source-content hash
        # change invalidates stored summaries and returns the row to the
        # processing queue.
        hash_changed = new_hash != str(existing.get("content_hash") or "")

        if not changes:
            with self.conn.cursor() as cur:
                cur.execute(
                    "UPDATE opportunities SET last_seen_at = %s, "
                    "last_verified_at = %s WHERE id = %s",
                    (now, now, opportunity_id),
                )
            self.conn.commit()
            return "unchanged"

        with self.conn.cursor() as cur:
            for field_name, old_value, new_value in changes:
                update_type = (
                    "deadline_change" if field_name == "deadline" else "field_change"
                )
                cur.execute(
                    "INSERT INTO opportunity_updates "
                    "(opportunity_id, field, old_value, new_value, detected_at, "
                    "update_type, is_corrigendum) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        opportunity_id,
                        field_name,
                        old_value,
                        new_value,
                        now,
                        update_type,
                        hash_changed,
                    ),
                )
            column_changes = [c for c in changes if c[0] in _TRACKED_FIELDS]
            set_clauses = [f"{name} = %s" for name, _, _ in column_changes]
            params = [new_value for _, _, new_value in column_changes]
            set_clauses += [
                "content_hash = %s",
                "last_seen_at = %s",
                "last_verified_at = %s",
            ]
            params += [new_hash, now, now]
            if hash_changed:
                set_clauses += [
                    "status = 'pending'",
                    "failure_reason = NULL",
                    "last_updated = %s",
                ]
                params.append(now)
            cur.execute(
                f"UPDATE opportunities SET {', '.join(set_clauses)} WHERE id = %s",
                (*params, opportunity_id),
            )
            self._sync_documents(cur, opportunity_id, normalized.document_urls)
        self.conn.commit()
        return "updated"

    def _select_opportunity(
        self, source_id: int, external_id: str
    ) -> dict[str, Any] | None:
        """Return the serialised row for (source_id, external_id), or None."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunities WHERE source_id = %s AND external_id = %s",
                (source_id, external_id),
            )
            row = cur.fetchone()
        return _serialise(row)

    def _document_urls(self, opportunity_id: int) -> list[str]:
        """Return stored document URLs in insertion order."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT url FROM opportunity_documents WHERE opportunity_id = %s "
                "ORDER BY id",
                (opportunity_id,),
            )
            rows = cur.fetchall()
        return [row["url"] for row in rows]

    def detail_coverage(self, source_id: int) -> dict[str, tuple[bool, bool]]:
        """Return ``external_id -> (has description, has documents)`` (parity)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.external_id, "
                "CASE WHEN o.description IS NOT NULL "
                "AND TRIM(o.description) != '' THEN 1 ELSE 0 END AS has_description, "
                "CASE WHEN COUNT(d.id) > 0 THEN 1 ELSE 0 END AS has_documents "
                "FROM opportunities o "
                "LEFT JOIN opportunity_documents d ON d.opportunity_id = o.id "
                "WHERE o.source_id = %s GROUP BY o.id",
                (source_id,),
            )
            rows = cur.fetchall()
        return {
            str(row["external_id"]): (
                bool(row["has_description"]),
                bool(row["has_documents"]),
            )
            for row in rows
        }

    def _sync_documents(
        self, cur: Any, opportunity_id: int, urls: list[str]
    ) -> dict[str, Any]:
        """Reconcile the stored document list with the latest collection.

        Same rules as the SQLite backend (shared planner in
        :func:`storage_common.plan_document_sync`): a row whose
        normalized URL is still listed is left untouched (download
        hash, storage path, fetched_at and extracted text survive), new
        URLs are inserted, and only rows whose URL disappeared are
        deleted. An empty list deletes nothing; disk files are never
        touched. Returns ``{"added", "kept", "removed"}``.
        """
        cur.execute(
            "SELECT id, url FROM opportunity_documents WHERE opportunity_id = %s "
            "ORDER BY id",
            (opportunity_id,),
        )
        rows = cur.fetchall()
        plan = plan_document_sync(((int(row["id"]), str(row["url"])) for row in rows), urls)
        for document_id in plan["delete"]:
            cur.execute("DELETE FROM opportunity_documents WHERE id = %s", (document_id,))
        for url in plan["insert"]:
            cur.execute(
                "INSERT INTO opportunity_documents "
                "(opportunity_id, url, filename, kind) VALUES (%s, %s, %s, %s)",
                (
                    opportunity_id,
                    url,
                    filename_from_url(url),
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

    # ------------------------------------------------------------------
    # read helpers (parity with the SQLite backend)
    # ------------------------------------------------------------------

    def get_opportunity(self, opportunity_id: int) -> dict[str, Any] | None:
        """Return one opportunity row as a dict, or None."""
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM opportunities WHERE id = %s", (opportunity_id,))
            row = cur.fetchone()
        return _serialise(row)

    def requeue_missing_document_files(self, exists: Any) -> int:
        """Clear storage paths whose file is gone, so they queue again."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT id, storage_path FROM opportunity_documents "
                "WHERE storage_path IS NOT NULL"
            )
            rows = cur.fetchall()
            missing = [
                int(row["id"])
                for row in rows
                if not exists(str(row["storage_path"]))
            ]
            for document_id in missing:
                cur.execute(
                    "UPDATE opportunity_documents SET storage_path = NULL, "
                    "fetched_at = NULL, extraction_status = NULL "
                    "WHERE id = %s",
                    (document_id,),
                )
        if missing:
            self.conn.commit()
        return len(missing)

    def get_document(self, document_id: int) -> dict[str, Any] | None:
        """One document row by id, or None."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunity_documents WHERE id = %s",
                (document_id,),
            )
            row = cur.fetchone()
        return _serialise(row) if row is not None else None

    def get_documents(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Return the documents attached to an opportunity."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunity_documents WHERE opportunity_id = %s "
                "ORDER BY id",
                (opportunity_id,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def get_updates(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Return the update history of an opportunity, oldest first."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunity_updates WHERE opportunity_id = %s "
                "ORDER BY id",
                (opportunity_id,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def get_opportunity_detail_fields(
        self, opportunity_id: int
    ) -> list[dict[str, Any]]:
        """Details last read from this tender's source page."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT label, value, source_url, fetched_at "
                "FROM opportunity_detail_fields WHERE opportunity_id = %s "
                "ORDER BY id",
                (opportunity_id,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def replace_opportunity_detail_fields(
        self, opportunity_id: int, fields: list[dict[str, Any]]
    ) -> int:
        """Replace the detail table of one tender (idempotent)."""
        now = utc_now_iso()
        seen: set[str] = set()
        with self.conn.cursor() as cur:
            cur.execute(
                "DELETE FROM opportunity_detail_fields "
                "WHERE opportunity_id = %s",
                (opportunity_id,),
            )
            for row in fields:
                label = str(row.get("label") or "").strip()
                value = str(row.get("value") or "").strip()
                if not label or not value or label in seen:
                    continue
                seen.add(label)
                cur.execute(
                    "INSERT INTO opportunity_detail_fields "
                    "(opportunity_id, label, value, source_url, fetched_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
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

    def apply_opportunity_detail_updates(
        self,
        opportunity_id: int,
        changes: dict[str, tuple[Any, Any]],
        *,
        update_type: str = "detail_refresh",
        detected_at: str | None = None,
    ) -> list[dict[str, Any]]:
        """Write selected column changes and one history row per change."""
        allowed = set(_TRACKED_FIELDS)
        filtered = {k: v for k, v in changes.items() if k in allowed}
        if not filtered:
            return []
        now = detected_at or utc_now_iso()
        written: list[dict[str, Any]] = []
        with self.conn.cursor() as cur:
            for column, (old, new) in filtered.items():
                cur.execute(
                    f"UPDATE opportunities SET {column} = %s WHERE id = %s",
                    (new, opportunity_id),
                )
                cur.execute(
                    "INSERT INTO opportunity_updates "
                    "(opportunity_id, field, old_value, new_value, detected_at, "
                    "update_type, is_corrigendum) "
                    "VALUES (%s, %s, %s, %s, %s, %s, false)",
                    (opportunity_id, column, old, new, now, update_type),
                )
                written.append({"field": column, "old": old, "new": new})
            cur.execute(
                "UPDATE opportunities SET last_updated = %s WHERE id = %s",
                (now, opportunity_id),
            )
        self.conn.commit()
        return written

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
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO opportunity_fetch_runs (id, opportunity_id, status, "
                "page_url, page_text, candidates, results, details, "
                "error_message, created_at, updated_at, finished_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, '{}', %s, NULL, %s, %s, NULL)",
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
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunity_fetch_runs WHERE id = %s", (run_id,)
            )
            row = cur.fetchone()
        return _serialise(row) if row is not None else None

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
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunity_fetch_runs SET status = %s, candidates = %s, "
                "results = %s, details = %s, error_message = %s, "
                "updated_at = %s, finished_at = %s WHERE id = %s",
                (
                    status if status is not None else row.get("status"),
                    json.dumps(candidates)
                    if candidates is not None
                    else row.get("candidates"),
                    json.dumps(results)
                    if results is not None
                    else row.get("results"),
                    json.dumps(details)
                    if details is not None
                    else row.get("details"),
                    error_message
                    if error_message is not None
                    else row.get("error_message"),
                    now,
                    finished_at
                    if finished_at is not None
                    else row.get("finished_at"),
                    run_id,
                ),
            )
        self.conn.commit()

    def latest_completed_fetch_run(
        self, opportunity_id: int
    ) -> dict[str, Any] | None:
        """Most recent finished fetch run for one tender, or None."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunity_fetch_runs WHERE opportunity_id = %s "
                "AND status = 'complete' ORDER BY finished_at DESC LIMIT 1",
                (opportunity_id,),
            )
            row = cur.fetchone()
        return _serialise(row) if row is not None else None

    def count_active_fetch_runs(self, *, stale_before: str) -> int:
        """Fresh runs still marked running (concurrency limit)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM opportunity_fetch_runs "
                "WHERE status = 'running' AND updated_at >= %s",
                (stale_before,),
            )
            row = cur.fetchone()
        return int(row["n"]) if row is not None else 0

    # ------------------------------------------------------------------
    # processing lifecycle queue (parity with the SQLite backend)
    # ------------------------------------------------------------------

    def list_tenders_for_processing(
        self,
        limit: int = 0,
        *,
        statuses: tuple[str, ...] = ("pending",),
        source_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return tenders the worker should process next (priority first)."""
        if not statuses:
            return []
        unknown = set(statuses) - set(PROCESSING_STATUSES)
        if unknown:
            raise ValueError(f"unknown processing status: {sorted(unknown)}")
        placeholders = ", ".join(["%s"] * len(statuses))
        sql = (
            "SELECT o.id, o.external_id, o.title, o.source_id, "
            "s.name AS source_name, o.status, o.priority, o.last_updated, "
            "o.source_url, o.content_hash FROM opportunities o "
            "JOIN procurement_sources s ON s.id = o.source_id "
            f"WHERE o.status IN ({placeholders})"
        )
        params: list[Any] = list(statuses)
        if source_name:
            sql += " AND s.name = %s"
            params.append(source_name)
        sql += (
            " ORDER BY o.priority DESC, "
            "COALESCE(o.last_updated, o.first_seen_at) ASC, o.id ASC"
        )
        if limit and limit > 0:
            sql += " LIMIT %s"
            params.append(limit)
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [_serialise(row) or {} for row in rows]

    def claim_tender_processing(
        self, opportunity_id: int, *, stale_before: str
    ) -> bool:
        """Atomically claim one tender; a fresh claim by another worker wins."""
        now = utc_now_iso()
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunities SET status = 'scraping', "
                "last_updated = %s, failure_reason = NULL "
                "WHERE id = %s AND (status = 'pending' OR "
                "(status = 'scraping' AND last_updated IS NOT NULL "
                "AND last_updated < %s))",
                (now, opportunity_id, stale_before),
            )
            claimed = cur.rowcount > 0
        if claimed:
            self.conn.commit()
        return claimed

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
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunities SET status = %s, last_updated = %s, "
                "failure_reason = %s WHERE id = %s",
                (
                    status,
                    last_updated or utc_now_iso(),
                    failure_reason if status == "failed" else None,
                    opportunity_id,
                ),
            )
        self.conn.commit()

    def prioritize_tender(
        self, opportunity_id: int, *, priority: int | None = None
    ) -> int:
        """Put a tender at the front of the queue (Postgres)."""
        with self.conn.cursor() as cur:
            if priority is None:
                cur.execute(
                    "SELECT COALESCE(MAX(priority), 0) + 1 AS next "
                    "FROM opportunities"
                )
                priority = int(cur.fetchone()["next"])
            cur.execute(
                "UPDATE opportunities SET priority = %s, "
                "status = CASE WHEN status IN ('parsed', 'embedded') "
                "THEN 'pending' ELSE status END, "
                "failure_reason = NULL, last_updated = %s WHERE id = %s",
                (priority, utc_now_iso(), opportunity_id),
            )
            updated = cur.rowcount
        self.conn.commit()
        if not updated:
            raise KeyError(opportunity_id)
        return priority

    def processing_queue_counts(self) -> dict[str, int]:
        """Counts per lifecycle status for the future admin endpoint."""
        counts = {status: 0 for status in PROCESSING_STATUSES}
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT status, COUNT(*) AS n FROM opportunities GROUP BY status"
            )
            for row in cur.fetchall():
                status = str(row["status"] or "pending")
                counts[status] = counts.get(status, 0) + int(row["n"])
        return counts

    def requeue_failed_tenders(self, limit: int = 0) -> int:
        """Move failed tenders back to pending (Postgres)."""
        sql = (
            "UPDATE opportunities SET status = 'pending', "
            "failure_reason = NULL, last_updated = %s WHERE status = 'failed'"
        )
        params: list[Any] = [utc_now_iso()]
        if limit and limit > 0:
            sql += (
                " AND id IN (SELECT id FROM opportunities WHERE status = 'failed' "
                "ORDER BY priority DESC, COALESCE(last_updated, first_seen_at) ASC "
                "LIMIT %s)"
            )
            params.append(limit)
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            changed = cur.rowcount
        self.conn.commit()
        return int(changed)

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
        """Record one document's processing result (Postgres)."""
        if status not in DOCUMENT_PROCESSING_STATUSES:
            raise ValueError(f"unknown document status: {status}")
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunity_documents SET processing_status = %s, "
                "processing_reason = %s, document_summary = %s, "
                "extracted_content_hash = %s, "
                "extracted_at = COALESCE(%s, extracted_at) WHERE id = %s",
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
    # document pipeline (Stage 5)
    # ------------------------------------------------------------------

    def list_documents_needing_fetch(
        self, limit: int = 0, source_name: str | None = None
    ) -> list[dict[str, Any]]:
        """Return document rows never fetched (or never attempted).

        Round-robin per source (one document from each portal in turn,
        newest tender first inside a source), matching the SQLite
        backend. ``limit=0`` means every queued document (interleaved);
        ``source_name`` restricts the queue to one portal.
        """
        sql = (
            "SELECT d.id, d.opportunity_id, d.url, d.filename, "
            "s.name AS source_name FROM opportunity_documents d "
            "JOIN opportunities o ON o.id = d.opportunity_id "
            "JOIN procurement_sources s ON s.id = o.source_id "
            "WHERE d.storage_path IS NULL AND d.fetched_at IS NULL"
        )
        params: list[Any] = []
        if source_name:
            sql += " AND s.name = %s"
            params.append(source_name)
        sql += " ORDER BY d.opportunity_id DESC, d.id"
        if limit and limit > 0:
            sql += " LIMIT %s"
            params.append(limit * _QUEUE_SOURCE_FANOUT)
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return interleave_by_source(
            (_serialise(row) for row in rows),
            limit=limit,
            source_order=self._queue_source_order(source_name),
        )

    def _queue_source_order(self, source_name: str | None) -> list[str]:
        """Source names in collection order (``sources.id``) for the queue."""
        if source_name:
            return [source_name]
        with self.conn.cursor() as cur:
            cur.execute("SELECT name FROM procurement_sources ORDER BY id")
            rows = cur.fetchall()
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
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunity_documents SET content_hash = %s, "
                "storage_path = %s, mime_type = %s, byte_size = %s, "
                "fetched_at = %s WHERE id = %s",
                (content_hash, storage_path, mime_type, byte_size, fetched_at, document_id),
            )
        self.conn.commit()

    def mark_document_failed(self, document_id: int, *, fetched_at: str) -> None:
        """Mark one fetch attempt as done-but-empty (no stored content)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunity_documents SET fetched_at = %s "
                "WHERE id = %s AND storage_path IS NULL",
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
        """Store extracted text and per-page read method."""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunity_documents SET extracted_text = %s, "
                "extracted_at = %s, extraction_method = %s, "
                "extraction_status = %s, page_count = %s, ocr_pages = %s, "
                "ocr_confidence = %s, page_texts = %s WHERE id = %s",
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
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunity_documents SET extraction_status = %s, "
                "extracted_at = %s WHERE id = %s",
                (status, extracted_at, document_id),
            )
        self.conn.commit()

    # ------------------------------------------------------------------
    # on-demand tender analysis (Phase A, parity with SQLite)
    # ------------------------------------------------------------------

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
        """Insert or update the analysis row for one tender (Postgres)."""
        now = created_at or utc_now_iso()
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tender_analyses (opportunity_id, status, stage, "
                "fingerprint, result, sources, provider, model, error_message, "
                "research_session_id, research_expires_at, research_progress, "
                "created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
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
        """The analysis row for one tender, or None (Postgres)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM tender_analyses WHERE opportunity_id = %s",
                (opportunity_id,),
            )
            row = cur.fetchone()
        return _serialise(row) if row is not None else None

    def claim_tender_analysis(
        self, opportunity_id: int, *, stale_before: str
    ) -> bool:
        """Atomically claim one tender's analysis job (Postgres)."""
        now = utc_now_iso()
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE tender_analyses SET status = 'running', "
                "stage = 'discovering', error_message = NULL, updated_at = %s "
                "WHERE opportunity_id = %s AND "
                "(status <> 'running' OR updated_at IS NULL OR updated_at < %s)",
                (now, opportunity_id, stale_before),
            )
            claimed = cur.rowcount > 0
            if not claimed:
                cur.execute(
                    "INSERT INTO tender_analyses "
                    "(opportunity_id, status, stage, error_message, created_at, "
                    "updated_at) VALUES (%s, 'running', 'discovering', NULL, "
                    "%s, %s) ON CONFLICT (opportunity_id) DO NOTHING",
                    (opportunity_id, now, now),
                )
                claimed = cur.rowcount > 0
        self.conn.commit()
        return claimed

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
        """Append one chat turn; returns its id (Postgres)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tender_chat_messages (opportunity_id, role, "
                "message, citations, created_at, user_id) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (opportunity_id, role, message, citations, created_at, user_id),
            )
            row = cur.fetchone()
        self.conn.commit()
        return int(row["id"]) if row is not None else 0

    def list_tender_chat_messages(
        self,
        opportunity_id: int,
        *,
        limit: int = 20,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Recent chat turns for one tender, oldest first (Postgres)."""
        with self.conn.cursor() as cur:
            if user_id is not None:
                cur.execute(
                    "SELECT id, role, message, citations, created_at FROM "
                    "tender_chat_messages WHERE opportunity_id = %s "
                    "AND user_id = %s ORDER BY id DESC LIMIT %s",
                    (opportunity_id, user_id, limit),
                )
            else:
                cur.execute(
                    "SELECT id, role, message, citations, created_at FROM "
                    "tender_chat_messages WHERE opportunity_id = %s "
                    "ORDER BY id DESC LIMIT %s",
                    (opportunity_id, limit),
                )
            rows = cur.fetchall()
        return [_serialise(row) for row in reversed(rows)]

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
        """Replace all stored RAG chunks for one document (Postgres)."""
        now = created_at or utc_now_iso()
        with self.conn.cursor() as cur:
            cur.execute(
                "DELETE FROM tender_document_chunks "
                "WHERE opportunity_id = %s AND document_id = %s",
                (opportunity_id, document_id),
            )
            for chunk in chunks:
                embedding = chunk.get("embedding")
                cur.execute(
                    "INSERT INTO tender_document_chunks "
                    "(opportunity_id, document_id, chunk_index, "
                    "document_name, page, section, source_url, text, "
                    "content_hash, embedding_model, embedding, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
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
                        json.dumps(embedding)
                        if embedding is not None
                        else None,
                        now,
                    ),
                )
        self.conn.commit()

    def replace_tender_notice_chunks(
        self,
        opportunity_id: int,
        *,
        chunks: list[dict[str, Any]],
        embedding_model: str | None = None,
        created_at: str | None = None,
    ) -> int:
        """Replace all web/API notice chunks for one tender (Postgres)."""
        now = created_at or utc_now_iso()
        with self.conn.cursor() as cur:
            cur.execute(
                "DELETE FROM tender_document_chunks "
                "WHERE opportunity_id = %s AND source_type IS NOT NULL",
                (opportunity_id,),
            )
            for chunk in chunks:
                embedding = chunk.get("embedding")
                cur.execute(
                    "INSERT INTO tender_document_chunks "
                    "(opportunity_id, document_id, chunk_index, "
                    "document_name, page, section, source_url, text, "
                    "content_hash, embedding_model, embedding, created_at, "
                    "source_type, official_source_url, field_name, "
                    "notice_reference) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                    "%s, %s, %s, %s, %s)",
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
                        json.dumps(embedding)
                        if embedding is not None
                        else None,
                        now,
                        chunk.get("source_type"),
                        chunk.get("official_source_url")
                        or chunk.get("source_url"),
                        chunk.get("field_name"),
                        chunk.get("notice_reference"),
                    ),
                )
        self.conn.commit()
        return len(chunks)

    def set_tender_chunk_embedding(
        self,
        chunk_id: int,
        embedding: list[float],
        embedding_model: str | None,
    ) -> None:
        """Attach an embedding to one stored chunk (idempotent backfill)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE tender_document_chunks SET embedding = %s, "
                "embedding_model = %s WHERE id = %s",
                (json.dumps(embedding), embedding_model, int(chunk_id)),
            )
        self.conn.commit()

    def get_tender_document_chunks(
        self, opportunity_id: int
    ) -> list[dict[str, Any]]:
        """Stored RAG chunks for one tender only (Postgres)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT id, opportunity_id, document_id, chunk_index, "
                "document_name, page, section, source_url, text, content_hash, "
                "embedding_model, embedding, created_at, source_type, "
                "official_source_url, field_name, notice_reference "
                "FROM tender_document_chunks WHERE opportunity_id = %s "
                "ORDER BY (document_id IS NULL), document_id, chunk_index",
                (opportunity_id,),
            )
            rows = cur.fetchall()
        chunks: list[dict[str, Any]] = []
        for row in rows:
            item = _serialise(row)
            raw = item.get("embedding")
            if isinstance(raw, str) and raw:
                try:
                    item["embedding"] = json.loads(raw)
                except ValueError:
                    item["embedding"] = None
            chunks.append(item)
        return chunks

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
        """Store one discovered document and its access state (Postgres)."""
        from analysis.fetch_docs import status_slug

        slug = access_status or status_slug(status)
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO opportunity_documents (opportunity_id, url, "
                "filename, mime_type, byte_size, fetched_at, content_hash, "
                "storage_path, extracted_text, extracted_at, extraction_method, "
                "extraction_status, page_count, page_texts, discovered_label, "
                "access_status, access_reason, discovered_at, warnings, "
                "duplicate_of) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s, %s, %s, %s) "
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
                "duplicate_of = COALESCE(excluded.duplicate_of, opportunity_documents.duplicate_of) "
                "RETURNING id",
                (
                    opportunity_id, url, label, mime_type, byte_size, fetched_at,
                    content_hash, storage_path, extracted_text,
                    utc_now_iso() if extracted_text else None,
                    extraction_method, extraction_status, page_count, page_texts,
                    label, slug, reason, fetched_at, warnings, duplicate_of,
                ),
            )
            row = cur.fetchone()
        self.conn.commit()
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
            sql += " LIMIT %s"
            params = (limit,)
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def replace_extracted_fields(
        self, opportunity_id: int, fields: dict[str, Any]
    ) -> int:
        """Replace the extracted fields of one opportunity (Postgres)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "DELETE FROM opportunity_field_provenance "
                "WHERE opportunity_id = %s",
                (opportunity_id,),
            )
            for name, field in fields.items():
                cur.execute(
                    "INSERT INTO opportunity_field_provenance "
                    "(opportunity_id, field_name, value, page, "
                    "source_sentence, method, confidence) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        opportunity_id,
                        name,
                        field.value,
                        field.page,
                        field.sentence,
                        field.method,
                        field.confidence,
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
        """Record a user's industry correction and apply it at once."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT sector FROM opportunities WHERE id = %s",
                (opportunity_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            old_sector = row["sector"]
            cur.execute(
                "INSERT INTO sector_corrections "
                "(opportunity_id, user_id, old_sector, new_sector) "
                "VALUES (%s, %s, %s, %s)",
                (opportunity_id, user_id, old_sector, new_sector),
            )
            cur.execute(
                "UPDATE opportunities SET sector = %s, sector_source = 'user' "
                "WHERE id = %s",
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
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT opportunity_id, user_id, old_sector, new_sector, "
                "created_at FROM sector_corrections "
                "ORDER BY created_at DESC, id DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def get_extracted_fields(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Extracted fields of one opportunity, in a stable order."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT field_name, value, page, source_sentence, method, "
                "confidence FROM opportunity_field_provenance "
                "WHERE opportunity_id = %s ORDER BY field_name",
                (opportunity_id,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def clear_failed_document_fetches(self) -> int:
        """Re-queue every attempted-but-failed document; returns count."""
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE opportunity_documents SET fetched_at = NULL "
                "WHERE fetched_at IS NOT NULL AND storage_path IS NULL"
            )
            count = cur.rowcount
        self.conn.commit()
        return int(count)

    # ------------------------------------------------------------------
    # AI analysis + relevance matching (Stage 6)
    # ------------------------------------------------------------------

    def list_opportunities_needing_ai(self, limit: int = 500) -> list[dict[str, Any]]:
        """Opportunity rows with no ``opportunity_ai`` analysis yet."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.title, o.description, o.organization, "
                "o.published_at, o.deadline, o.procurement_type, o.category, "
                "o.location, o.province "
                "FROM opportunities o LEFT JOIN opportunity_ai ai "
                "ON ai.opportunity_id = o.id "
                "WHERE ai.opportunity_id IS NULL ORDER BY o.id LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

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
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO opportunity_ai (opportunity_id, category, "
                "subcategory, keywords, procurement_type, requirements, "
                "date_conflicts, prompt_version, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (opportunity_id) DO UPDATE SET "
                "category = excluded.category, "
                "subcategory = excluded.subcategory, "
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
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunity_ai WHERE opportunity_id = %s",
                (opportunity_id,),
            )
            row = cur.fetchone()
        return _serialise(row) if row is not None else None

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
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO analysis_runs (task, provider, model, "
                "prompt_version, duration_ms, tokens, status, error_message, "
                "user_id, opportunity_id, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id",
                (task, provider, model, prompt_version, duration_ms, tokens,
                 status, error_message, user_id, opportunity_id, created_at),
            )
            run_id = cur.fetchone()["id"]
        self.conn.commit()
        return int(run_id)

    def list_analysis_runs(
        self, *, task: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Recent analysis runs, newest first (optionally one task)."""
        with self.conn.cursor() as cur:
            if task is None:
                cur.execute(
                    "SELECT * FROM analysis_runs ORDER BY id DESC LIMIT %s",
                    (limit,),
                )
            else:
                cur.execute(
                    "SELECT * FROM analysis_runs WHERE task = %s "
                    "ORDER BY id DESC LIMIT %s",
                    (task, limit),
                )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def get_user_signals(self, user_id: str) -> dict[str, Any]:
        """Everything the relevance scorer needs about one user."""
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM profiles WHERE user_id = %s", (user_id,))
            profile_row = cur.fetchone()
            cur.execute(
                "SELECT name, keywords FROM company_capabilities "
                "WHERE user_id = %s ORDER BY name",
                (user_id,),
            )
            capabilities = [dict(row) for row in cur.fetchall()]
            cur.execute(
                "SELECT province FROM target_regions WHERE user_id = %s "
                "ORDER BY province",
                (user_id,),
            )
            regions = [str(row["province"]) for row in cur.fetchall()]
            cur.execute(
                "SELECT category FROM target_categories WHERE user_id = %s "
                "ORDER BY category",
                (user_id,),
            )
            categories = [str(row["category"]) for row in cur.fetchall()]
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
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO opportunity_matches (id, opportunity_id, user_id, "
                "relevance_score, level, reasons, prompt_version, model, "
                "created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (opportunity_id, user_id) DO UPDATE SET "
                "relevance_score = excluded.relevance_score, "
                "level = excluded.level, reasons = excluded.reasons, "
                "prompt_version = excluded.prompt_version, "
                "model = excluded.model, updated_at = excluded.updated_at",
                (
                    uuid4().hex, opportunity_id, user_id, relevance_score,
                    level, reasons, prompt_version, model, created_at,
                    updated_at,
                ),
            )
        self.conn.commit()

    def list_matches(
        self, user_id: str, *, min_score: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Best matches first for one user."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM opportunity_matches "
                "WHERE user_id = %s AND relevance_score >= %s "
                "ORDER BY relevance_score DESC, updated_at DESC LIMIT %s",
                (user_id, min_score, limit),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def list_opportunities_for_matching(
        self, user_id: str, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Rows with no match yet, or changed since the last match."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.last_seen_at, m.updated_at AS matched_at "
                "FROM opportunities o "
                "LEFT JOIN opportunity_matches m "
                "ON m.opportunity_id = o.id AND m.user_id = %s "
                "WHERE m.id IS NULL OR m.updated_at < o.last_seen_at "
                "ORDER BY o.id LIMIT %s",
                (user_id, limit),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    # ------------------------------------------------------------------
    # user-facing alerts (Stage 7)
    # ------------------------------------------------------------------

    def list_profiles(self) -> list[dict[str, Any]]:
        """Every profile (user + alert threshold), stable order."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, company_name, plan, alert_threshold, "
                "exclude_words FROM profiles ORDER BY user_id"
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def save_profile_preferences(
        self,
        user_id: str,
        *,
        sectors: list[str] | None = None,
        source_ids: list[int] | None = None,
        buyers: list[str] | None = None,
    ) -> dict[str, Any]:
        """Store the user's saved industry/source/buyer filters."""
        import json

        payload = {
            "sectors": sectors or [],
            "source_ids": source_ids or [],
            "buyers": buyers or [],
        }
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO profile_preferences "
                "(user_id, sectors, source_ids, buyers, updated_at) "
                "VALUES (%s, %s, %s, %s, now()) "
                "ON CONFLICT (user_id) DO UPDATE SET "
                "sectors = EXCLUDED.sectors, "
                "source_ids = EXCLUDED.source_ids, "
                "buyers = EXCLUDED.buyers, updated_at = now()",
                (
                    user_id,
                    json.dumps(payload["sectors"]),
                    json.dumps(payload["source_ids"]),
                    json.dumps(payload["buyers"]),
                ),
            )
        self.conn.commit()
        return self.get_profile_preferences(user_id)

    def get_profile_preferences(self, user_id: str) -> dict[str, Any]:
        """Saved filters for one user; empty lists when none are stored."""
        import json

        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, sectors, source_ids, buyers, updated_at "
                "FROM profile_preferences WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if row is None:
            return {
                "user_id": user_id,
                "sectors": [],
                "source_ids": [],
                "buyers": [],
                "updated_at": None,
            }
        result = _serialise(row)
        for field in ("sectors", "source_ids", "buyers"):
            raw = result.get(field)
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raw = []
            result[field] = raw if isinstance(raw, list) else []
        return result

    def list_match_alert_candidates(
        self, user_id: str, *, min_score: int, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Matched opportunities with no ``new_match`` alert yet."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.title, o.description, o.category, "
                "o.organization, o.sector, o.source_id, "
                "m.relevance_score, m.level, m.reasons "
                "FROM opportunity_matches m "
                "JOIN opportunities o ON o.id = m.opportunity_id "
                "WHERE m.user_id = %s AND m.relevance_score >= %s "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM alerts a WHERE a.user_id = %s "
                "  AND a.opportunity_id = o.id AND a.type = 'new_match')"
                "ORDER BY m.relevance_score DESC, o.id LIMIT %s",
                (user_id, min_score, user_id, limit),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def list_watchlist_opportunities(
        self, user_id: str, *, min_score: int, limit: int = 500
    ) -> list[dict[str, Any]]:
        """Deadlined opportunities the user watches (matched or saved)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.title, o.description, o.category, o.deadline, "
                "o.organization, o.sector, o.source_id "
                "FROM opportunities o "
                "WHERE o.deadline IS NOT NULL "
                "AND ("
                "  EXISTS (SELECT 1 FROM opportunity_matches m "
                "          WHERE m.opportunity_id = o.id AND m.user_id = %s "
                "          AND m.relevance_score >= %s)"
                "  OR EXISTS (SELECT 1 FROM saved_opportunities s "
                "             WHERE s.opportunity_id = o.id AND s.user_id = %s)"
                ") "
                "ORDER BY o.deadline, o.id LIMIT %s",
                (user_id, min_score, user_id, limit),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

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
        """Watched opportunities with updates and no alert of this type."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.title, o.description, o.category, "
                "o.organization, o.sector, o.source_id, "
                "MAX(u.detected_at) AS latest_update "
                "FROM opportunities o "
                "JOIN opportunity_updates u ON u.opportunity_id = o.id "
                "WHERE u.field = COALESCE(%s, u.field) "
                "AND u.field <> COALESCE(%s, '~~none~~') "
                "AND ("
                "  EXISTS (SELECT 1 FROM opportunity_matches m "
                "          WHERE m.opportunity_id = o.id AND m.user_id = %s "
                "          AND m.relevance_score >= %s)"
                "  OR EXISTS (SELECT 1 FROM saved_opportunities s "
                "             WHERE s.opportunity_id = o.id AND s.user_id = %s)"
                ") "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM alerts a WHERE a.user_id = %s "
                "  AND a.opportunity_id = o.id AND a.type = %s) "
                "GROUP BY o.id, o.title, o.description, o.category, "
                "o.organization, o.sector, o.source_id "
                "ORDER BY o.id LIMIT %s",
                (field, exclude_field, user_id, min_score, user_id,
                 user_id, alert_type, limit),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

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
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO alerts (user_id, opportunity_id, type, title, "
                "body, channel, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (user_id, opportunity_id, type) DO NOTHING",
                (user_id, opportunity_id, type, title, body, channel, created_at),
            )
            count = cur.rowcount
        self.conn.commit()
        return int(count)

    def list_alerts(
        self, user_id: str, *, unread_only: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Newest alerts for one user."""
        with self.conn.cursor() as cur:
            if unread_only:
                cur.execute(
                    "SELECT * FROM alerts WHERE user_id = %s "
                    "AND read_at IS NULL "
                    "ORDER BY created_at DESC, id DESC LIMIT %s",
                    (user_id, limit),
                )
            else:
                cur.execute(
                    "SELECT * FROM alerts WHERE user_id = %s "
                    "ORDER BY created_at DESC, id DESC LIMIT %s",
                    (user_id, limit),
                )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    # ------------------------------------------------------------------
    # opportunities (read) - mirrors storage.py's API read paths so the
    # read-only HTTP API can serve either backend (SQLite default,
    # Postgres when DATABASE_URL is set).
    # ------------------------------------------------------------------

    def list_opportunities(
        self,
        limit: int = 20,
        offset: int = 0,
        source_id: int | None = None,
        source_ids: list[int] | None = None,
        deadline_before: Any = None,
        deadline_after: Any = None,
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
        exclude: str | list[str] | None = None,
        status: str | None = None,
        buyer: str | None = None,
        exclude_expired: Any = None,
    ) -> list[dict[str, Any]]:
        """Return a page of opportunities, newest first, as plain dicts.

        Same semantics as :meth:`storage.Storage.list_opportunities`
        (Postgres flavour): ``id`` descending, ``limit``/``offset``
        clamped and validated, ``location``/``organization`` are ASCII
        case-insensitive substring matches, ``category``/``province``
        are exact-after-lower facet matches, ``deadline_before``/
        ``deadline_after`` are ISO datetimes with the same open/closed
        window rules. ``primary_only`` (default), ``procurement_type``
        and ``sort=closing`` mirror the SQLite backend.
        """
        limit = int(limit)
        offset = int(offset)
        if limit < 0 or offset < 0:
            raise ValueError("limit and offset must be non-negative")
        limit = min(limit, 500)

        clause, params = self._opportunity_filter_params(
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
            exclude=exclude,
            status=status,
            buyer=buyer,
        )
        if sort == "closing":
            order_by = (
                "CASE WHEN o.deadline IS NULL THEN 1 "
                "WHEN o.deadline < NOW() THEN 2 ELSE 0 END ASC, "
                "o.deadline ASC, o.id DESC"
            )
        else:
            order_by = "o.first_seen_at DESC, o.id DESC"
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT o.id, o.source_id, o.external_id, o.reference_number, "
                "o.title, o.organization, o.description, o.source_url, "
                "o.published_at, o.deadline, o.location, o.province, "
                "o.sector, o.sector_source, o.sector_confidence, "
                "o.department, o.category, "
                "o.procurement_type, o.content_hash, o.first_seen_at, "
                "o.last_seen_at, o.last_verified_at "
                f"FROM opportunities o{clause} "
                f"ORDER BY {order_by} LIMIT %s OFFSET %s",
                (*params, limit, offset),
            )
            rows = cur.fetchall()
        result = [_serialise(row) for row in rows]
        self._attach_document_summaries(result)
        return result

    def _attach_document_summaries(
        self, rows: list[dict[str, Any]], preview: int = 3
    ) -> None:
        """Add ``documents`` (first ``preview`` links) and ``document_count``.

        Postgres mirror of :meth:`storage.Storage._attach_document_summaries`:
        one ``= ANY(%s)`` query covers the whole page instead of one query
        per opportunity. Tenders without documents get ``[]`` and ``0``.
        """
        if not rows:
            return
        ids = [int(row["id"]) for row in rows]
        documents: dict[int, list[dict[str, Any]]] = {}
        counts: dict[int, int] = {}
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT opportunity_id, url, filename "
                "FROM opportunity_documents "
                "WHERE opportunity_id = ANY(%s) "
                "ORDER BY opportunity_id, id",
                (ids,),
            )
            for doc in cur.fetchall():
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

    def count_opportunities(
        self,
        source_id: int | None = None,
        source_ids: list[int] | None = None,
        deadline_before: Any = None,
        deadline_after: Any = None,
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
        exclude: str | list[str] | None = None,
        status: str | None = None,
        buyer: str | None = None,
        exclude_expired: Any = None,
    ) -> int:
        """Count opportunities matching the list_opportunities filters.

        Called without arguments this is the plain total row count (the
        health check's behavior keeps working).
        """
        clause, params = self._opportunity_filter_params(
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
            exclude=exclude,
            status=status,
            buyer=buyer,
        )
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) AS n FROM opportunities o{clause}", params
            )
            row = cur.fetchone()
        return int(row["n"])

    @staticmethod
    def _opportunity_filter_params(
        source_id: int | None,
        deadline_before: Any,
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
        source_ids: list[int] | None = None,
        exclude: str | list[str] | None = None,
        status: str | None = None,
        buyer: str | None = None,
    ) -> tuple[str, list[Any]]:
        """Build the WHERE clause shared by the two read methods.

        ``deadline_after`` uses the :data:`NULL_DEADLINE_FILTER` sentinel
        for "no lower bound"; ``None`` hides undated rows -
        the same contract as storage.py so both backends filter
        identically from the API's point of view. ``primary_only``
        (default) hides duplicate rows; ``procurement_type`` is a
        case-insensitive exact facet match.
        """
        from storage_common import NULL_DEADLINE_FILTER

        where = []
        params: list[Any] = []
        if source_id is not None:
            if primary_only:
                # Mirror storage.py: resolve the source's notices through
                # their duplicate group so a source that is always the
                # second reporter (POF) still lists its tenders.
                where.append(
                    "(o.is_primary = TRUE AND (o.source_id = %s OR "
                    "o.duplicate_group_id IN "
                    "(SELECT dup.duplicate_group_id FROM opportunities dup "
                    "WHERE dup.source_id = %s "
                    "AND dup.duplicate_group_id IS NOT NULL)))"
                )
                params.extend([source_id, source_id])
            else:
                where.append("o.source_id = %s")
                params.append(source_id)
        if source_ids is not None:
            # Government/Corporate split, mirroring storage.py: an empty
            # list means "no source matches", never "ignore the filter".
            ids = [int(value) for value in source_ids]
            if ids:
                placeholders = ", ".join("%s" for _ in ids)
                where.append(f"o.source_id IN ({placeholders})")
                params.extend(ids)
            else:
                where.append("FALSE")
        if location:
            # Mirror storage.py: the city filter reads the stored location
            # column; only rows without one fall back to the stated text.
            pattern = f"%{location}%"
            where.append(
                "(o.location ILIKE %s OR ((o.location IS NULL "
                "OR btrim(o.location) = '') AND (o.organization ILIKE %s "
                "OR o.title ILIKE %s OR o.description ILIKE %s)))"
            )
            params.extend([pattern, pattern, pattern, pattern])
        if category:
            where.append("o.category IS NOT NULL AND lower(o.category) = %s")
            params.append(category.lower())
        if organization:
            where.append("o.organization ILIKE %s")
            params.append(f"%{organization}%")
        if province:
            where.append("o.province IS NOT NULL AND lower(o.province) = %s")
            params.append(province.lower())
        if procurement_type:
            where.append(
                "o.procurement_type IS NOT NULL AND "
                "lower(o.procurement_type) = lower(%s)"
            )
            params.append(procurement_type)
        if sector:
            where.append("o.sector IS NOT NULL AND lower(o.sector) = lower(%s)")
            params.append(sector)
        if department:
            where.append(
                "o.department IS NOT NULL AND lower(o.department) = lower(%s)"
            )
            params.append(department)
        if deadline_from:
            # Date-only inclusive lower bound on the deadline's local date.
            where.append(
                "o.deadline IS NOT NULL AND substring(o.deadline from 1 for 10) >= %s"
            )
            params.append(deadline_from)
        if deadline_to:
            where.append(
                "o.deadline IS NOT NULL AND substring(o.deadline from 1 for 10) <= %s"
            )
            params.append(deadline_to)
        if deadline_before is not None:
            where.append("o.deadline IS NOT NULL AND o.deadline < %s")
            params.append(deadline_before)
        if deadline_after is not NULL_DEADLINE_FILTER:
            if deadline_after is None:
                where.append("o.deadline IS NOT NULL")
            else:
                where.append("(o.deadline IS NOT NULL AND o.deadline > %s)")
                params.append(deadline_after)
        if buyer:
            where.append("o.organization ILIKE %s ESCAPE '\\'")
            params.append(f"%{buyer}%")
        exclude_terms = parse_exclude(exclude)
        if exclude_terms:
            exclude_where, exclude_params = postgres_exclude_predicates(
                exclude_terms, alias="o"
            )
            where.extend(exclude_where)
            params.extend(exclude_params)
        canonical_status = normalize_status(status)
        if canonical_status:
            now = datetime.now(timezone.utc)
            if canonical_status == "open":
                where.append("(o.deadline IS NULL OR o.deadline > %s)")
                params.append(now)
            elif canonical_status == "closing":
                where.append(
                    "(o.deadline IS NOT NULL AND o.deadline > %s"
                    " AND o.deadline <= %s)"
                )
                params.extend([now, now + timedelta(days=7)])
            else:
                # "closed" kept safe for old links; expired rows are never shown.
                where.append("FALSE")
        if primary_only and source_id is None:
            where.append("o.is_primary = TRUE")
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        return clause, params

    def list_distinct_locations(self) -> list[str]:
        """Return every distinct non-empty location string, lowercased
        and sorted (SQLite backend semantics preserved)."""
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT lower(location) AS location FROM opportunities "
                "WHERE location IS NOT NULL AND location <> '' "
                "ORDER BY location"
            )
            rows = cur.fetchall()
        return [str(row["location"]) for row in rows]

    def list_distinct_categories(self) -> list[str]:
        """Every distinct non-empty category, lowercased and sorted.

        Mirrors :meth:`storage.Storage.list_distinct_categories` so both
        backends serve the same facet from the same contract.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT lower(category) AS category FROM opportunities "
                "WHERE category IS NOT NULL AND category <> '' "
                "ORDER BY category"
            )
            rows = cur.fetchall()
        return [str(row["category"]) for row in rows]

    def list_distinct_provinces(self) -> list[str]:
        """Every distinct non-empty province, lowercased and sorted.

        Mirrors :meth:`storage.Storage.list_distinct_provinces`.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT lower(province) AS province FROM opportunities "
                "WHERE province IS NOT NULL AND province <> '' "
                "ORDER BY province"
            )
            rows = cur.fetchall()
        return [str(row["province"]) for row in rows]

    def list_distinct_sectors(self) -> list[str]:
        """Every distinct non-empty sector, lowercased and sorted.

        Mirrors :meth:`storage.Storage.list_distinct_sectors`.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT lower(sector) AS sector FROM opportunities "
                "WHERE sector IS NOT NULL AND sector <> '' "
                "ORDER BY sector"
            )
            rows = cur.fetchall()
        return [str(row["sector"]) for row in rows]

    def list_distinct_departments(self) -> list[str]:
        """Every distinct non-empty department, lowercased and sorted.

        Mirrors :meth:`storage.Storage.list_distinct_departments`.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT lower(department) AS department FROM opportunities "
                "WHERE department IS NOT NULL AND department <> '' "
                "ORDER BY department"
            )
            rows = cur.fetchall()
        return [str(row["department"]) for row in rows]

    def iter_taxonomy_rows(self) -> list[dict[str, Any]]:
        """Columns needed by the taxonomy backfill (Postgres mirror)."""
        with self.conn.cursor() as cur:
            cur.execute(
            "SELECT id, title, organization, description, location, province, "
            "sector, secondary_sector, sector_source, department, category "
            "FROM opportunities"
            )
            rows = cur.fetchall()
        return [dict(row) for row in rows]

    def set_taxonomy(self, opportunity_id: int, values: dict[str, str]) -> None:
        """Fill taxonomy columns of one opportunity (Postgres mirror).

        Only the four known column names are accepted, so the SQL is never
        built from user input.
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
        assignments = ", ".join(f"{key} = %s" for key, _ in updates)
        params: list[Any] = [value for _, value in updates]
        params.append(opportunity_id)
        with self.conn.cursor() as cur:
            cur.execute(
                f"UPDATE opportunities SET {assignments} WHERE id = %s", params
            )
        self.conn.commit()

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
    ) -> dict[str, Any]:
        """Facet options + counts with the same contract as SQLite."""
        base: dict[str, Any] = dict(
            source_id=source_id,
            source_ids=source_ids,
            location=location,
            category=category,
            province=province,
            sector=sector,
            department=department,
            procurement_type=procurement_type,
            deadline_from=deadline_from,
            deadline_to=deadline_to,
            primary_only=primary_only,
            exclude=exclude,
            status=status,
            buyer=buyer,
        )
        fields = (
            "province",
            "location",
            "category",
            "sector",
            "department",
            "procurement_type",
        )
        plural = {
            "province": "provinces",
            "location": "locations",
            "category": "categories",
            "sector": "sectors",
            "department": "departments",
            "procurement_type": "procurement_types",
        }
        facets: dict[str, Any] = {"counts": {}}

        def build_where(overrides: dict[str, Any]) -> tuple[str, list[Any]]:
            args = {**base, **overrides}
            clause, params = self._opportunity_filter_params(
                source_id=args["source_id"],
                deadline_before=None,
                deadline_after=NULL_DEADLINE_FILTER,
                location=args["location"],
                category=args["category"],
                organization=None,
                province=args["province"],
                deadline_from=args["deadline_from"],
                deadline_to=args["deadline_to"],
                primary_only=bool(args["primary_only"]),
                procurement_type=args["procurement_type"],
                sector=args["sector"],
                department=args["department"],
                source_ids=args["source_ids"],
                exclude=args["exclude"],
                status=args["status"],
                buyer=args["buyer"],
            )
            inner = clause.strip()
            where = (
                inner[len("WHERE ") :]
                if inner.upper().startswith("WHERE ")
                else inner
            )
            parts = [where] if where else []
            if exclude_expired is not None:
                parts.append("(o.deadline IS NULL OR o.deadline > %s)")
                params = [*params, exclude_expired]
            if keyword:
                tokens = self._search_tokens(keyword)
                if not tokens:
                    parts.append("FALSE")
                else:
                    kw_clause, kw_params, _, _ = self._search_clause(tokens)
                    kw_where = kw_clause.strip()
                    if kw_where.upper().startswith("WHERE "):
                        kw_where = kw_where[len("WHERE ") :]
                    if kw_where:
                        parts.append(f"({kw_where})")
                        params = [*params, *kw_params]
            return (" WHERE " + " AND ".join(parts)) if parts else "", params

        for field in fields:
            clause, params = build_where({field: None})
            not_empty = f"o.{field} IS NOT NULL AND o.{field} <> ''"
            where = (
                f"{clause} AND {not_empty}" if clause else f" WHERE {not_empty}"
            )
            with self.conn.cursor() as cur:
                cur.execute(
                    f"SELECT lower(o.{field}) AS value, MIN(o.{field}) AS label, "
                    f"COUNT(*) AS n FROM opportunities o{where} "
                    "GROUP BY lower(o." + field + ") ORDER BY n DESC, value",
                    params,
                )
                rows = cur.fetchall()
            if field == "procurement_type":
                labels = [str(row["label"]) for row in rows]
                counts = {
                    str(row["label"]).lower(): int(row["n"]) for row in rows
                }
                facets[plural[field]] = labels
                facets["counts"][plural[field]] = counts
            else:
                ordered = sorted(rows, key=lambda row: str(row["value"]))
                facets[plural[field]] = [str(row["value"]) for row in ordered]
                facets["counts"][plural[field]] = {
                    str(row["value"]): int(row["n"]) for row in ordered
                }

        clause, params = build_where({"source_id": None})
        source_where = (
            f"{clause} AND o.source_id IS NOT NULL"
            if clause
            else " WHERE o.source_id IS NOT NULL"
        )
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT o.source_id, COUNT(*) AS n FROM opportunities o"
                f"{source_where} GROUP BY o.source_id ORDER BY o.source_id",
                params,
            )
            rows = cur.fetchall()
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

    def prune_expired(self, now: datetime | None = None) -> int:
        """Delete expired rows and stale undated rows (Postgres mirror)."""
        import os

        now = now or datetime.now(timezone.utc)
        try:
            stale_days = max(
                1, int(os.environ.get("TENDERSCOUT_STALE_NO_DEADLINE_DAYS", "30"))
            )
        except ValueError:
            stale_days = 30
        cutoff = now - timedelta(days=stale_days)
        with self.conn.cursor() as cur:
            cur.execute(
                "DELETE FROM opportunities WHERE deadline IS NOT NULL "
                "AND deadline <= %s",
                (now,),
            )
            removed = cur.rowcount or 0
            cur.execute(
                "DELETE FROM opportunities WHERE deadline IS NULL "
                "AND last_seen_at < %s",
                (cutoff,),
            )
            removed += cur.rowcount or 0
        self.conn.commit()
        return removed

    def list_distinct_procurement_types(self) -> list[str]:
        """Distinct procurement types, most common first (Postgres).

        Mirrors :meth:`storage.Storage.list_distinct_procurement_types`.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT procurement_type AS label, COUNT(*) AS n "
                "FROM opportunities "
                "WHERE procurement_type IS NOT NULL AND procurement_type <> '' "
                "GROUP BY lower(procurement_type) "
                "ORDER BY n DESC, label"
            )
            rows = cur.fetchall()
        return [str(row["label"]) for row in rows]

    def list_duplicates(self, opportunity_id: int) -> list[dict[str, Any]]:
        """Sibling rows in the same duplicate group, oldest first.

        Mirrors :meth:`storage.Storage.list_duplicates` semantics: the
        opportunity itself is excluded; ungrouped rows answer [].
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT duplicate_group_id FROM opportunities WHERE id = %s",
                (opportunity_id,),
            )
            group_row = cur.fetchone()
            if group_row is None or group_row["duplicate_group_id"] is None:
                return []
            cur.execute(
                "SELECT id, source_id, source_name, title, organization, "
                "deadline, source_url, is_primary FROM opportunities "
                "WHERE duplicate_group_id = %s AND id <> %s "
                "ORDER BY first_seen_at, id",
                (group_row["duplicate_group_id"], opportunity_id),
            )
            rows = [_serialise(r) for r in cur.fetchall()] or []
        return [dict(r) for r in rows]

    def list_new_tenders(
        self,
        days: int,
        limit: int = 50,
        *,
        now: Any = None,
        since: Any = None,
        filter_clause: str | None = None,
        filter_params: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Primary rows first seen within the window (or since ``since``)."""
        now = now or datetime.now(timezone.utc)
        cutoff = since if since is not None else now - timedelta(days=days)
        limit = min(max(int(limit), 0), 500)
        extra, extra_params = _pg_append_filter(filter_clause, filter_params)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.source_id, o.external_id, o.reference_number, "
                "o.title, o.organization, o.description, o.source_url, "
                "o.published_at, o.deadline, o.location, o.province, "
                "o.sector, o.department, o.category, "
                "o.procurement_type, o.content_hash, o.first_seen_at, "
                "o.last_seen_at, o.last_verified_at "
                "FROM opportunities o "
                "WHERE o.is_primary = TRUE AND o.first_seen_at >= %s "
                "AND (o.deadline IS NULL OR o.deadline > %s)" + extra +
                " ORDER BY o.first_seen_at DESC, o.id DESC LIMIT %s",
                (cutoff, now, *extra_params, limit),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    def list_closing_soon(
        self,
        days: int,
        limit: int = 50,
        *,
        now: Any = None,
        filter_clause: str | None = None,
        filter_params: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Primary rows whose deadline is within the window, soonest first."""
        now = now or datetime.now(timezone.utc)
        today = now.isoformat()
        horizon = (now + timedelta(days=days)).isoformat()
        limit = min(max(int(limit), 0), 500)
        extra, extra_params = _pg_append_filter(filter_clause, filter_params)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.source_id, o.external_id, o.reference_number, "
                "o.title, o.organization, o.description, o.source_url, "
                "o.published_at, o.deadline, o.location, o.province, "
                "o.sector, o.department, o.category, "
                "o.procurement_type, o.content_hash, o.first_seen_at, "
                "o.last_seen_at, o.last_verified_at "
                "FROM opportunities o "
                "WHERE o.is_primary = TRUE AND o.deadline IS NOT NULL "
                "AND o.deadline >= %s AND o.deadline <= %s" + extra +
                " ORDER BY o.deadline ASC, o.id DESC LIMIT %s",
                (today, horizon, *extra_params, limit),
            )
            rows = cur.fetchall()
        return [_serialise(row) for row in rows]

    # ------------------------------------------------------------------
    # search (read) - Postgres fallback for the SQLite-only FTS5 index.
    # Mirrors search.SearchIndex semantics: every word must match (AND),
    # the last word matches as a prefix, no word tokens -> nothing.
    # ------------------------------------------------------------------

    @staticmethod
    def _search_tokens(user_query: str) -> list[str]:
        """The same tokenization SearchIndex applies to user queries."""
        return _PG_TOKEN_RE.findall((user_query or "").lower())[:_PG_QUERY_MAX_TOKENS]

    def search(
        self, user_query: str, limit: int = 20, offset: int = 0, *,
        primary_only: bool = True, exclude_expired: datetime | None = None,
        filter_clause: str | None = None,
        filter_params: list[Any] | None = None,
    ) -> list[SearchResult]:
        """Search stored opportunities; best matches first.

        ``user_query`` is free text: every word must be present (implicit
        AND) and the last word matches as a prefix - the same strict
        contract as :meth:`search.SearchIndex.search`, implemented with
        an ILIKE clause per token plus a match-count rank (returned as a
        negative float so lower = more relevant, like bm25). Queries
        without word tokens return no results. ``primary_only``
        (default) returns non-duplicate rows only. ``exclude_expired``
        drops rows whose (timestamptz) deadline already passed.
        """
        tokens = self._search_tokens(user_query)
        if not tokens:
            return []
        limit = int(limit)
        offset = int(offset)
        if limit < 0 or offset < 0:
            raise ValueError("limit and offset must be non-negative")
        limit = min(limit, _PG_RESULT_LIMIT_MAX)
        if limit == 0:
            return []

        where, w_params, rank_sql, r_params = self._search_clause(tokens)
        if primary_only and where:
            where = where.replace(
                " WHERE ", " WHERE o.is_primary = TRUE AND ", 1
            )
        if exclude_expired is not None:
            where, w_params = self._append_live_filter(
                where, w_params, exclude_expired
            )
        if filter_clause:
            inner = filter_clause.strip()
            if inner.upper().startswith("WHERE "):
                inner = inner[len("WHERE ") :]
            clause = f"o.id IN (SELECT id FROM opportunities WHERE {inner})"
            if where.strip():
                where = f"{where} AND ({clause})"
                w_params = [*w_params, *(filter_params or [])]
            else:
                where = f" WHERE ({clause})"
                w_params = [*(filter_params or [])]
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT o.id, o.source_id, o.external_id, o.reference_number, "
                "o.title, o.organization, o.description, o.source_url, "
                "o.deadline, o.location, o.category, o.procurement_type, "
                f"{rank_sql} AS search_rank "
                f"FROM opportunities o{where} "
                "ORDER BY search_rank ASC, o.id DESC LIMIT %s OFFSET %s",
                (*w_params, *r_params, limit, offset),
            )
            rows = cur.fetchall()
        return [self._search_hit(row) for row in rows]

    def search_count(
        self, user_query: str, *, primary_only: bool = True,
        exclude_expired: datetime | None = None,
        filter_clause: str | None = None,
        filter_params: list[Any] | None = None,
    ) -> int:
        """Return how many stored opportunities match ``user_query``.

        Same strict query translation as :meth:`search` (tokens ANDed,
        the last token matches as a prefix) but no ranking work. Queries
        without word tokens match nothing and return 0. ``primary_only``
        (default) counts non-duplicate rows only. ``exclude_expired``
        drops rows whose deadline already passed.
        """
        tokens = self._search_tokens(user_query)
        if not tokens:
            return 0
        where, w_params, _, _ = self._search_clause(tokens)
        if primary_only and where:
            where = where.replace(
                " WHERE ", " WHERE o.is_primary = TRUE AND ", 1
            )
        if exclude_expired is not None:
            where, w_params = self._append_live_filter(
                where, w_params, exclude_expired
            )
        if filter_clause:
            inner = filter_clause.strip()
            if inner.upper().startswith("WHERE "):
                inner = inner[len("WHERE ") :]
            clause = f"o.id IN (SELECT id FROM opportunities WHERE {inner})"
            if where.strip():
                where = f"{where} AND ({clause})"
                w_params = [*w_params, *(filter_params or [])]
            else:
                where = f" WHERE ({clause})"
                w_params = [*(filter_params or [])]
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) AS n FROM opportunities o{where}", w_params
            )
            row = cur.fetchone()
        return int(row["n"])

    @staticmethod
    def _append_live_filter(
        where: str, params: list, cutoff: datetime
    ) -> tuple[str, list]:
        """Append the ``exclude_expired`` predicate to a search query.

        ``deadline`` is a ``timestamptz`` column, so the cutoff is bound
        as a datetime and PostgreSQL compares true instants regardless of
        the stored offset.
        """
        clause = "o.deadline IS NULL OR o.deadline > %s"
        if where.strip():
            where = f"{where} AND ({clause})"
        else:
            where = f" WHERE ({clause})"
        return where, [*params, cutoff]

    @classmethod
    def _search_clause(cls, tokens: list[str]) -> tuple[str, list[str], str, list[str]]:
        """WHERE clause + rank expression for a token list.

        One "any column ILIKE pattern" term per token, ANDed together;
        the final token matches as a prefix. The rank expression counts
        hits in ``title`` (2 points) and ``organization`` (1 point);
        ``search_rank`` is the negative so lower = more relevant.
        """
        where = []
        w_params: list[str] = []
        rank_terms: list[str] = []
        r_params: list[str] = []
        for token in tokens:
            escaped = _escape_like(token)
            # Every word is a prefix stem (AND across all words).
            pattern = f"%{escaped}%"
            columns = list(_PG_SEARCH_COLUMNS)
            term = " OR ".join(
                f"o.{col} ILIKE %s ESCAPE '\\'" for col in columns
            )
            term += (
                " OR coalesce((SELECT string_agg(d.extracted_text, ' ')"
                " FROM opportunity_documents d WHERE d.opportunity_id = o.id), '')"
                " ILIKE %s ESCAPE '\\'"
            )
            where.append(f"({term})")
            w_params.extend([pattern] * (len(columns) + 1))
            for col, weight in (("title", 3), ("reference_number", 2)):
                rank_terms.append(
                    f"(CASE WHEN o.{col} ILIKE %s ESCAPE '\\' THEN {weight} ELSE 0 END)"
                )
                r_params.append(f"%{escaped}%")
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        rank_sql = f"-(({ ' + '.join(rank_terms) })::float)"
        return clause, w_params, rank_sql, r_params

    @staticmethod
    def _search_hit(row: Any) -> SearchResult:
        """Map one joined row onto a SearchResult (SQLite parity)."""
        deadline = row["deadline"]
        if isinstance(deadline, datetime):
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            deadline = deadline.astimezone(timezone.utc).isoformat()
        return SearchResult(
            opportunity_id=int(row["id"]),
            external_id=row["external_id"],
            source_id=int(row["source_id"]),
            title=row["title"],
            organization=row["organization"],
            snippet=row["description"],
            deadline=deadline,
            location=row["location"],
            category=row["category"],
            procurement_type=row["procurement_type"],
            reference_number=row["reference_number"],
            source_url=row["source_url"],
            rank=float(row["search_rank"]),
        )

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
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO source_fetch_logs "
                "(source_id, started_at, finished_at, found, created, updated, "
                " failed, error_message) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id",
                (source_id, started_at, finished_at, found, created, updated,
                 failed, error_message),
            )
            log_id = int(cur.fetchone()["id"])
        self.conn.commit()
        return log_id


def _serialise(row: Any) -> dict[str, Any] | None:
    """Convert a dict_row result to storage form (ISO strings)."""
    if row is None:
        return None
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            out[key] = value.astimezone(timezone.utc).isoformat()
        else:
            out[key] = value
    return out


def _redact_dsn(dsn: str) -> str:
    """Hide the password when logging a connection string."""
    if "@" not in dsn or "://" not in dsn:
        return dsn
    scheme, rest = dsn.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    if ":" in creds:
        creds = creds.split(":", 1)[0] + ":***"
    return f"{scheme}://{creds}@{host}"
