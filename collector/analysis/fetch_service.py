"""Staged on-demand fetch: source page -> details -> documents -> index.

Every stage is short and idempotent so a serverless request can run one
stage under 25 seconds:

* ``start_fetch`` reads the tender's stored ``source_url``, reads the
  detail fields, saves them, and lists document candidates;
* ``fetch_document_for_run`` downloads exactly one candidate, stores its
  bytes content-addressed, extracts pages, and records its status;
* ``finish_fetch`` indexes every stored page for chat and runs the
  grounded analysis.

State lives in ``opportunity_fetch_runs`` (SQLite and Postgres), never in
process memory. All network reads go through the existing
:class:`http_client.PoliteClient` and the SSRF guards in
:mod:`analysis.fetch_docs`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from documents import (
    DOCUMENTS_DIR,
    guess_mime,
    save_bytes,
    sha256_hex,
)
from storage_common import utc_now_iso

from .analyze import SourcePage, analyze_sources
from .chat import build_chunks
from .config import NOT_FOUND, AnalysisSettings
from .details import extract_detail_fields, plan_opportunity_changes
from .discover import DocumentCandidate, discover, linked_documents
from .extract import extract_document
from .fetch_docs import (
    STATUS_OK,
    fetch_candidate,
    source_family,
    status_label,
    status_slug,
)
from .pipeline import TASK, _document_name, adapter_for
from .store import save_result

logger = logging.getLogger(__name__)

#: A finished run is reused for this long unless ``force`` is true.
FETCH_CACHE_SECONDS = 600

#: Older "running" rows are treated as abandoned (concurrency guard).
FETCH_RUN_STALE_SECONDS = 900


def _cache_seconds() -> int:
    raw = os.environ.get("TENDERSCOUT_FETCH_CACHE_SECONDS", str(FETCH_CACHE_SECONDS))
    try:
        return max(0, int(raw))
    except ValueError:
        return FETCH_CACHE_SECONDS


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _warnings_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw if item]
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return [str(raw)]
    if isinstance(parsed, list):
        return [str(item) for item in parsed if item]
    return [str(parsed)]


def _stored_warnings(warnings: list[str]) -> str | None:
    return json.dumps(warnings) if warnings else None


def _candidate_payload(index: int, item: dict[str, Any]) -> dict[str, Any]:
    return {
        "index": index,
        "url": item.get("url"),
        "label": item.get("label"),
        "kind": item.get("kind"),
        "reason": item.get("reason"),
    }


def _candidate_dict(candidate: DocumentCandidate) -> dict[str, Any]:
    return {
        "url": candidate.url,
        "label": candidate.label,
        "kind": candidate.kind,
        "reason": candidate.reason,
    }


def document_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Public view of one stored document row."""
    root = Path(os.environ.get("TENDERSCOUT_DOCUMENTS_DIR") or DOCUMENTS_DIR)
    relative = row.get("storage_path")
    stored = bool(relative) and (root / str(relative)).is_file()
    return {
        "id": row.get("id"),
        "url": row.get("url"),
        "filename": row.get("filename"),
        "mime_type": row.get("mime_type"),
        "byte_size": row.get("byte_size"),
        "content_hash": row.get("content_hash"),
        "storage_path": row.get("storage_path"),
        "fetched_at": row.get("fetched_at"),
        "extraction_status": row.get("extraction_status"),
        "extraction_method": row.get("extraction_method"),
        "page_count": row.get("page_count"),
        "discovered_label": row.get("discovered_label"),
        "access_status": row.get("access_status"),
        "access_reason": row.get("access_reason"),
        "warnings": _warnings_list(row.get("warnings")),
        "duplicate_of": row.get("duplicate_of"),
        "discovered_at": row.get("discovered_at"),
        "stored": stored,
    }


def _public_documents(storage: Any, opportunity_id: int) -> list[dict[str, Any]]:
    root = Path(os.environ.get("TENDERSCOUT_DOCUMENTS_DIR") or DOCUMENTS_DIR)
    payloads: list[dict[str, Any]] = []
    for row in storage.get_documents(opportunity_id):
        item = document_payload(row)
        relative = row.get("storage_path")
        item["stored"] = bool(relative) and (root / str(relative)).is_file()
        payloads.append(item)
    return payloads


def _refine_mime(data: bytes, mime_type: str | None) -> str:
    """Tell XLSX from DOCX (both are ZIP files) by their inner folders."""
    if mime_type and "spreadsheetml" in mime_type:
        return mime_type
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(BytesIO(data)) as archive:
                names = archive.namelist()
        except Exception:  # noqa: BLE001 - not a readable zip
            names = []
        if any(name.startswith("xl/") for name in names):
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if any(name.startswith("word/") for name in names):
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return mime_type or "application/octet-stream"


def _human_reason(slug: str, reason: str | None) -> str:
    fallback = {
        "blocked_robots": "The site's robots.txt does not allow this file.",
        "login_required": "The source requires a login to download this file.",
        "captcha_gated": "The source shows a captcha challenge. Open it in a browser.",
        "too_large": "The file is larger than the configured size limit.",
        "timeout": "The download timed out.",
        "unsupported": "This file type is not supported.",
        "error": "The file could not be downloaded.",
    }.get(slug, "The file could not be downloaded.")
    detail = (reason or "").strip()
    if not detail:
        return fallback
    if detail.startswith(("HTTP ", "http", "the ")):
        return f"{fallback} ({detail})"
    return f"{fallback} ({detail})"


def _files_fingerprint(page_text: str, documents: list[dict[str, Any]]) -> str:
    parts = [page_text.strip()]
    for row in sorted(documents, key=lambda item: str(item.get("url") or "")):
        parts.append(
            f"{row.get('url')}|{row.get('content_hash') or row.get('access_status') or row.get('extraction_status')}"
        )
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _run_candidates(run: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in _json_list(run.get("candidates")) if isinstance(item, dict)]


def _run_results(run: dict[str, Any]) -> dict[str, Any]:
    return _json_dict(run.get("results"))


def _run_details(storage: Any, opportunity_id: int, run: dict[str, Any]) -> list[dict[str, Any]]:
    stored = storage.get_opportunity_detail_fields(opportunity_id)
    if stored:
        return stored
    return [item for item in _json_list(run.get("details")) if isinstance(item, dict)]


def _gate_from_results(results: dict[str, Any]) -> dict[str, Any] | None:
    gate = results.get("__gate__")
    return gate if isinstance(gate, dict) else None


def _http_client(client: Any, adapter: object | None) -> Any:
    if client is not None:
        return client
    adapter_http = getattr(adapter, "http", None) if adapter else None
    if adapter_http is not None:
        return adapter_http
    from http_client import PoliteClient

    return PoliteClient()


def start_fetch(
    storage: Any,
    opportunity_id: int,
    *,
    force: bool = False,
    client: Any = None,
    adapter: object | None = None,
    settings: AnalysisSettings | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Stage 1: read the source page, save details, list candidates."""
    settings = settings or AnalysisSettings.from_env()
    opportunity = storage.get_opportunity(opportunity_id)
    if opportunity is None:
        raise LookupError(f"opportunity {opportunity_id} not found")
    now_text = now_iso or utc_now_iso()
    now = _parse_iso(now_iso) if now_iso else _utc_now()
    if now is None:
        now = _utc_now()

    if not force:
        latest = storage.latest_completed_fetch_run(opportunity_id)
        finished = _parse_iso(latest.get("finished_at")) if latest else None
        cache_seconds = _cache_seconds()
        if (
            latest is not None
            and finished is not None
            and cache_seconds > 0
            and (now - finished).total_seconds() < cache_seconds
        ):
            results = _run_results(latest)
            gate = _gate_from_results(results)
            candidates = _run_candidates(latest)
            return {
                "run_id": latest.get("id"),
                "opportunity_id": opportunity_id,
                "cached": True,
                "candidates": [
                    _candidate_payload(index, item)
                    for index, item in enumerate(candidates)
                ],
                "details": _run_details(storage, opportunity_id, latest),
                "documents": _public_documents(storage, opportunity_id),
                "last_fetched_at": latest.get("finished_at"),
                "access_status": (gate or {}).get("status"),
                "access_reason": (gate or {}).get("reason"),
            }

    adapter = adapter if adapter is not None else adapter_for(opportunity.get("source_name"))
    discovery = discover(
        opportunity, adapter=adapter, client=client, settings=settings
    )
    page_url = discovery.final_url or discovery.source_url
    details = extract_detail_fields(discovery.html, page_url, fetched_at=now_text)
    if details:
        storage.replace_opportunity_detail_fields(opportunity_id, details)
    changes = plan_opportunity_changes(opportunity, details) if details else {}
    updated = (
        storage.apply_opportunity_detail_updates(
            opportunity_id, changes, update_type="detail_refresh", detected_at=now_text
        )
        if changes
        else []
    )

    candidates = [_candidate_dict(candidate) for candidate in discovery.candidates]
    run_id = uuid.uuid4().hex
    results: dict[str, Any] = {}
    if discovery.access_status:
        results["__gate__"] = {
            "status": discovery.access_status,
            "reason": discovery.access_reason,
        }
    storage.create_fetch_run(
        run_id,
        opportunity_id,
        page_url=page_url,
        page_text=discovery.text,
        candidates=candidates,
        details=details,
        status="running",
        created_at=now_text,
    )
    if results:
        storage.update_fetch_run(run_id, results=results)
    return {
        "run_id": run_id,
        "opportunity_id": opportunity_id,
        "cached": False,
        "candidates": [
            _candidate_payload(index, item) for index, item in enumerate(candidates)
        ],
        "details": details,
        "documents": _public_documents(storage, opportunity_id),
        "last_fetched_at": now_text,
        "updated": updated,
        "access_status": discovery.access_status,
        "access_reason": discovery.access_reason,
        "notes": list(discovery.notes),
    }


def _validate_run(storage: Any, opportunity_id: int, run_id: str) -> dict[str, Any]:
    run = storage.get_fetch_run(run_id)
    if run is None or int(run.get("opportunity_id") or 0) != opportunity_id:
        raise LookupError("fetch run not found")
    return run


def fetch_document_for_run(
    storage: Any,
    opportunity_id: int,
    run_id: str,
    candidate_index: int,
    *,
    client: Any = None,
    adapter: object | None = None,
    settings: AnalysisSettings | None = None,
    documents_dir: Path | str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Stage 2: fetch and store one candidate file (idempotent)."""
    settings = settings or AnalysisSettings.from_env()
    opportunity = storage.get_opportunity(opportunity_id)
    if opportunity is None:
        raise LookupError(f"opportunity {opportunity_id} not found")
    run = _validate_run(storage, opportunity_id, run_id)
    candidates = _run_candidates(run)
    results = _run_results(run)
    key = str(candidate_index)
    if key in results and isinstance(results[key], dict):
        cached = dict(results[key])
        cached["run_id"] = run_id
        cached["total_candidates"] = len(candidates)
        cached["candidates"] = [
            _candidate_payload(index, item) for index, item in enumerate(candidates)
        ]
        cached["cached"] = True
        return cached
    if candidate_index < 0 or candidate_index >= len(candidates):
        raise IndexError("candidate index out of range")

    adapter = adapter if adapter is not None else adapter_for(opportunity.get("source_name"))
    item = candidates[candidate_index]
    candidate = DocumentCandidate(
        url=str(item.get("url") or ""),
        label=item.get("label"),
        kind=str(item.get("kind") or "file"),
        reason=str(item.get("reason") or ""),
    )
    allowed = (
        source_family(
            str(opportunity.get("source_url") or ""),
            getattr(adapter, "base_url", None) if adapter else None,
        )
        | source_family(str(run.get("page_url") or ""), None)
        | set(settings.extra_allowed_hosts)
    )
    http = _http_client(client, adapter)
    now_text = now_iso or utc_now_iso()
    result = fetch_candidate(
        candidate, allowed_hosts=allowed, client=http, settings=settings
    )
    slug = status_slug(result.status)
    entry: dict[str, Any] = {
        "run_id": run_id,
        "candidate_index": candidate_index,
        "url": candidate.url,
        "label": candidate.label,
        "kind": candidate.kind,
        "status": slug,
        "status_label": status_label(slug),
        "status_reason": result.reason,
        "mime_type": result.mime_type,
        "byte_size": result.byte_size,
        "content_hash": None,
        "page_count": None,
        "extraction_method": None,
        "extraction_status": None,
        "warnings": [],
        "duplicate_of": None,
        "document_id": None,
        "added_candidates": [],
        "cached": False,
    }
    filename = _document_name(candidate.url, candidate.label)
    if result.ok and result.data is not None:
        data = result.data
        digest = sha256_hex(data)
        mime = _refine_mime(
            data, result.mime_type or guess_mime(data, filename, None)
        )
        root = Path(
            documents_dir
            or os.environ.get("TENDERSCOUT_DOCUMENTS_DIR")
            or DOCUMENTS_DIR
        )
        relative = save_bytes(data, digest, root)
        extracted = extract_document(data, mime, settings=settings)
        pages = [
            {"page": page.page_number, "text": page.text[:20_000]}
            for page in extracted.pages
        ]
        warnings = list(extracted.warnings)
        if extracted.status != STATUS_OK:
            warnings.append(extracted.reason or extracted.status)
        if mime.startswith(("text/html", "application/xhtml")):
            html = data.decode("utf-8", errors="replace")
            known = {str(entry_item.get("url")) for entry_item in candidates}
            for nested in linked_documents(html, result.final_url or candidate.url):
                if nested.url in known:
                    continue
                known.add(nested.url)
                candidates.append(_candidate_dict(nested))
                entry["added_candidates"].append(
                    _candidate_payload(len(candidates) - 1, candidates[-1])
                )
        duplicate_of = None
        for row in storage.get_documents(opportunity_id):
            if row.get("url") == candidate.url:
                continue
            if row.get("content_hash") == digest:
                duplicate_of = row.get("url")
                break
        if duplicate_of is None:
            for other_key, other in results.items():
                if (
                    other_key.isdigit()
                    and isinstance(other, dict)
                    and other.get("content_hash") == digest
                    and other.get("url") != candidate.url
                ):
                    duplicate_of = other.get("url")
                    break
        text_body = "\n".join(page["text"] for page in pages) or None
        page_texts = json.dumps(pages) if pages else None
        document_id = storage.record_discovered_document(
            opportunity_id,
            url=candidate.url,
            label=filename,
            mime_type=mime,
            status=STATUS_OK,
            reason=None,
            byte_size=len(data),
            content_hash=digest,
            fetched_at=now_text,
            extraction_status=extracted.status,
            extracted_text=text_body,
            page_count=len(pages) or None,
            extraction_method=extracted.method,
            page_texts=page_texts,
            storage_path=relative,
            warnings=_stored_warnings(warnings),
            duplicate_of=duplicate_of,
        )
        entry.update(
            {
                "mime_type": mime,
                "byte_size": len(data),
                "content_hash": digest,
                "page_count": len(pages) or None,
                "extraction_method": extracted.method,
                "extraction_status": extracted.status,
                "warnings": warnings,
                "duplicate_of": duplicate_of,
                "document_id": document_id,
                "document": document_payload(
                    storage.get_document(document_id) or {}
                ),
            }
        )
    else:
        entry["status_reason"] = _human_reason(slug, result.reason)
        document_id = storage.record_discovered_document(
            opportunity_id,
            url=candidate.url,
            label=filename,
            mime_type=result.mime_type,
            status=slug,
            reason=entry["status_reason"],
            byte_size=result.byte_size,
            content_hash=None,
            fetched_at=now_text,
            extraction_status=None,
            extracted_text=None,
            page_count=None,
            extraction_method=None,
            page_texts=None,
        )
        entry["document_id"] = document_id
        entry["document"] = document_payload(
            storage.get_document(document_id) or {}
        )

    results[key] = entry
    storage.update_fetch_run(run_id, candidates=candidates, results=results)
    entry["total_candidates"] = len(candidates)
    entry["candidates"] = [
        _candidate_payload(index, candidate_item)
        for index, candidate_item in enumerate(candidates)
    ]
    return entry


def finish_fetch(
    storage: Any,
    opportunity_id: int,
    run_id: str,
    *,
    transport: Any = None,
    settings: AnalysisSettings | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Stage 3: index stored pages for chat and run the analysis."""
    settings = settings or AnalysisSettings.from_env()
    opportunity = storage.get_opportunity(opportunity_id)
    if opportunity is None:
        raise LookupError(f"opportunity {opportunity_id} not found")
    run = _validate_run(storage, opportunity_id, run_id)
    results = _run_results(run)
    gate = _gate_from_results(results)
    details = _run_details(storage, opportunity_id, run)
    documents = _public_documents(storage, opportunity_id)
    if run.get("status") == "complete":
        return {
            "run_id": run_id,
            "opportunity_id": opportunity_id,
            "status": "complete",
            "cached": True,
            "details": details,
            "documents": documents,
            "last_fetched_at": run.get("finished_at"),
            "access_status": (gate or {}).get("status"),
            "access_reason": (gate or {}).get("reason"),
            "analysis_status": (storage.get_tender_analysis(opportunity_id) or {}).get(
                "status"
            ),
        }
    now_text = now_iso or utc_now_iso()
    if gate:
        storage.update_fetch_run(
            run_id, status="complete", details=details, finished_at=now_text
        )
        return {
            "run_id": run_id,
            "opportunity_id": opportunity_id,
            "status": "complete",
            "cached": False,
            "details": details,
            "documents": documents,
            "last_fetched_at": now_text,
            "access_status": gate.get("status"),
            "access_reason": gate.get("reason"),
            "analysis_status": None,
            "summary": NOT_FOUND,
            "fields": {},
        }

    page_text = str(run.get("page_text") or "")
    page_url = str(run.get("page_url") or opportunity.get("source_url") or "")
    source_urls: dict[str, str] = {"Tender page": page_url}
    source_pages: list[SourcePage] = []
    if page_text:
        source_pages.append(("Tender page", 1, page_text))
    for document in storage.get_documents(opportunity_id):
        pages_raw = _json_list(document.get("page_texts"))
        page_rows = [
            (int(item.get("page") or 1), str(item.get("text") or ""))
            for item in pages_raw
            if isinstance(item, dict) and item.get("text")
        ]
        if not page_rows:
            continue
        name = _document_name(
            str(document.get("url") or ""),
            str(document.get("filename") or document.get("discovered_label") or ""),
        )
        source_urls[name] = str(document.get("url") or "")
        for number, text in page_rows:
            source_pages.append((name, number, text))
        pieces = build_chunks(
            [(name, number, text) for number, text in page_rows]
        )
        chunk_rows = [
            {
                "chunk_index": index,
                "page": piece.page,
                "text": piece.text,
                "content_hash": sha256_hex(piece.text.encode("utf-8")),
                "embedding": None,
            }
            for index, piece in enumerate(pieces)
        ]
        storage.replace_tender_document_chunks(
            opportunity_id,
            int(document["id"]),
            document_name=name,
            source_url=str(document.get("url") or page_url),
            chunks=chunk_rows,
            embedding_model=None,
            created_at=now_text,
        )

    fields = [
        (str(row.get("label") or ""), str(row.get("value") or ""))
        for row in details
        if row.get("label") and row.get("value")
    ]
    fingerprint = _files_fingerprint(page_text, documents)
    provider = "deterministic"
    model = "deterministic-v1"
    result_json: dict[str, Any] = {"fields": {}}
    notes: list[str] = ["Fetched on user request"]
    if source_pages:
        result, answer = analyze_sources(
            source_pages,
            fields,
            transport=transport,
            source_urls=source_urls,
            max_prompt_chars=settings.max_prompt_chars,
        )
        provider, model = result.provider, result.model
        result_json = result.to_json()
        notes.extend(result.notes)
        try:
            storage.insert_analysis_run(
                TASK,
                provider=result.provider,
                model=result.model,
                prompt_version=result.prompt_version,
                duration_ms=answer.duration_ms if answer else 0,
                tokens=answer.tokens if answer else 0,
                status="ok" if answer is not None else "fallback",
                opportunity_id=opportunity_id,
                created_at=now_text,
            )
        except Exception:  # noqa: BLE001 - journal is best effort
            logger.warning("could not journal analysis run", exc_info=True)
    sources_block = {
        "page_text": page_text or None,
        "page_url": page_url,
        "fields": [[label, value] for label, value in fields],
        "notes": notes,
        "research": {},
        "documents": [
            {
                "name": doc.get("filename") or doc.get("url"),
                "url": doc.get("url"),
                "status": doc.get("access_status") or doc.get("extraction_status"),
                "status_reason": doc.get("access_reason"),
                "mime_type": doc.get("mime_type"),
                "byte_size": doc.get("byte_size"),
                "label": doc.get("discovered_label"),
                "kind": "file",
                "extraction_status": doc.get("extraction_status"),
                "content_hash": doc.get("content_hash"),
                "page_count": doc.get("page_count"),
                "warnings": doc.get("warnings") or [],
                "duplicate_of": doc.get("duplicate_of"),
            }
            for doc in documents
        ],
    }
    save_result(
        storage,
        opportunity_id,
        fingerprint=fingerprint,
        result=result_json,
        sources=sources_block,
        provider=provider,
        model=model,
    )
    storage.update_fetch_run(
        run_id,
        status="complete",
        details=details,
        results=results,
        finished_at=now_text,
    )
    summary_field = (result_json.get("fields") or {}).get("summary") or {}
    summary = (
        summary_field.get("value")
        if isinstance(summary_field, dict)
        else summary_field
    ) or NOT_FOUND
    return {
        "run_id": run_id,
        "opportunity_id": opportunity_id,
        "status": "complete",
        "cached": False,
        "details": details,
        "documents": _public_documents(storage, opportunity_id),
        "last_fetched_at": now_text,
        "access_status": None,
        "access_reason": None,
        "analysis_status": "ready",
        "summary": summary,
        "fields": result_json.get("fields") or {},
        "notes": notes,
    }


def cached_fetch_status(storage: Any, opportunity_id: int) -> dict[str, Any]:
    """Lightweight status read for one tender's last fetch run."""
    latest = storage.latest_completed_fetch_run(opportunity_id)
    if latest is None:
        return {"last_fetched_at": None, "cached": False}
    return {"last_fetched_at": latest.get("finished_at"), "cached": True}


__all__ = [
    "FETCH_CACHE_SECONDS",
    "FETCH_RUN_STALE_SECONDS",
    "DOCUMENTS_DIR",
    "cached_fetch_status",
    "document_payload",
    "fetch_document_for_run",
    "finish_fetch",
    "start_fetch",
    "status_slug",
]
