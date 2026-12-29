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
from datetime import datetime, timedelta, timezone
from typing import Any

from documents import sha256_hex
from storage_common import utc_now_iso

from . import store
from .analyze import SourcePage, analyze_sources
from .chat import Chunk, answer_question, build_chunks
from .config import NOT_FOUND, AnalysisSettings
from .discover import DiscoveryError, discover
from .embeddings import embed_texts
from .errors import AnalysisCancelled
from .extract import extract_document
from .fetch_docs import source_family
from .providers import ProviderError, ProviderSettings, embedding_settings_from_env
from .relevance import prioritize_documents
from .research import research_tender
from .session import (
    ResearchSession,
    SessionChunk,
    SessionExpiredError,
    default_session_manager,
)

logger = logging.getLogger(__name__)


def _check_cancelled(event: Any | None) -> None:
    """Stop cooperatively at a safe checkpoint, never mid-fetch."""
    if event is not None and getattr(event, "is_set", lambda: False)():
        raise AnalysisCancelled("analysis cancelled by user")


TASK = "tender_analysis"
TASK_CHAT = "tender_chat"
STAGE_DISCOVER = "discovering"
STAGE_DOCUMENTS = "fetching_documents"
STAGE_READ = "reading_documents"
STAGE_EMBED = "embedding_documents"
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


_GENERIC_DOCUMENT_LABELS = frozenset(
    {
        "download",
        "download document",
        "download pdf",
        "view",
        "view document",
        "open document",
        "click here",
    }
)


def _document_name(url: str, label: str | None) -> str:
    """Human name for citations: the label, else the last URL path segment.

    Generic labels such as "Download Document" are replaced by the file
    name from the URL so citations say which attachment they came from.
    """
    clean = (label or "").strip()
    if clean and clean.lower() not in _GENERIC_DOCUMENT_LABELS:
        return clean
    name = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return name or clean or url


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
    temporary: bool = False,
    session_manager: Any = None,
    research_transport: Any = None,
    research_provider_settings: ProviderSettings | None = None,
    cancel_event: Any | None = None,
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

    stale_before = (
        datetime.now(timezone.utc) - timedelta(seconds=settings.lock_seconds)
    ).isoformat()
    claim = getattr(storage, "claim_tender_analysis", None)
    if claim is not None and not claim(opportunity_id, stale_before=stale_before):
        return {
            "opportunity_id": opportunity_id,
            "status": "running",
            "stage": None,
            "skipped": True,
            "documents": [],
        }
    manager = session_manager or (default_session_manager() if temporary else None)
    session: ResearchSession | None = None
    if temporary and manager is not None:
        session = manager.create(
            opportunity_id, source_url=str(opportunity.get("source_url") or "")
        )
        session.progress = {"stage": STAGE_DISCOVER, "status": "running"}
        save_status(
            storage,
            opportunity_id,
            status="running",
            stage=STAGE_DISCOVER,
            research_session_id=session.session_id,
            research_expires_at=session.expires_at,
            research_progress=json.dumps(session.progress),
        )
    else:
        save_status(storage, opportunity_id, status="running", stage=STAGE_DISCOVER)
    adapter = adapter if adapter is not None else adapter_for(opportunity.get("source_name"))
    _check_cancelled(cancel_event)

    try:
        discovery = discover(
            opportunity, adapter=adapter, client=client, settings=settings
        )
    except DiscoveryError as exc:
        if session is not None:
            session.progress = {"stage": STAGE_DISCOVER, "status": "failed"}
            if manager is not None:
                manager.save(session, touch=False)
            save_status(
                storage,
                opportunity_id,
                status="failed",
                stage=STAGE_DISCOVER,
                error_message=exc.reason,
                research_session_id=session.session_id,
                research_expires_at=session.expires_at,
                research_progress=json.dumps(session.progress),
            )
        else:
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

    # Official API metadata is evidence too. World Bank detail pages often
    # have no tender text or documents, so keep the stored notice text in
    # the discovery corpus for analysis and chat.
    from dataclasses import replace

    stored_description = str(opportunity.get("description") or "").strip()
    if stored_description:
        page_text = str(discovery.text or "").strip()
        if stored_description not in page_text:
            combined = (
                page_text + "\n\n" + stored_description
                if page_text
                else stored_description
            )
            discovery = replace(discovery, text=combined)

    # World Bank notices are structured API/web evidence, often without
    # PDFs. Index normalized notice sections as first-class chunks and add
    # the same text to the discovery corpus so analysis sees it too.
    from .world_bank import (
        build_notice_sections,
        index_world_bank_notice,
        is_world_bank_opportunity,
        normalize_world_bank_notice,
    )

    if is_world_bank_opportunity(opportunity):
        existing_doc_urls = [
            str(row.get("url"))
            for row in storage.get_documents(opportunity_id)
            if row.get("url")
        ]
        wb_result = index_world_bank_notice(
            storage,
            opportunity,
            client=client,
            transport=transport,
            fetch_web="auto",
            existing_document_urls=existing_doc_urls,
        )
        normalized = normalize_world_bank_notice(opportunity)
        wb_text = "\n\n".join(
            section["text"] for section in build_notice_sections(normalized)
        ).strip()
        if wb_text:
            page_text = str(discovery.text or "").strip()
            if wb_text not in page_text:
                combined = (
                    page_text + "\n\n" + wb_text if page_text else wb_text
                )
                discovery = replace(discovery, text=combined)
        if session is not None and wb_result.get("chunks"):
            for row in storage.get_tender_document_chunks(opportunity_id):
                if row.get("source_type") not in (
                    "world_bank_api",
                    "world_bank_web",
                ):
                    continue
                embedding = row.get("embedding")
                if isinstance(embedding, str):
                    try:
                        embedding = json.loads(embedding)
                    except ValueError:
                        embedding = None
                session.chunks.append(
                    SessionChunk(
                        document=str(row.get("document_name") or ""),
                        page=int(row.get("page") or 1),
                        text=str(row.get("text") or ""),
                        source_url=row.get("source_url"),
                        embedding=embedding
                        if isinstance(embedding, list)
                        else None,
                        section=row.get("section"),
                        source_type=row.get("source_type"),
                        field_name=row.get("field_name"),
                        notice_reference=row.get("notice_reference"),
                        official_source_url=row.get("official_source_url"),
                    )
                )

    allowed = source_family(
        discovery.source_url,
        getattr(adapter, "base_url", None),
    ) | set(settings.extra_allowed_hosts)

    save_status(storage, opportunity_id, status="running", stage=STAGE_DOCUMENTS)
    http = client
    if http is None:
        from http_client import PoliteClient

        http = (getattr(adapter, "http", None) if adapter else None) or PoliteClient()

    if session is not None:
        session.source_url = discovery.source_url
        session.page_url = discovery.final_url
        session.page_text = discovery.text
        session.progress = {
            "stage": STAGE_DOCUMENTS,
            "status": "running",
            "pages_discovered": 0,
            "documents_discovered": len(discovery.candidates),
            "documents_processed": 0,
            "tables_extracted": 0,
            "errors": [],
        }
        if manager is not None:
            manager.save(session)
        save_status(
            storage,
            opportunity_id,
            status="running",
            stage=STAGE_DOCUMENTS,
            research_session_id=session.session_id,
            research_expires_at=session.expires_at,
            research_progress=json.dumps(session.progress),
        )

    _check_cancelled(cancel_event)
    research = research_tender(
        opportunity,
        discovery,
        client=http,
        settings=settings,
        allowed_hosts=allowed,
        transport=research_transport,
        extractor=extract_document,
        use_ocr=use_ocr,
        cancel_event=cancel_event,
        provider_settings=research_provider_settings,
    )
    evidence_pages: list[SourcePage] = list(research.pages) or [
        ("Tender page", 1, discovery.text)
    ]
    page_source_urls: dict[str, str] = dict(research.page_sources) or {
        "Tender page": discovery.final_url or discovery.source_url
    }
    research_notes = list(research.notes)
    if research.agent_mode != "deterministic":
        research_notes.append(
            f"research mode: {research.agent_mode}"
            + (f" ({research.provider}/{research.model})" if research.provider else "")
        )
    prefetched_documents = research.documents

    existing_documents = {
        row["url"]: row for row in storage.get_documents(opportunity_id)
    }
    chunks_reader = getattr(storage, "get_tender_document_chunks", None)
    existing_chunks: dict[int, list[dict[str, Any]]] = {}
    if chunks_reader is not None:
        for row in chunks_reader(opportunity_id):
            existing_chunks.setdefault(int(row["document_id"]), []).append(row)

    embed_settings = embedding_settings_from_env()
    embedding_model = embed_settings.model if embed_settings is not None else None
    documents: list[dict[str, Any]] = []
    save_status(storage, opportunity_id, status="running", stage=STAGE_READ)
    research_candidates = prioritize_documents(
        research.candidates or discovery.candidates,
        title=str(opportunity.get("title") or ""),
        page_text=discovery.text,
    )
    queue = [
        candidate
        for candidate in research_candidates
        if candidate.url in prefetched_documents
    ][: settings.max_documents]
    for candidate in queue:
        entry: dict[str, Any] = dict(prefetched_documents[candidate.url])
        entry["pages"] = list(entry.get("pages") or [])
        name = str(entry.get("name") or _document_name(candidate.url, candidate.label))
        content_hash = entry.get("content_hash")
        existing = None if temporary else existing_documents.get(candidate.url)
        same_document = bool(
            existing
            and content_hash
            and existing.get("content_hash") == content_hash
            and existing.get("page_texts")
        )
        if same_document:
            try:
                raw_pages = json.loads(str(existing.get("page_texts")))
            except (TypeError, ValueError):
                raw_pages = []
            pages = [
                {"page": int(item["page"]), "text": str(item.get("text") or "")}
                for item in raw_pages
                if isinstance(item, dict) and "page" in item
            ]
            if pages:
                entry["pages"] = pages
                entry["extraction_status"] = existing.get("extraction_status") or "ok"
                entry["extraction_reason"] = None
                entry["method"] = existing.get("extraction_method")
                entry["reused"] = True
        entry.setdefault("extraction_status", None)
        entry.setdefault("extraction_reason", None)
        entry.setdefault("method", None)
        entry.setdefault("reused", False)
        documents.append(entry)
        document_id = storage.record_discovered_document(
            opportunity_id,
            url=candidate.url,
            label=candidate.label,
            mime_type=entry.get("mime_type"),
            status=entry.get("status"),
            reason=entry.get("status_reason"),
            byte_size=entry.get("byte_size"),
            content_hash=content_hash,
            fetched_at=utc_now_iso(),
            extraction_status=entry.get("extraction_status"),
            extracted_text=None
            if temporary
            else "\n".join(page["text"] for page in entry["pages"]) or None,
            page_count=len(entry["pages"]) or None,
            extraction_method=entry.get("method"),
            page_texts=None
            if temporary
            else (
                json.dumps(
                    [
                        {"page": page["page"], "text": page["text"][:20_000]}
                        for page in entry["pages"]
                    ]
                )
                if entry["pages"]
                else None
            ),
        )
        if entry["pages"]:
            rows = [] if temporary else existing_chunks.get(document_id, [])
            have_chunks = bool(rows)
            all_embedded = bool(rows) and all(
                row.get("embedding") is not None for row in rows
            )
            same_model = (
                bool(rows)
                and all(row.get("embedding_model") == embedding_model for row in rows)
                if embedding_model
                else True
            )
            need_embedding = embedding_model is not None and (
                not have_chunks or not all_embedded or not same_model
            )
            if not entry.get("reused") or not have_chunks or need_embedding:
                pieces = build_chunks(
                    [
                        (name, page["page"], page["text"])
                        for page in entry["pages"]
                    ]
                )
                texts = [piece.text for piece in pieces]
                vectors = None
                if embed_settings is not None and texts:
                    save_status(
                        storage,
                        opportunity_id,
                        status="running",
                        stage=STAGE_EMBED,
                    )
                    try:
                        vectors = embed_texts(
                            texts, settings=embed_settings, transport=transport
                        )
                    except ProviderError as exc:
                        entry["embedding_error"] = str(exc)[:300]
                    save_status(
                        storage,
                        opportunity_id,
                        status="running",
                        stage=STAGE_READ,
                    )
                rows_to_store = []
                for index, (piece, text) in enumerate(zip(pieces, texts, strict=False)):
                    embedding = (
                        vectors[index]
                        if vectors and index < len(vectors)
                        else None
                    )
                    rows_to_store.append(
                        {
                            "chunk_index": index,
                            "page": piece.page,
                            "text": text,
                            "content_hash": sha256_hex(text.encode("utf-8")),
                            "embedding": embedding,
                        }
                    )
                if temporary and session is not None:
                    session.chunks.extend(
                        SessionChunk(
                            document=name,
                            page=int(row["page"]),
                            text=str(row["text"]),
                            source_url=candidate.url,
                            embedding=row.get("embedding"),
                        )
                        for row in rows_to_store
                    )
                    if vectors:
                        session.embedding_model = embedding_model
                else:
                    storage.replace_tender_document_chunks(
                        opportunity_id,
                        document_id,
                        document_name=name,
                        source_url=candidate.url,
                        chunks=rows_to_store,
                        embedding_model=embedding_model if vectors else None,
                    )
                entry["chunks"] = len(rows_to_store)
                entry["embedded"] = bool(vectors)
            else:
                entry["chunks"] = len(rows)
                entry["embedded"] = all_embedded

    if temporary and session is not None:
        source_name = "Tender page"
        source_url = page_source_urls.get(
            source_name, discovery.final_url or discovery.source_url
        )
        has_notice_chunks = any(
            chunk.source_type in ("world_bank_api", "world_bank_web")
            for chunk in session.chunks
        )
        if not has_notice_chunks and not any(
            chunk.document == source_name for chunk in session.chunks
        ):
            session.chunks.extend(
                SessionChunk(
                    document=source_name,
                    page=chunk.page,
                    text=chunk.text,
                    source_url=source_url,
                )
                for chunk in build_chunks([(source_name, 1, discovery.text)])
            )
        session.pages = [
            {
                "document": name,
                "page": page,
                "text": text,
                "source_url": page_source_urls.get(name),
            }
            for name, page, text in evidence_pages
        ]
        session.documents = [
            {
                key: document.get(key)
                for key in (
                    "url",
                    "name",
                    "label",
                    "kind",
                    "status",
                    "status_reason",
                    "mime_type",
                    "byte_size",
                    "content_hash",
                    "extraction_status",
                    "extraction_reason",
                    "extraction_warnings",
                    "method",
                    "reused",
                    "chunks",
                    "embedded",
                )
            }
            for document in documents
        ]
        session.notes = list(research_notes)
        session.tool_calls = list(research.tool_calls)
        session.progress = {
            **research.progress,
            "stage": STAGE_READ,
            "status": "running",
            "documents_processed": len(documents),
            "chunks_ready": len(session.chunks),
        }
        if manager is not None:
            manager.save(session)
        save_status(
            storage,
            opportunity_id,
            status="running",
            stage=STAGE_READ,
            research_session_id=session.session_id,
            research_expires_at=session.expires_at,
            research_progress=json.dumps(session.progress),
        )

    fingerprint = _fingerprint(discovery.text, documents)
    if not force:
        cached = store.cached_result(storage, opportunity_id, fingerprint)
        if cached is not None:
            save_status(
                storage,
                opportunity_id,
                status="ready",
                stage=STAGE_DONE,
                research_session_id=session.session_id if session else None,
                research_expires_at=session.expires_at if session else None,
                research_progress=json.dumps(session.progress) if session else None,
            )
            cached["cached"] = True
            cached["documents"] = documents
            if session is not None:
                cached["session_id"] = session.session_id
                cached["session_expires_at"] = session.expires_at
            return cached

    _check_cancelled(cancel_event)
    save_status(
        storage,
        opportunity_id,
        status="running",
        stage=STAGE_ANALYZE,
        research_session_id=session.session_id if session else None,
        research_expires_at=session.expires_at if session else None,
        research_progress=json.dumps(session.progress) if session else None,
    )
    sources: list[SourcePage] = list(evidence_pages) or [
        ("Tender page", 1, discovery.text)
    ]
    for document in documents:
        for page in document["pages"]:
            sources.append((document["name"], page["page"], page["text"]))

    source_url_map: dict[str, str] = dict(page_source_urls) or {
        "Tender page": discovery.final_url or discovery.source_url
    }
    for document in documents:
        source_url_map[document["name"]] = document["url"]
    result, answer = analyze_sources(
        sources,
        discovery.fields,
        transport=transport,
        source_urls=source_url_map,
        max_prompt_chars=settings.max_prompt_chars,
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
        # New on-demand sessions keep text only in the ephemeral store.
        "page_text": None if temporary else discovery.text,
        "page_url": discovery.final_url,
        "fields": [list(pair) for pair in discovery.fields],
        "notes": [*discovery.notes, *research_notes],
        "research": research.progress,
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
                "reused": document.get("reused"),
                "chunks": document.get("chunks"),
                "embedded": document.get("embedded"),
            }
            for document in documents
        ],
    }
    if temporary and session is not None:
        session.progress = {
            **session.progress,
            "stage": STAGE_DONE,
            "status": "ready",
            "documents_processed": len(documents),
        }
        if manager is not None:
            manager.save(session)
    store.save_result(
        storage,
        opportunity_id,
        fingerprint=fingerprint,
        result=result.to_json(),
        sources=sources_block,
        provider=result.provider,
        model=result.model,
        research_session_id=session.session_id if session else None,
        research_expires_at=session.expires_at if session else None,
        research_progress=json.dumps(session.progress) if session else None,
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
        "notes": [*discovery.notes, *research_notes, *result.notes],
        "documents": documents,
        "provider": result.provider,
        "model": result.model,
        "fingerprint": fingerprint,
        "session_id": session.session_id if session else None,
        "session_expires_at": session.expires_at if session else None,
        "research": research.progress,
        "analyzed_at": utc_now_iso(),
    }


EXPIRED_ANSWER = (
    "This analysis session has expired. Click Analyze again to rebuild the "
    "temporary knowledge base before asking questions."
)


def tender_chat(
    storage: Any,
    opportunity_id: int,
    question: str,
    *,
    transport: Any = None,
    embedding_transport: Any = None,
    history_limit: int = 20,
    user_id: str | None = None,
    session_manager: Any = None,
) -> dict[str, Any]:
    """Answer one question from the active session or a legacy analysis."""
    analysis_row = storage.get_tender_analysis(opportunity_id) or {}
    manager = session_manager or default_session_manager()
    session: ResearchSession | None = None
    session_status: str | None = None
    session_id = analysis_row.get("research_session_id")
    if session_id:
        try:
            session = manager.load_strict(session_id, opportunity_id=opportunity_id)
        except SessionExpiredError:
            session_status = "expired"
            storage.upsert_tender_analysis(
                opportunity_id,
                status="expired",
                stage="expired",
                error_message="research session expired",
                research_progress=json.dumps({"status": "expired"}),
            )
        except LookupError:
            session_status = "missing"

    page_texts: list[tuple[str, int, str]] = []
    source_urls: dict[str, str] = {}
    stored_chunks: list[Chunk] = []

    if session is not None:
        for item in session.pages:
            name = str(item.get("document") or "")
            if not name:
                continue
            page_texts.append(
                (name, int(item.get("page") or 1), str(item.get("text") or ""))
            )
            if item.get("source_url"):
                source_urls[name] = str(item["source_url"])
        if session.page_text and not any(name == "Tender page" for name, _, _ in page_texts):
            page_texts.insert(0, ("Tender page", 1, str(session.page_text)))
        stored_chunks = [
            Chunk(
                document=chunk.document,
                page=chunk.page,
                text=chunk.text,
                source_url=chunk.source_url,
                embedding=chunk.embedding,
                source_type=chunk.source_type,
                field_name=chunk.field_name,
                notice_reference=chunk.notice_reference,
                official_source_url=chunk.official_source_url,
                section=chunk.section,
            )
            for chunk in session.chunks
        ]
        for document in session.documents:
            name = str(document.get("name") or "")
            url = document.get("url")
            if name and url:
                source_urls.setdefault(name, str(url))
        if session.page_url:
            source_urls["Tender page"] = str(session.page_url)
        manager.save(session)
    elif session_status is None:
        sources = store.stored_sources(storage, opportunity_id)
        page_texts = store.page_texts_from_documents(storage, opportunity_id)
        page_text = str(sources.get("page_text") or "")
        if page_text:
            page_texts.insert(0, ("Tender page", 1, page_text))
        source_urls = store.document_source_urls(storage, opportunity_id)
        if sources.get("page_url"):
            source_urls["Tender page"] = str(sources["page_url"])

        chunk_reader = getattr(storage, "get_tender_document_chunks", None)
        if chunk_reader is not None:
            for row in chunk_reader(opportunity_id):
                embedding = row.get("embedding")
                if isinstance(embedding, str):
                    try:
                        embedding = json.loads(embedding)
                    except ValueError:
                        embedding = None
                stored_chunks.append(
                    Chunk(
                        document=str(row.get("document_name") or ""),
                        page=int(row.get("page") or 1),
                        text=str(row.get("text") or ""),
                        source_url=row.get("source_url"),
                        embedding=embedding if isinstance(embedding, list) else None,
                        source_type=row.get("source_type"),
                        field_name=row.get("field_name"),
                        notice_reference=row.get("notice_reference"),
                        official_source_url=row.get("official_source_url"),
                        section=row.get("section"),
                    )
                )
        if stored_chunks and page_text and not any(
            chunk.source_type in ("world_bank_api", "world_bank_web")
            for chunk in stored_chunks
        ):
            stored_chunks.extend(build_chunks([("Tender page", 1, page_text)]))

    prior_history = storage.list_tender_chat_messages(
        opportunity_id, limit=history_limit, user_id=user_id
    )
    storage.add_tender_chat_message(
        opportunity_id, role="user", message=question, citations=None,
        created_at=utc_now_iso(), user_id=user_id,
    )
    if session_status in ("expired", "missing"):
        result = {
            "answer": EXPIRED_ANSWER,
            "citations": [],
            "retrieved": [],
            "reason": f"research session {session_status}",
            "session_status": session_status,
        }
    elif not page_texts and not stored_chunks:
        result = {
            "answer": NOT_FOUND,
            "citations": [],
            "retrieved": [],
            "reason": "this tender has not been analyzed yet",
        }
    else:
        result = answer_question(
            question,
            page_texts,
            transport=transport,
            stored_chunks=stored_chunks or None,
            source_urls=source_urls,
            embedding_transport=embedding_transport,
            history=prior_history,
        )
        # Link each citation to the stored file when the name matches a
        # document row, so the UI can open the stored copy as well.
        document_ids: dict[str, int] = {}
        for row in storage.get_documents(opportunity_id):
            doc_id = row.get("id")
            if doc_id is None:
                continue
            for key in ("filename", "discovered_label", "url"):
                name = row.get(key)
                if name:
                    document_ids.setdefault(str(name), int(doc_id))
        for citation in result.get("citations") or []:
            if not isinstance(citation, dict):
                continue
            doc_id = document_ids.get(str(citation.get("document") or ""))
            if doc_id is not None:
                citation["document_id"] = doc_id
        if session is not None:
            result["session_id"] = session.session_id
            result["session_expires_at"] = session.expires_at

    storage.add_tender_chat_message(
        opportunity_id,
        role="assistant",
        message=str(result.get("answer") or NOT_FOUND),
        citations=json.dumps(result.get("citations") or []),
        created_at=utc_now_iso(),
        user_id=user_id,
    )
    if (
        result.get("provider") in ("gemini", "openai")
        and result.get("model")
        and result.get("tokens") is not None
    ):
        storage.insert_analysis_run(
            TASK_CHAT,
            provider=str(result["provider"]),
            model=str(result["model"]),
            prompt_version="chat-v1",
            duration_ms=int(result.get("duration_ms") or 0),
            tokens=int(result.get("tokens") or 0),
            status="ok",
            opportunity_id=opportunity_id,
            created_at=utc_now_iso(),
        )
    result["history"] = storage.list_tender_chat_messages(
        opportunity_id, limit=history_limit, user_id=user_id
    )
    return result
