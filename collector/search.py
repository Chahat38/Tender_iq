"""FTS5 full-text search over the collected opportunities.

Stage 5: a read-only search layer on top of the existing SQLite
database. The index is an FTS5 external-content table mirroring the
``opportunities`` text columns (title, organization, description,
category, location), kept in sync by triggers on the content table:

* opportunities inserted or updated by
  :meth:`storage.Storage.upsert_opportunity` are indexed automatically
  (only the five indexed text columns trigger a re-index, so the
  frequent ``last_verified_at`` bumps cost nothing),
* :meth:`SearchIndex.rebuild` exists for databases collected before
  this stage and for recovering from a corrupted index.

User queries are never passed to FTS5 raw. They are translated into a
strict query: the input is lowercased and split into unicode word
tokens, each token is double-quoted so FTS5 syntax characters (and
reserved words such as AND/OR/NEAR) cannot change the query structure,
tokens are joined as an implicit AND, the last token becomes a prefix
match, and the whole query is capped at 12 tokens. A query with no
word tokens returns no results. Ranking uses ``bm25()`` (lower rank =
more relevant). Snippets are marked with ``[`` ``]`` and are plain
text -- safe to display later without HTML escaping tricks.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from storage import Storage

logger = logging.getLogger(__name__)

#: Indexed text columns of ``opportunities``, in FTS5 column order.
#: ``description`` is column index 1 (used for snippet()). The buyer
#: (organization) is deliberately absent: the keyword box must never
#: match a tender because of who buys it.
_INDEXED_COLUMNS = (
    "title",
    "description",
    "category",
    "location",
    "reference_number",
)

#: bm25 weights, one per indexed column: a title hit outranks a
#: description hit, and an exact reference number ranks first of all.
_BM25_WEIGHTS = (10.0, 1.0, 2.0, 1.0, 10.0)

#: Maximum number of tokens taken from one user query.
_QUERY_MAX_TOKENS = 12

#: Tokens this short (e.g. "IT", "HR", "AC") must match a whole word in
#: the title or category. Prefix matching would turn "IT" into every
#: "items" tender, and searching the description would match the English
#: pronoun "it".
_SHORT_TOKEN_MAX_LEN = 2
_SHORT_TOKEN_COLUMNS = "{title category}"

#: Hard cap on results per search() call.
_RESULT_LIMIT_MAX = 200

#: Word tokens are what the unicode61 tokenizer treats as searchable
#: text; everything else (punctuation, FTS5 syntax characters, quotes)
#: is dropped before the query is built, so user input can never alter
#: the query structure.
#: Explicit, documented synonym list. Search is strict AND across every
#: keyword concept: a concept matches when the tender contains the word
#: itself (prefix stem) OR one of the listed synonyms. There is no
#: unrelated fallback and no OR across different query words.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "laptop": ("computer", "notebook"),
    "computer": ("laptop", "pc"),
    "vehicle": ("car", "truck", "bus"),
    "medicine": ("drug", "pharmaceutical"),
    "school": ("college", "education"),
    "road": ("highway", "street"),
    "building": ("construction", "civil"),
    "uniform": ("clothing", "dress"),
    "food": ("catering", "ration"),
    "internet": ("broadband", "connectivity"),
}

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_REGEX_CACHE: dict[str, re.Pattern[str]] = {}


def _compiled(pattern: str) -> re.Pattern[str]:
    compiled = _REGEX_CACHE.get(pattern)
    if compiled is None:
        compiled = re.compile(pattern, re.I)
        if len(_REGEX_CACHE) > 512:
            _REGEX_CACHE.clear()
        _REGEX_CACHE[pattern] = compiled
    return compiled


def regexp_match(pattern: str, value: str | None) -> int:
    """SQLite ``REGEXP`` function used by strict search predicates."""
    try:
        return 1 if _compiled(pattern).search(value or "") else 0
    except re.error:
        return 0


def combined_text_sql(alias: str = "o") -> str:
    """SQL text searched by keyword queries: title, organization,
    description and every attached document's extracted text."""
    return (
        f"lower(coalesce({alias}.title, '') || ' ' || "
        f"coalesce({alias}.reference_number, '') || ' ' || "
        f"coalesce({alias}.organization, '') || ' ' || "
        f"coalesce({alias}.description, '') || ' ' || "
        f"coalesce((SELECT group_concat(d.extracted_text, ' ') "
        f"FROM opportunity_documents d WHERE d.opportunity_id = {alias}.id), ''))"
    )


def search_concepts(user_query: str) -> list[list[str]]:
    """Query words (capped) with their explicit synonyms."""
    tokens = _TOKEN_RE.findall((user_query or "").lower())[:_QUERY_MAX_TOKENS]
    concepts: list[list[str]] = []
    for token in tokens:
        alternatives = [token]
        for synonym in SYNONYMS.get(token, ()):
            if synonym not in alternatives:
                alternatives.append(synonym)
        concepts.append(alternatives)
    return concepts


def strict_search_condition(
    user_query: str, alias: str = "o"
) -> tuple[str, list[str]]:
    """SQL AND condition: every keyword concept must appear.

    Each concept must appear as a word prefix (stems) in title,
    organization, description or extracted document text. Two-letter
    tokens require a whole word (so "IT" does not match "items").
    """
    concepts = search_concepts(user_query)
    if not concepts:
        return "0 = 1", []
    text_sql = combined_text_sql(alias)
    clauses: list[str] = []
    params: list[str] = []
    for alternatives in concepts:
        escaped = "|".join(re.escape(alt) for alt in alternatives)
        if all(len(alt) <= _SHORT_TOKEN_MAX_LEN for alt in alternatives):
            pattern = rf"(?<![a-z0-9])(?:{escaped})(?![a-z0-9])"
        else:
            pattern = rf"(?<![a-z0-9])(?:{escaped})"
        clauses.append(f"{text_sql} REGEXP ?")
        params.append(pattern)
    return " AND ".join(clauses), params

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    title,
    description,
    category,
    location,
    reference_number,
    content='opportunities',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 1'
);

CREATE TRIGGER IF NOT EXISTS opportunities_fts_insert
AFTER INSERT ON opportunities BEGIN
    INSERT INTO search_fts (rowid, title, description, category, location, reference_number)
    VALUES (new.id, new.title, new.description, new.category, new.location, new.reference_number);
END;

CREATE TRIGGER IF NOT EXISTS opportunities_fts_update
AFTER UPDATE OF title, description, category, location, reference_number ON opportunities BEGIN
    INSERT INTO search_fts (search_fts, rowid, title, description, category, location, reference_number)
    VALUES ('delete', old.id, old.title, old.description, old.category, old.location, old.reference_number);
    INSERT INTO search_fts (rowid, title, description, category, location, reference_number)
    VALUES (new.id, new.title, new.description, new.category, new.location, new.reference_number);
END;

CREATE TRIGGER IF NOT EXISTS opportunities_fts_delete
AFTER DELETE ON opportunities BEGIN
    INSERT INTO search_fts (search_fts, rowid, title, description, category, location, reference_number)
    VALUES ('delete', old.id, old.title, old.description, old.category, old.location, old.reference_number);
END;
"""

_ROW_SQL = f"""
SELECT o.id, o.external_id, o.source_id, o.title, o.organization,
       o.deadline, o.location, o.category, o.procurement_type,
       o.reference_number, o.source_url,
       bm25(search_fts, {', '.join(str(w) for w in _BM25_WEIGHTS)}) AS fts_rank,
       CASE WHEN replace(upper(coalesce(o.reference_number, '')), ' ', '') = ?
            THEN 0 ELSE 1 END AS exact_ref,
       snippet(search_fts, {_INDEXED_COLUMNS.index("description")}, '[', ']', '...', 12)
           AS snippet_text
  FROM search_fts
  JOIN opportunities AS o ON o.id = search_fts.rowid
 WHERE search_fts MATCH ?
 ORDER BY exact_ref ASC, fts_rank
 LIMIT ? OFFSET ?
"""

#: Match count only -- same strict MATCH translation as _ROW_SQL,
#: without ranking or snippet work.
_COUNT_SQL = """
SELECT COUNT(*) AS n
  FROM search_fts
  JOIN opportunities AS o ON o.id = search_fts.rowid
 WHERE search_fts MATCH ?
"""


def _expired_filter_sql(column: str) -> str:
    """SQLite WHERE fragment that keeps live (non-expired) rows only.

    Deadlines are stored as ISO strings with a UTC offset; both sides
    are normalized to UTC so a deadline that already passed earlier
    today (in its own offset) is excluded right away. Naive values are
    Karachi local time, mirroring ``Storage.prune_expired``.
    """
    return (
        f"({column} IS NULL OR datetime("
        f"{column}, CASE WHEN instr({column}, '+') > 0 OR "
        f"instr({column}, 'Z') > 0 THEN '0 hours' ELSE '-5 hours' END"
        f") > datetime(?))"
    )


def _scoped(
    sql: str,
    primary_only: bool,
    exclude_expired: datetime | None = None,
    filter_clause: str | None = None,
) -> str:
    """Insert extra WHERE clauses into a search SQL statement.

    ``is_primary`` only exists on ``opportunities`` (the joined content
    table), so the unqualified reference is unambiguous; ``search_fts``
    has no such column. ``exclude_expired`` adds the live-deadline
    clause against ``o.deadline`` and contributes one parameter (the
    cutoff instant) before the LIMIT/OFFSET tail.

    ``filter_clause`` is the browse-filter WHERE fragment built by
    ``Storage._opportunity_filter_clause``; it is applied through a
    subquery on the content table so its bare column names cannot
    collide with the identically named ``search_fts`` columns. Its
    parameters follow the ``exclude_expired`` one in the parameter list.

    The template SQLs place the MATCH condition on their own line
    (prefix ``         WHERE search_fts MATCH ?\n``), so the clause is
    appended to the WHERE block instead of the LIMIT/OFFSET tail.
    """
    extra = []
    if primary_only:
        extra.append("is_primary = 1")
    if exclude_expired is not None:
        extra.append(_expired_filter_sql("o.deadline"))
    if filter_clause:
        # The storage builder returns " WHERE <predicate>"; inside the
        # subquery the keyword is already supplied here.
        inner = filter_clause.strip()
        if inner.upper().startswith("WHERE "):
            inner = inner[len("WHERE ") :]
        extra.append(f"o.id IN (SELECT id FROM opportunities WHERE {inner})")
    if not extra:
        return sql
    return sql.replace(
        "WHERE search_fts MATCH ?",
        "WHERE search_fts MATCH ? AND " + " AND ".join(extra),
        1,
    )


@dataclass
class SearchResult:
    """One ranked hit from :meth:`SearchIndex.search`.

    ``rank`` is the FTS5 bm25 score (lower = more relevant). ``snippet``
    is plain text with ``[match]`` markers, never HTML.
    """

    opportunity_id: int
    external_id: str
    source_id: int
    title: str | None
    organization: str | None
    snippet: str | None
    deadline: str | None
    location: str | None
    category: str | None
    procurement_type: str | None
    reference_number: str | None
    source_url: str
    rank: float


def is_fts5_available(connection: sqlite3.Connection) -> bool:
    """Return True when this SQLite build supports FTS5 virtual tables."""
    try:
        connection.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS tenderscout_fts5_probe USING fts5(x)"
        )
    except sqlite3.OperationalError:
        return False
    finally:
        connection.execute("DROP TABLE IF EXISTS tenderscout_fts5_probe")
    return True


def _fts_query_from(user_query: str) -> str | None:
    """Translate free user text into a strict, quoted FTS5 query.

    The input is lowercased (FTS5 string matching is case-insensitive
    for ASCII via unicode61; lowercasing here keeps query tokens in the
    same form the tokenizer stores). Tokens are ANDed, the last token
    matches as a prefix, and the query is capped at
    :data:`_QUERY_MAX_TOKENS` tokens. Returns None when the input
    contains no word tokens.
    """
    tokens = _TOKEN_RE.findall((user_query or "").lower())[:_QUERY_MAX_TOKENS]
    if not tokens:
        return None
    parts = []
    for token in tokens:
        if len(token) <= _SHORT_TOKEN_MAX_LEN:
            parts.append(f'{_SHORT_TOKEN_COLUMNS}:"{token}"')
        else:
            # Every word is a prefix stem (AND across all words).
            parts.append(f'"{token}"*')
    return " ".join(parts)


def normalize_reference(value: str) -> str:
    """Uppercase, space-collapsed form used for exact reference matching."""
    return " ".join((value or "").upper().split())


def match_query(user_query: str) -> str | None:
    """Strict FTS5 match expression for free user text.

    Public form of :func:`_fts_query_from`: the facet queries reuse the
    search translation, so a filter dropdown lists exactly the values
    present in that keyword's search results. Returns None when the text
    has no word tokens (nothing can match).
    """
    return _fts_query_from(user_query)


class SearchIndex:
    """FTS5 index over the ``opportunities`` table of a Storage.

    Creating the index is idempotent and safe on every open: the virtual
    table and sync triggers are created with ``IF NOT EXISTS``. Rows
    collected before the index existed are picked up by ``rebuild()``.
    """

    def __init__(self, storage: Storage) -> None:
        """Attach to a Storage and make sure the index schema exists."""
        self.storage = storage
        self.conn = storage.conn
        if not is_fts5_available(self.conn):
            raise RuntimeError(
                "This SQLite build has no FTS5 support; full-text search "
                "is unavailable. Use Python's standard sqlite3 module "
                "compiled with SQLITE_ENABLE_FTS5."
            )
        self._create_schema()
        # Heal databases collected before this stage existed: when rows
        # are stored but the index is empty, rebuild once. Indexed rows
        # are counted via the search_fts_docsize shadow table (one row
        # per indexed document -- real index state), not COUNT(*) on
        # the FTS table, which for external-content tables merely
        # reflects the content table.
        if self.storage.count_opportunities() > 0 and self.indexed_doc_count() == 0:
            logger.warning(
                "Search index is empty but opportunities are stored; rebuilding."
            )
            self.rebuild()

    def _create_schema(self) -> None:
        """Create the virtual table and sync triggers if missing.

        Databases created by the older five-column index (which included
        the buyer) are migrated: the triggers and table are dropped and
        rebuilt from the content table, which also fills the new
        ``reference_number`` column.
        """
        existing = [
            row["name"] for row in self.conn.execute("PRAGMA table_info(search_fts)")
        ]
        if existing and tuple(existing) != _INDEXED_COLUMNS:
            self.conn.executescript(
                "DROP TRIGGER IF EXISTS opportunities_fts_insert;"
                "DROP TRIGGER IF EXISTS opportunities_fts_update;"
                "DROP TRIGGER IF EXISTS opportunities_fts_delete;"
                "DROP TABLE IF EXISTS search_fts;"
            )
            self.conn.commit()
        self.conn.executescript(_FTS_SCHEMA)
        self.conn.commit()
        if self.storage.count_opportunities() > 0 and self.indexed_doc_count() == 0:
            self.rebuild()

    # ------------------------------------------------------------------
    # indexing
    # ------------------------------------------------------------------

    def rebuild(self) -> int:
        """Rebuild the index from every stored opportunity.

        Returns the number of stored opportunities the index now covers
        (post-rebuild ``COUNT(*)`` of the content table).
        """
        self.conn.execute("INSERT INTO search_fts (search_fts) VALUES ('rebuild')")
        self.conn.commit()
        return self.storage.count_opportunities()

    def indexed_doc_count(self) -> int:
        """Return how many opportunities are actually in the index.

        ``COUNT(*)`` over the ``search_fts_docsize`` shadow table, which
        FTS5 keeps with one row per indexed document. ``COUNT(*)`` on
        the FTS table itself cannot be used: for external-content
        tables it is derived from the content table and reports stale
        numbers. A value of 0 with stored opportunities means the index
        is empty (rows collected before this stage); ``rebuild()`` and
        the auto-heal in :meth:`__init__` fix that.
        """
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM search_fts_docsize"
        ).fetchone()
        return int(row["n"])

    def _where(
        self,
        user_query: str,
        *,
        primary_only: bool = True,
        exclude_expired: datetime | None = None,
        filter_clause: str | None = None,
        filter_params: Sequence[object] = (),
    ) -> tuple[str, list[object]]:
        """Shared strict WHERE clause for count and search."""
        strict_sql, strict_params = strict_search_condition(user_query, "o")
        where = ["o.id IN (SELECT id FROM opportunities)"] if strict_sql == "0 = 1" else [strict_sql]
        if strict_sql == "0 = 1":
            where = ["0 = 1"]
        params: list[object] = list(strict_params)
        if primary_only:
            where.append("o.is_primary = 1")
        if exclude_expired is not None:
            where.append(_expired_filter_sql("o.deadline"))
            params.append(exclude_expired.isoformat() if hasattr(exclude_expired, "isoformat") else exclude_expired)
        if filter_clause:
            inner = filter_clause.strip()
            if inner.upper().startswith("WHERE "):
                inner = inner[len("WHERE ") :]
            where.append(f"o.id IN (SELECT id FROM opportunities WHERE {inner})")
            params.extend(filter_params)
        return " WHERE " + " AND ".join(where), params

    def count(
        self, user_query: str, *, primary_only: bool = True,
        exclude_expired: datetime | None = None,
        filter_clause: str | None = None,
        filter_params: Sequence[object] = (),
    ) -> int:
        """Return how many stored opportunities match ``user_query``."""
        if not search_concepts(user_query):
            return 0
        where, params = self._where(
            user_query,
            primary_only=primary_only,
            exclude_expired=exclude_expired,
            filter_clause=filter_clause,
            filter_params=filter_params,
        )
        row = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM opportunities o{where}", params
        ).fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------
    # searching
    # ------------------------------------------------------------------

    @staticmethod
    def _highlight(text: str | None, concepts: list[list[str]]) -> str:
        """Plain-text snippet with every matched stem wrapped in [ ]."""
        if not text:
            return ""
        cleaned = " ".join(str(text).split())
        aliases = [alt for concept in concepts for alt in concept]
        for alt in sorted(aliases, key=len, reverse=True):
            cleaned = re.sub(
                rf"(?i)(?<![A-Za-z0-9])({re.escape(alt)}\w*)",
                r"[\1]",
                cleaned,
            )
        if len(cleaned) <= 260:
            return cleaned
        mark = cleaned.find("[")
        start = max(0, (mark if mark >= 0 else 0) - 80)
        snippet = cleaned[start : start + 260]
        return ("..." if start > 0 else "") + snippet + "..."

    def search(
        self, user_query: str, limit: int = 20, offset: int = 0, *,
        primary_only: bool = True, exclude_expired: datetime | None = None,
        filter_clause: str | None = None,
        filter_params: Sequence[object] = (),
    ) -> list[SearchResult]:
        """Strict AND search; best matches first.

        Every keyword concept must appear (as a word stem or one of its
        explicit synonyms) in the title, organization, description or
        extracted document text. Zero matches stay zero - no fuzzy or
        related fallback. ``rank`` is negative relevance (lower is
        better) with exact reference matches first.
        """
        concepts = search_concepts(user_query)
        if not concepts:
            return []
        limit = int(limit)
        offset = int(offset)
        if limit < 0 or offset < 0:
            raise ValueError("limit and offset must be non-negative")
        limit = min(limit, _RESULT_LIMIT_MAX)
        if limit == 0:
            return []
        where, params = self._where(
            user_query,
            primary_only=primary_only,
            exclude_expired=exclude_expired,
            filter_clause=filter_clause,
            filter_params=filter_params,
        )
        doc_sql = (
            "(SELECT group_concat(d.extracted_text, ' ') FROM opportunity_documents d "
            "WHERE d.opportunity_id = o.id)"
        )
        rows = self.conn.execute(
            "SELECT o.id, o.external_id, o.source_id, o.title, o.organization, "
            "o.description, o.deadline, o.location, o.category, "
            "o.procurement_type, o.reference_number, o.source_url, "
            f"{doc_sql} AS documents_text FROM opportunities o{where}",
            params,
        ).fetchall()
        aliases = [alt for concept in concepts for alt in concept]
        exact_ref = normalize_reference(user_query)

        def score(row: sqlite3.Row) -> float:
            title = (row["title"] or "").lower()
            org = (row["organization"] or "").lower()
            desc = (row["description"] or "").lower()
            docs = (row["documents_text"] or "").lower()
            ref = (row["reference_number"] or "").lower()
            points = 0
            for alt in aliases:
                pattern = _compiled(
                    rf"(?<![a-z0-9]){re.escape(alt)}"
                    + (r"(?![a-z0-9])" if len(alt) <= _SHORT_TOKEN_MAX_LEN else "")
                )
                points += len(pattern.findall(title)) * 10
                points += len(pattern.findall(ref)) * 10
                points += len(pattern.findall(org)) * 2
                points += len(pattern.findall(desc))
                points += min(len(pattern.findall(docs)), 5) * 0.5
            if exact_ref and normalize_reference(row["reference_number"]) == exact_ref:
                points += 1000
            return float(points)

        def total_score(row: sqlite3.Row) -> float:
            desc_len = len((row["description"] or "").lower())
            return (
                score(row)
                - min(desc_len, 5000) / 100000.0
                - int(row["id"]) / 1000000000.0
            )

        scored = sorted(rows, key=lambda row: -total_score(row))
        page = scored[offset : offset + limit]
        results: list[SearchResult] = []
        for row in page:
            snippet = self._highlight(
                row["description"] or row["title"], concepts
            )
            results.append(
                SearchResult(
                    opportunity_id=int(row["id"]),
                    external_id=row["external_id"],
                    source_id=int(row["source_id"]),
                    title=row["title"],
                    organization=row["organization"],
                    snippet=snippet,
                    deadline=row["deadline"],
                    location=row["location"],
                    category=row["category"],
                    procurement_type=row["procurement_type"],
                    reference_number=row["reference_number"],
                    source_url=row["source_url"],
                    rank=-total_score(row),
                )
            )
        return results
