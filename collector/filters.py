"""One filter engine for every list, search, count, facet and alert query.

The browse filters used to be spread over ``storage.py`` (SQLite),
``storage_postgres.py`` and ``search.py``. This module owns the rules that
must agree everywhere:

* the ``exclude`` words (never read the buyer name),
* the ``status`` window (open / closing soon / closed),
* the ``buyer`` typeahead match on the canonical organisation name.

Each backend passes its own dialect, so the two storage layers build the
same predicates with the same parameters. Keyword relevance stays in
``search.py``; this module only narrows a row set.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

#: Hard cap on exclude terms (the user asked for at most 10).
MAX_EXCLUDE_TERMS = 10

#: Longest accepted exclude phrase, in characters.
MAX_EXCLUDE_LENGTH = 64

#: Columns an exclude term is checked against. The buyer (organization)
#: is deliberately absent: "do not show tyres" must never hide a tender
#: because the buyer's name contains a word.
EXCLUDE_COLUMNS = ("title", "description", "category")

#: Statement window used by the "closing soon" status.
CLOSING_SOON_DAYS = 7

#: Status values accepted by the API and the storage engines.
STATUS_VALUES = ("open", "closing", "closed")


def parse_exclude(value: str | Iterable[str] | None) -> list[str]:
    """Normalize the ``exclude`` parameter into a clean term list.

    Accepts a comma-separated string (the API form), a list, or None.
    Terms are trimmed, inner whitespace collapsed, compared case-
    insensitively for de-duplication, capped at :data:`MAX_EXCLUDE_TERMS`
    and :data:`MAX_EXCLUDE_LENGTH`. Empty terms are dropped.
    """
    if value is None:
        return []
    parts = value.split(",") if isinstance(value, str) else list(value)
    seen: set[str] = set()
    terms: list[str] = []
    for part in parts:
        term = " ".join(str(part).split())[:MAX_EXCLUDE_LENGTH].strip()
        if not term:
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        terms.append(term)
        if len(terms) >= MAX_EXCLUDE_TERMS:
            break
    return terms


def escape_like(text: str) -> str:
    """Escape the LIKE wildcards a user token could smuggle in."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_status(value: str | None) -> str | None:
    """Return the canonical status name, or None for "any status"."""
    if not value:
        return None
    status = str(value).strip().lower()
    if status in ("", "all", "any"):
        return None
    if status not in STATUS_VALUES:
        raise ValueError(
            f"status must be one of {', '.join(STATUS_VALUES)} or empty"
        )
    return status


def _quoted_phrase(term: str) -> str:
    """A quoted FTS5 phrase for one exclude term."""
    return f'"{term.replace(chr(34), chr(34) * 2)}"'


def sqlite_exclude_predicates(
    terms: Iterable[str], *, fts_available: bool
) -> tuple[list[str], list[Any]]:
    """SQLite predicates that drop rows containing any exclude term.

    With FTS5 the check runs on the content index (the same columns the
    keyword box reads), so a whole word matches and the buyer is never
    read. Without FTS5 it falls back to a LIKE match on the same columns.
    """
    terms = list(terms)
    if not terms:
        return [], []
    if fts_available:
        per_term = []
        for term in terms:
            phrase = _quoted_phrase(term)
            per_term.append(
                " OR ".join(f'{column}:{phrase}' for column in EXCLUDE_COLUMNS)
            )
        query = " AND ".join(f"({part})" for part in per_term)
        return (
            ["id NOT IN (SELECT rowid FROM search_fts WHERE search_fts MATCH ?)"],
            [query],
        )
    where: list[str] = []
    params: list[Any] = []
    for term in terms:
        pattern = f"%{escape_like(term.casefold())}%"
        where.append(
            "(lower(coalesce(title, '')) NOT LIKE ? ESCAPE '\\'"
            " AND lower(coalesce(description, '')) NOT LIKE ? ESCAPE '\\'"
            " AND lower(coalesce(category, '')) NOT LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern, pattern, pattern])
    return where, params


def postgres_exclude_predicates(
    terms: Iterable[str], *, alias: str = "o"
) -> tuple[list[str], list[Any]]:
    """Postgres predicates that drop rows containing any exclude term.

    ``~*`` is a case-insensitive regular expression; ``\\m``/``\\M`` mark
    word boundaries, so ``tyre`` does not match ``tyres`` or ``attire``.
    """
    where: list[str] = []
    params: list[Any] = []
    for term in terms:
        escaped = re.escape(term)
        pattern = rf"\m{escaped}\M"
        where.append(
            "NOT (coalesce({a}.title, '') ~* %s"
            " OR coalesce({a}.description, '') ~* %s"
            " OR coalesce({a}.category, '') ~* %s)".format(a=alias)
        )
        params.extend([pattern, pattern, pattern])
    return where, params


def _deadline_utc_sql(column: str) -> str:
    """SQLite expression that normalizes a stored deadline to UTC."""
    return (
        f"datetime({column}, CASE WHEN instr({column}, '+') > 0 OR "
        f"instr({column}, 'Z') > 0 THEN '0 hours' ELSE '-5 hours' END)"
    )


def sqlite_status_predicates(
    status: str | None, *, now: datetime | None = None
) -> tuple[list[str], list[Any]]:
    """SQLite predicates for open / closing-soon / closed tenders."""
    status = normalize_status(status)
    if status is None:
        return [], []
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_iso = now.isoformat()
    deadline = _deadline_utc_sql("deadline")
    if status == "open":
        return [f"(deadline IS NULL OR {deadline} > datetime(?))"], [now_iso]
    if status == "closing":
        horizon = (now + timedelta(days=CLOSING_SOON_DAYS)).isoformat()
        return (
            [f"(deadline IS NOT NULL AND {deadline} > datetime(?)"
             f" AND {deadline} <= datetime(?))"],
            [now_iso, horizon],
        )
    # "closed" is kept accepted for old ?status=closed links, but expired
    # tenders are never shown, so it matches no rows instead of returning
    # the expired records.
    return ["0 = 1"], []
