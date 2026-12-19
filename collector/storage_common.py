"""Storage facts shared by the SQLite and Postgres backends.

Change detection, timestamp and document helpers live here so both
implementations of ``upsert_opportunity`` behave identically (one set of
rules, two sets of SQL).
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from models import NormalizedOpportunity

#: Sentinel used by the API's deadline filters: "no lower bound" (rows
#: without a deadline are KEPT). ``None`` is the other spellings"
#: meaning ("hide undated rows"). A single shared object so both
#: storage backends compare identity consistently.
NULL_DEADLINE_FILTER = object()

#: Lifecycle of the background detail/document/summary worker. Stored on
#: ``opportunities.status``; ``parsed``/``embedded`` are done and are only
#: re-queued when the source ``content_hash`` changes or a user raises the
#: priority. ``failed`` needs an explicit retry (see ``requeue_failed``).
PROCESSING_STATUSES = (
    "pending",
    "scraping",
    "parsed",
    "embedded",
    "failed",
)

#: Per-document processing state. One failed document leaves the tender
#: itself ready with a partial summary; it does not fail the whole job.
DOCUMENT_PROCESSING_STATUSES = ("pending", "ok", "failed")

#: Opportunity fields compared for change detection (source_url and the
#: identity fields are deliberately excluded -- source_url is never
#: overwritten, and GET-style date-window filters never drop undated
#: rows unless asked to).
TRACKED_FIELDS = (
    "title",
    "organization",
    "description",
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
    "reference_number",
)


def document_kind_for_url(url: str) -> str:
    """Classify a collected document link by the portal's own URL shape.

    Kinds: ``viewer_page`` (an embedded document viewer), ``bidding_document``
    (the bid/RFP document set) or ``notice`` (the published notice / advert
    PDF). Unknown links default to ``notice`` because they are listed as
    tender notices.
    """
    text = (url or "").lower()
    if "pa.epads.gov.pk" in text or "/viewer" in text:
        return "viewer_page"
    if "/sbd" in text or "/bidding" in text or "/rfp" in text:
        return "bidding_document"
    return "notice"


def utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def db_value(value: Any) -> Any:
    """Convert a normalized field value to its storage form.

    Datetimes become ISO-8601 strings and lists/tuples become JSON;
    everything else passes through (``None`` stays ``None``).
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return json.dumps(list(value))
    return value


#: Query parameters that can carry the real file name.
_NAME_PARAMS = ("file", "filename", "document", "name")


def _base64_file_name(value: str) -> str | None:
    """Decode a base64 ``file=`` parameter into a file name, or None.

    PPRA EPMS serves documents as ``/pdf?file=<base64 path>``; the real
    name is only inside that parameter. Anything that does not decode to
    a plain, printable name is rejected, never guessed.
    """
    raw = unquote(value).strip()
    if not raw:
        return None
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    name = decoded.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or len(name) > 120 or not name.isprintable():
        return None
    return name


def filename_from_url(url: str) -> str | None:
    """Best-effort file name for a document URL, never including a query.

    A ``file=``-style parameter wins when it decodes to a name (PPRA's
    ``/pdf?file=dGVuZGVyX2RvY3MvYm9xLnBkZg==`` becomes ``boq.pdf``).
    Otherwise the last path segment is used, without the query string.
    """
    parts = urlsplit(url or "")
    for key in _NAME_PARAMS:
        values = parse_qs(parts.query).get(key)
        if values:
            decoded = _base64_file_name(values[0])
            if decoded:
                return decoded
    name = unquote(parts.path.rstrip("/").rsplit("/", 1)[-1])
    return name or None


def normalize_document_url(url: str) -> str:
    """Return the comparison key for a document URL.

    Two spellings of the same document must match when the document
    list is synced, otherwise a re-collected listing would delete a row
    that still holds the downloaded file. Only the parts that never
    change identity are normalised:

    * scheme and host are lower-cased (``HTTP://Example.ORG`` ==
      ``http://example.org``),
    * an empty path becomes ``/`` and one trailing slash is dropped
      (``/boq.pdf/`` == ``/boq.pdf``),
    * the fragment is dropped (``#page=2`` is a client-side view).

    The query string is kept verbatim: on several portals the query IS
    the document (``/pdf?file=...``), so dropping or reordering it
    would merge different files.
    """
    text = (url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:  # pragma: no cover - malformed input
        return text
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            path,
            parts.query,
            "",
        )
    )


def plan_document_sync(
    stored: Iterable[tuple[int, str]], incoming: Iterable[str]
) -> dict[str, Any]:
    """Decide which document rows to insert and which to delete.

    ``stored`` is ``(row_id, url)`` for the rows currently attached to
    one opportunity, ``incoming`` the normalized URL list of the latest
    collection. Rules (both storage backends share them):

    * an incoming URL that matches a stored row by
      :func:`normalize_document_url` keeps that row untouched - its
      ``content_hash``, ``storage_path``, ``fetched_at`` and extracted
      text survive;
    * an incoming URL with no match is inserted;
    * a stored row is deleted only when its URL is not in the incoming
      list;
    * an empty (or all-blank) incoming list deletes nothing: listing-only
      adapters and detail pages without links must never wipe documents
      the collector already downloaded. Disk files are never touched.

    Returns ``{"insert": [url, ...], "delete": [row_id, ...],
    "removed": [url, ...]}`` - ``removed`` is the deleted rows' URLs, in
    stored order, for the caller's log line.
    """
    wanted: dict[str, str] = {}
    for url in incoming:
        text = (url or "").strip()
        if not text:
            continue
        key = normalize_document_url(text)
        if key and key not in wanted:
            wanted[key] = text
    rows = [(int(row_id), str(url)) for row_id, url in stored]
    if not wanted:
        return {"insert": [], "delete": [], "removed": []}

    matched: set[int] = set()
    insert: list[str] = []
    matched_keys: set[str] = set()
    for row_id, url in rows:
        key = normalize_document_url(url)
        if key in wanted and key not in matched_keys:
            matched.add(row_id)
            matched_keys.add(key)
    for key, text in wanted.items():
        if key not in matched_keys:
            insert.append(text)
    delete = [row_id for row_id, _ in rows if row_id not in matched]
    removed = [url for row_id, url in rows if row_id not in matched]
    return {"insert": insert, "delete": delete, "removed": removed}


def sync_report(inserted: int, kept: int, removed: list[str]) -> dict[str, Any]:
    """Shape the value ``_sync_documents`` returns to its caller."""
    return {"added": inserted, "kept": kept, "removed": removed}


def interleave_by_source(
    rows: Iterable[Mapping[str, Any]],
    limit: int = 0,
    source_key: str = "source_name",
    source_order: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Take one queued document per source in turn, until ``limit``.

    ``rows`` must already be ordered per source (newest tender first).
    A plain ``ORDER BY opportunity_id DESC`` let one source with the
    highest ids fill the whole batch, so the older portals never left
    the queue; taking round-robin means every source with work gets a
    turn on every run.

    Within a source the order is preserved. The sources themselves are
    served in ``source_order`` when the caller supplies it (both
    backends pass the ids from ``sources``, i.e. collection order, so
    the first portal ever registered goes first); otherwise they keep
    their first appearance in ``rows``. ``limit=0`` returns every row,
    still interleaved. Rows whose source key is missing are grouped
    under ``""`` so they are not lost.
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        key = str(item.get(source_key) or "")
        buckets.setdefault(key, []).append(item)
    if not buckets:
        return []
    if source_order is not None:
        rank = {str(name): index for index, name in enumerate(source_order)}
        keys = sorted(
            buckets,
            key=lambda key: (rank.get(key, len(rank)), key),
        )
    else:
        keys = list(buckets)
    ordered: list[dict[str, Any]] = []
    depth = max(len(bucket) for bucket in buckets.values())
    for index in range(depth):
        for key in keys:
            bucket = buckets[key]
            if index < len(bucket):
                ordered.append(bucket[index])
                if limit and limit > 0 and len(ordered) >= limit:
                    return ordered
    return ordered


def collect_changes(
    existing: Mapping[str, Any],
    stored_docs: list[str],
    normalized: NormalizedOpportunity,
) -> list[tuple[str, Any, Any]]:
    """Compare a stored row against a normalized listing.

    Returns ``(field, old_value, new_value)`` tuples for every tracked
    field that differs plus one ``document_urls`` entry when the stored
    document list differs. ``existing`` is a mapping with the stored
    column values already in storage form (ISO strings for datetimes).
    """
    changes: list[tuple[str, Any, Any]] = []
    for field_name in TRACKED_FIELDS:
        new_value = db_value(getattr(normalized, field_name))
        old_value = existing.get(field_name)
        if old_value != new_value:
            changes.append((field_name, old_value, new_value))
    if stored_docs != normalized.document_urls:
        changes.append(
            (
                "document_urls",
                json.dumps(stored_docs),
                json.dumps(normalized.document_urls),
            )
        )
    return changes


def serialise_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Convert DB driver values into the storage form used everywhere.

    * ``datetime`` -> ISO-8601 UTC string (both backends answer the API
      with ISO strings, never driver-specific objects),
    * ``Decimal`` -> float (relevance scores),
    * ``bool`` kept as-is for SQLite's 0/1 columns where the column is
      already an int.
    """
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            out[key] = value.astimezone(timezone.utc).isoformat()
        else:
            out[key] = value
    return out
