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
from .discover import DiscoveryError, discover, linked_documents
from .embeddings import embed_texts
from .extract import extract_document
from .fetch_docs import fetch_candidate, host_allowed, source_family
from .providers import ProviderError, embedding_settings_from_env

logger = logging.getLogger(__name__)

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
    queue = list(discovery.candidates[: settings.max_documents])
    seen_urls = {candidate.url for candidate in queue}
    queue_index = 0
    while queue_index < len(queue) and len(documents) < settings.max_documents:
        candidate = queue[queue_index]
        queue_index += 1
        result = fetch_candidate(
            candidate, allowed_hosts=allowed, client=http, settings=settings
        )
        if (
            result.ok
            and result.data is not None
            and (result.mime_type or "").startswith("text/html")
            and candidate.kind == "embedded viewer"
        ):
            html = result.data.decode("utf-8", errors="replace")
            linked = [
                extra
                for extra in linked_documents(
                    html, result.final_url or candidate.url
                )
                if host_allowed(extra.url, allowed) and extra.url not in seen_urls
            ]
            if linked:
                for extra in linked:
                    seen_urls.add(extra.url)
                    queue.append(extra)
                # The viewer shell is not the document; the PDF it links to is.
                continue
        name = _document_name(result.final_url or candidate.url, candidate.label)
        content_hash = sha256_hex(result.data) if result.data else None
        existing = existing_documents.get(candidate.url)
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
                    entry["extraction_status"] = (
                        existing.get("extraction_status") or "ok"
                    )
                    entry["extraction_reason"] = None
                    entry["method"] = existing.get("extraction_method")
                    entry["reused"] = True
            if not entry["pages"]:
                extracted = extract_document(
                    result.data,
                    result.mime_type,
                    settings=settings,
                    ocr=None if use_ocr else (lambda *_args: ("", None)),
                    use_ocr=use_ocr,
                )
                entry["extraction_status"] = extracted.status
                entry["extraction_reason"] = extracted.reason
                entry["reused"] = False
                if extracted.status == "ok":
                    entry["pages"] = [
                        {"page": page.page_number, "text": page.text}
                        for page in extracted.pages
                    ]
                    entry["method"] = extracted.method
        documents.append(entry)
        document_id = storage.record_discovered_document(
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
        if entry["pages"]:
            rows = existing_chunks.get(document_id, [])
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

    fingerprint = _fingerprint(discovery.text, documents)
    if not force:
        cached = store.cached_result(storage, opportunity_id, fingerprint)
        if cached is not None:
            save_status(
                storage, opportunity_id, status="ready", stage=STAGE_DONE
            )
            cached["cached"] = True
            cached["documents"] = documents
            return cached

    save_status(storage, opportunity_id, status="running", stage=STAGE_ANALYZE)
    sources: list[SourcePage] = [("Tender page", 1, discovery.text)]
    for document in documents:
        for page in document["pages"]:
            sources.append((document["name"], page["page"], page["text"]))

    source_url_map = {"Tender page": discovery.final_url or discovery.source_url}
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
                "reused": document.get("reused"),
                "chunks": document.get("chunks"),
                "embedded": document.get("embedded"),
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
    embedding_transport: Any = None,
    history_limit: int = 20,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Answer one question about a tender from its stored pages and chunks."""
    sources = store.stored_sources(storage, opportunity_id)
    page_texts = store.page_texts_from_documents(storage, opportunity_id)
    page_text = str(sources.get("page_text") or "")
    if page_text:
        page_texts.insert(0, ("Tender page", 1, page_text))
    source_urls = store.document_source_urls(storage, opportunity_id)
    if sources.get("page_url"):
        source_urls["Tender page"] = str(sources["page_url"])

    chunk_reader = getattr(storage, "get_tender_document_chunks", None)
    stored_chunks: list[Chunk] = []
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
                )
            )
    if stored_chunks and page_text:
        stored_chunks.extend(build_chunks([("Tender page", 1, page_text)]))

    prior_history = storage.list_tender_chat_messages(
        opportunity_id, limit=history_limit, user_id=user_id
    )
    storage.add_tender_chat_message(
        opportunity_id, role="user", message=question, citations=None,
        created_at=utc_now_iso(), user_id=user_id,
    )
    if not page_texts and not stored_chunks:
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
