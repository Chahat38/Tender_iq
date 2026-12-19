"""Database access for the analysis tables (SQLite and Postgres parity).

The heavy lifting stays in ``storage.py`` / ``storage_postgres.py`` so both
backends share one contract; this module only names the operations the
pipeline needs and keeps the JSON shape in one place.
"""

from __future__ import annotations

import json
from typing import Any


def save_status(
    storage: Any,
    opportunity_id: int,
    *,
    status: str,
    stage: str | None = None,
    error_message: str | None = None,
    research_session_id: str | None = None,
    research_expires_at: str | None = None,
    research_progress: str | None = None,
) -> None:
    """Record job stage and minimal session metadata for the UI."""
    storage.upsert_tender_analysis(
        opportunity_id,
        status=status,
        stage=stage,
        error_message=error_message,
        research_session_id=research_session_id,
        research_expires_at=research_expires_at,
        research_progress=research_progress,
    )


def save_result(
    storage: Any,
    opportunity_id: int,
    *,
    fingerprint: str,
    result: dict[str, Any],
    sources: dict[str, Any],
    provider: str | None,
    model: str | None,
    research_session_id: str | None = None,
    research_expires_at: str | None = None,
    research_progress: str | None = None,
) -> None:
    """Store the finished analysis (fields, minimal sources, fingerprint)."""
    storage.upsert_tender_analysis(
        opportunity_id,
        status="ready",
        stage="done",
        fingerprint=fingerprint,
        result=json.dumps(result),
        sources=json.dumps(sources),
        provider=provider,
        model=model,
        research_session_id=research_session_id,
        research_expires_at=research_expires_at,
        research_progress=research_progress,
    )


def cached_result(
    storage: Any, opportunity_id: int, fingerprint: str
) -> dict[str, Any] | None:
    """The stored analysis for this fingerprint, or None when stale/missing.

    The row's ``status`` is deliberately not checked: the pipeline marks
    the job ``running`` before this call, so the fingerprint and a stored
    result are what prove the cache is usable.
    """
    row = storage.get_tender_analysis(opportunity_id)
    if not row:
        return None
    if row.get("fingerprint") != fingerprint:
        return None
    result = row.get("result")
    if not result:
        return None
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return None
    return result if isinstance(result, dict) else None


def stored_sources(storage: Any, opportunity_id: int) -> dict[str, Any]:
    """The stored ``{"page_text": ..., "documents": [...]}`` source block."""
    row = storage.get_tender_analysis(opportunity_id)
    if not row:
        return {}
    sources = row.get("sources")
    if isinstance(sources, str):
        try:
            sources = json.loads(sources)
        except ValueError:
            return {}
    return sources if isinstance(sources, dict) else {}


def document_source_urls(
    storage: Any, opportunity_id: int
) -> dict[str, str]:
    """Map each stored document name to its original source URL."""
    urls: dict[str, str] = {}
    for document in storage.get_documents(opportunity_id):
        name = str(document.get("filename") or document.get("url") or "")
        url = str(document.get("url") or "")
        if not name or not url:
            continue
        urls[name] = url
        label = document.get("discovered_label")
        if label:
            urls.setdefault(str(label), url)
    return urls


def page_texts_from_documents(
    storage: Any, opportunity_id: int
) -> list[tuple[str, int, str]]:
    """(name, page, text) for every stored document page of this tender."""
    pages: list[tuple[str, int, str]] = []
    for document in storage.get_documents(opportunity_id):
        raw = document.get("page_texts")
        if not raw:
            continue
        try:
            items = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        name = str(document.get("filename") or document.get("url"))
        for item in items or []:
            if not isinstance(item, dict):
                continue
            try:
                number = int(item.get("page"))
            except (TypeError, ValueError):
                continue
            text = str(item.get("text") or "")
            if text:
                pages.append((name, number, text))
    return pages
