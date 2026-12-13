"""The on-demand pipeline: one tender, from source link to chat.

Stages, in order: discover -> fetch documents -> extract text ->
analyze with evidence -> ready. Each stage writes its state to
``tender_analyses`` so the API can show progress, and a failure leaves a
readable message instead of a traceback.

Only the stored ``source_url`` is used: the client sends an opportunity
id, never a URL.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from documents import sha256_hex
from storage_common import utc_now_iso

from . import store
from .analyze import SourcePage, analyze_sources
from .chat import answer_question
from .config import NOT_FOUND, AnalysisSettings
from .discover import DiscoveryError, discover
from .extract import extract_document
from .fetch_docs import fetch_candidate, source_family

logger = logging.getLogger(__name__)

TASK = "tender_analysis"
STAGE_DISCOVER = "discovering"
STAGE_DOCUMENTS = "fetching_documents"
STAGE_READ = "reading_documents"
STAGE_ANALYZE = "analyzing"
STAGE_DONE = "done"


def adapter_for(source_name: str | None) -> object | None:
    """The registered adapter for a source name, or None.

    Imported lazily: ``main`` pulls in every adapter, which the API does
    not otherwise need.
    """
    if not source_name:
        return None
    try:
        from main import ADAPTERS
        from registry import SOURCE_REGISTRY
    except Exception:  # noqa: BLE001 - a missing registry only skips the parser
        return None
    for key, spec in SOURCE_REGISTRY.items():
        if spec.source_name == source_name and key in ADAPTERS:
            try:
                return ADAPTERS[key]()
            except Exception:  # noqa: BLE001 - adapter construction is optional
                return None
    return None


def _fingerprint(page_text: str, documents: list[dict[str, Any]]) -> str:
    """Stable hash of the page text and the document bytes we read.

    Content hashes are only known after fetching, so the cache check runs
    after the fetch stage; it saves the model call, not the download.
    """
    parts = [page_text.strip()]
    for document in sorted(documents, key=lambda item: item.get("url") or ""):
        parts.append(
            f"{document.get('url')}|{document.get('content_hash') or document.get('status')}"
        )
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _document_name(url: str, label: str | None) -> str:
    """Human name for citations: the label, else the last URL path segment."""
    if label:
        return label
    return url.rstrip("/").rsplit("/", 1)[-1] or url


def analyze_opportunity(
    storage: Any,
    opportunity_id: int,
    *,
    adapter: object | None = None,
    client: object | None = None,
    settings: AnalysisSettings | None = None,
    transport: Any = None,
    force: bool = False,
    use_ocr: bool = True,
) -> dict[str, Any]:
    """Run every stage for one tender and return a report.

    Raises ``LookupError`` for an unknown id. Stage problems are stored
    as a failed analysis with a reason, and returned in the report.
    """
    settings = settings or AnalysisSettings.from_env()
    opportunity = storage.get_opportunity(opportunity_id)
    if opportunity is None:
        raise LookupError(f"opportunity {opportunity_id} not found")

    from .store import save_status

    save_status(storage, opportunity_id, status="running", stage=STAGE_DISCOVER)
    adapter = adapter if adapter is not None else adapter_for(opportunity.get("source_name"))

    try:
        discovery = discover(
            opportunity, adapter=adapter, client=client, settings=settings
        )
    except DiscoveryError as exc:
        save_status(
            storage, opportunity_id, status="failed", stage=STAGE_DISCOVER,
            error_message=exc.reason,
        )
        return {
            "opportunity_id": opportunity_id,
            "status": "failed",
            "stage": STAGE_DISCOVER,
            "error": exc.reason,
            "documents": [],
        }

    allowed = source_family(
        discovery.source_url,
        getattr(adapter, "base_url", None),
    ) | set(settings.extra_allowed_hosts)

    save_status(storage, opportunity_id, status="running", stage=STAGE_DOCUMENTS)
    http = client
    if http is None:
        from http_client import PoliteClient

        http = (getattr(adapter, "http", None) if adapter else None) or PoliteClient()

    documents: list[dict[str, Any]] = []
    for candidate in discovery.candidates[: settings.max_documents]:
        result = fetch_candidate(
            candidate, allowed_hosts=allowed, client=http, settings=settings
        )
        name = _document_name(result.final_url or candidate.url, candidate.label)
        content_hash = sha256_hex(result.data) if result.data else None
        entry: dict[str, Any] = {
            "url": candidate.url,
            "label": candidate.label,
            "kind": candidate.kind,
            "reason": candidate.reason,
            "name": name,
            "status": result.status,
            "status_reason": result.reason,
            "mime_type": result.mime_type,
            "byte_size": result.byte_size,
            "content_hash": content_hash,
            "pages": [],
        }
        if result.ok and result.data is not None:
            extracted = extract_document(
                result.data,
                result.mime_type,
                settings=settings,
                ocr=None if use_ocr else (lambda *_args: ("", None)),
                use_ocr=use_ocr,
            )
            entry["extraction_status"] = extracted.status
            entry["extraction_reason"] = extracted.reason
            if extracted.status == "ok":
                entry["pages"] = [
                    {"page": page.page_number, "text": page.text}
                    for page in extracted.pages
                ]
                entry["method"] = extracted.method
        documents.append(entry)
        storage.record_discovered_document(
            opportunity_id,
            url=candidate.url,
            label=candidate.label,
            mime_type=result.mime_type,
            status=result.status,
            reason=result.reason,
            byte_size=result.byte_size,
            content_hash=content_hash,
            fetched_at=utc_now_iso(),
            extraction_status=entry.get("extraction_status"),
            extracted_text="\n".join(page["text"] for page in entry["pages"]) or None,
            page_count=len(entry["pages"]) or None,
            extraction_method=entry.get("method"),
            page_texts=json.dumps(
                [
                    {"page": page["page"], "text": page["text"][:20_000]}
                    for page in entry["pages"]
                ]
            )
            if entry["pages"]
            else None,
        )

    fingerprint = _fingerprint(discovery.text, documents)
    if not force:
        cached = store.cached_result(storage, opportunity_id, fingerprint)
        if cached is not None:
            cached["cached"] = True
            cached["documents"] = documents
            return cached

    save_status(storage, opportunity_id, status="running", stage=STAGE_ANALYZE)
    sources: list[SourcePage] = [("Tender page", 1, discovery.text)]
    for document in documents:
        for page in document["pages"]:
            sources.append((document["name"], page["page"], page["text"]))

    result, answer = analyze_sources(
        sources, discovery.fields, transport=transport
    )
    if answer is not None:
        storage.insert_analysis_run(
            TASK,
            provider=answer.provider,
            model=answer.model,
            prompt_version=result.prompt_version,
            duration_ms=answer.duration_ms,
            tokens=answer.tokens,
            status="ok",
            opportunity_id=opportunity_id,
            created_at=utc_now_iso(),
        )
    elif result.provider == "deterministic":
        storage.insert_analysis_run(
            TASK,
            provider="deterministic",
            model=result.model,
            prompt_version=result.prompt_version,
            duration_ms=0,
            tokens=0,
            status="fallback",
            opportunity_id=opportunity_id,
            created_at=utc_now_iso(),
        )

    sources_block = {
        "page_text": discovery.text,
        "page_url": discovery.final_url,
        "fields": [list(pair) for pair in discovery.fields],
        "notes": discovery.notes,
        "documents": [
            {
                "name": document["name"],
                "url": document["url"],
                "status": document["status"],
                "status_reason": document["status_reason"],
                "mime_type": document["mime_type"],
                "byte_size": document["byte_size"],
                "label": document["label"],
                "kind": document["kind"],
                "extraction_status": document.get("extraction_status"),
            }
            for document in documents
        ],
    }
    store.save_result(
        storage,
        opportunity_id,
        fingerprint=fingerprint,
        result=result.to_json(),
        sources=sources_block,
        provider=result.provider,
        model=result.model,
    )

    return {
        "opportunity_id": opportunity_id,
        "status": "ready",
        "stage": STAGE_DONE,
        "cached": False,
        "source_url": discovery.source_url,
        "page_url": discovery.final_url,
        "summary": result.fields.get("summary", {}).get("value") or NOT_FOUND,
        "fields": result.fields,
        "notes": [*discovery.notes, *result.notes],
        "documents": documents,
        "provider": result.provider,
        "model": result.model,
        "fingerprint": fingerprint,
        "analyzed_at": utc_now_iso(),
    }


def tender_chat(
    storage: Any,
    opportunity_id: int,
    question: str,
    *,
    transport: Any = None,
    history_limit: int = 20,
) -> dict[str, Any]:
    """Answer one question about a tender from its stored pages."""
    sources = store.stored_sources(storage, opportunity_id)
    page_texts = store.page_texts_from_documents(storage, opportunity_id)
    page_text = str(sources.get("page_text") or "")
    if page_text:
        page_texts.insert(0, ("Tender page", 1, page_text))

    storage.add_tender_chat_message(
        opportunity_id, role="user", message=question, citations=None,
        created_at=utc_now_iso(),
    )
    if not page_texts:
        result = {
            "answer": NOT_FOUND,
            "citations": [],
            "retrieved": [],
            "reason": "this tender has not been analyzed yet",
        }
    else:
        result = answer_question(question, page_texts, transport=transport)

    storage.add_tender_chat_message(
        opportunity_id,
        role="assistant",
        message=str(result.get("answer") or NOT_FOUND),
        citations=json.dumps(result.get("citations") or []),
        created_at=utc_now_iso(),
    )
    result["history"] = storage.list_tender_chat_messages(
        opportunity_id, limit=history_limit
    )
    return result
