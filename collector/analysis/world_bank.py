"""World Bank notice evidence as a first-class RAG source.

World Bank procurement notices are published as structured API data and as
official webpages. They often have no PDF/DOCX attachment. This module
normalizes the stored official payload (``raw_content``), optionally reads
the content shown by the official notice webpage, and stores the result as
ordinary ``tender_document_chunks`` with source metadata. The existing
chunking, embedding and hybrid retrieval path then treats those chunks the
same way it treats PDF chunks.
"""

from __future__ import annotations

import html as html_module
import json
import logging
import re
from typing import Any
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from documents import sha256_hex

from .chat import DEADLINE_NOT_SPECIFIED, MISSING_DETAILS_LINE, build_chunks
from .embeddings import embed_texts
from .providers import ProviderError, embedding_settings_from_env

logger = logging.getLogger(__name__)

SOURCE_NAME = "World Bank Procurement Notices"
SOURCE_TYPE_API = "world_bank_api"
SOURCE_TYPE_WEB = "world_bank_web"
OFFICIAL_SOURCE_TYPES = (SOURCE_TYPE_API, SOURCE_TYPE_WEB)
DETAIL_URL = (
    "https://projects.worldbank.org/en/projects-operations/procurement-detail/"
)

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_HREF_RE = re.compile(r"""href=["']([^"']+)["']""", re.I)
_DOC_EXT_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|zip|rar|txt)(?:\?|#|$)", re.I
)
_DOC_KEYWORDS = (
    "document",
    "attachment",
    "download",
    "bid",
    "proposal",
    "quotation",
    "rfb",
    "rfp",
    "rfq",
    "eoi",
    "tor",
    "prequal",
    "addend",
    "amend",
)
_ELIGIBILITY_KEYWORDS = (
    "eligib",
    "qualification",
    "qualified",
    "criteria",
    "minimum requirement",
    "experience",
    "turnover",
    "registration",
)
_URL_VALUE_RE = re.compile(
    r"""urlvalue\s*=\s*["']([^"']+)["']""", re.I
)
_CONTRACT_FIELDS = (
    "contact_organization",
    "contact_name",
    "contact_job_title",
    "contact_address",
    "contact_city",
    "contact_region",
    "contact_ctry_name",
    "contact_phone_no",
    "contact_fax_no",
    "contact_email",
    "contact_web_url",
)


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = _SPACE_RE.sub(" ", str(value)).strip()
    return text or None


def _html_text(value: object) -> str | None:
    text = _clean(value)
    if text is None:
        return None
    decoded = html_module.unescape(text)
    if "<" in decoded and ">" in decoded:
        soup = BeautifulSoup(decoded, "lxml")
        for tag in soup.find_all(("script", "style")):
            tag.decompose()
        lines = [
            _SPACE_RE.sub(" ", line).strip()
            for line in soup.get_text("\n", strip=True).splitlines()
        ]
        decoded = "\n".join(line for line in lines if line)
        # Keep paragraph breaks readable for retrieval.
        decoded = re.sub(r"\n{2,}", "\n", decoded)
    else:
        decoded = _TAG_RE.sub(" ", decoded)
        decoded = "\n".join(
            line.strip()
            for line in decoded.splitlines()
            if line.strip()
        )
    return decoded.strip() or None


def notice_id(opportunity: dict[str, Any], raw: dict[str, Any] | None = None) -> str:
    """Stable World Bank notice id (``OP...``) from the row or payload."""
    raw = raw or {}
    candidate = _clean(raw.get("id"))
    if candidate:
        return candidate
    external = _clean(opportunity.get("external_id")) or ""
    if external.upper().startswith("WB-"):
        return external[3:]
    url = _clean(opportunity.get("source_url")) or ""
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    return tail or external or str(opportunity.get("id") or "")


def parse_raw_notice(opportunity: dict[str, Any]) -> dict[str, Any]:
    """Decode the stored official World Bank API payload from raw_content."""
    raw = opportunity.get("raw_content")
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
    else:
        payload = {}
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("notice")
    if isinstance(nested, dict):
        return nested
    return payload


def _document_links(
    notice_text_html: str | None,
    official_url: str,
    extra_urls: list[str] | None = None,
) -> list[str]:
    links: list[str] = []
    for url in extra_urls or []:
        value = _clean(url)
        if value and value.startswith("http"):
            links.append(value)
    if notice_text_html:
        for href in _HREF_RE.findall(html_module.unescape(notice_text_html)):
            href = href.strip()
            if not href.startswith("http"):
                continue
            base = href.split("?", 1)[0].split("#", 1)[0].rstrip("/")
            if base == official_url.split("?", 1)[0].rstrip("/"):
                continue
            if "procurement-detail" in href.lower():
                continue
            lowered = href.lower()
            if _DOC_EXT_RE.search(lowered) or any(
                word in lowered for word in _DOC_KEYWORDS
            ):
                links.append(href)
    return list(dict.fromkeys(links))


def _eligibility_text(notice_text: str | None) -> str | None:
    if not notice_text:
        return None
    lines: list[str] = []
    for line in notice_text.splitlines():
        lowered = line.lower()
        if any(keyword in lowered for keyword in _ELIGIBILITY_KEYWORDS):
            cleaned = line.strip()
            if cleaned and cleaned not in lines:
                lines.append(cleaned)
    if not lines:
        return None
    text = "\n".join(lines[:30])
    return text[:6000]


def _contact_text(raw: dict[str, Any]) -> str | None:
    lines: list[str] = []
    for key in _CONTRACT_FIELDS:
        value = _clean(raw.get(key))
        if not value:
            continue
        label = key.replace("contact_", "").replace("_", " ").title()
        lines.append(f"{label}: {value}")
    return "\n".join(lines) or None


def normalize_world_bank_notice(
    opportunity: dict[str, Any],
    raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize the official API payload and stored row into evidence fields."""
    raw = raw if raw is not None else parse_raw_notice(opportunity)
    nid = notice_id(opportunity, raw)
    official_url = _clean(opportunity.get("source_url"))
    if not official_url and nid:
        official_url = f"{DETAIL_URL}{nid}"
    notice_text = _html_text(raw.get("notice_text")) or _clean(
        opportunity.get("description")
    )
    deadline = _clean(raw.get("submission_deadline_date"))
    if not deadline:
        deadline_value = opportunity.get("deadline")
        deadline = _clean(deadline_value)
    if not deadline:
        deadline = DEADLINE_NOT_SPECIFIED
    deadline_time = _clean(raw.get("submission_deadline_time"))
    if deadline_time and deadline != DEADLINE_NOT_SPECIFIED:
        deadline = f"{deadline} {deadline_time}"
    return {
        "notice_id": nid,
        "notice_title": (
            _clean(raw.get("noticetitle"))
            or _clean(raw.get("bid_description"))
            or _clean(opportunity.get("title"))
        ),
        "project_name": _clean(raw.get("project_name")),
        "project_id": _clean(raw.get("project_id")),
        "procuring_organization": (
            _clean(raw.get("agency_name"))
            or _clean(raw.get("contact_organization"))
            or _clean(opportunity.get("organization"))
        ),
        "country": (
            _clean(raw.get("project_ctry_name"))
            or _clean(raw.get("contact_ctry_name"))
            or "Pakistan"
        ),
        "notice_reference": (
            _clean(raw.get("bid_reference_no"))
            or _clean(opportunity.get("reference_number"))
            or nid
            or None
        ),
        "procurement_method": (
            _clean(raw.get("procurement_method_name"))
            or _clean(raw.get("market_approach_name"))
            or _clean(raw.get("procurement_group_desc"))
        ),
        "notice_type": (
            _clean(raw.get("notice_type"))
            or _clean(opportunity.get("procurement_type"))
        ),
        "notice_status": _clean(raw.get("notice_status")),
        "language": _clean(raw.get("notice_lang_name"))
        or _clean(raw.get("notice_lang_code")),
        "publication_date": _clean(raw.get("noticedate")),
        "submission_deadline": deadline,
        "bid_description": _clean(raw.get("bid_description")),
        "procurement_description": (
            _clean(raw.get("bid_description"))
            or _clean(raw.get("noticetitle"))
            or _clean(opportunity.get("title"))
        ),
        "official_notice_text": notice_text,
        "eligibility_information": _eligibility_text(notice_text),
        "contact_information": _contact_text(raw),
        "official_source_url": official_url,
        "document_links": _document_links(
            str(raw.get("notice_text") or ""),
            official_url or "",
        ),
        "raw_notice": raw,
    }


def _section_lines(label: str, value: object) -> list[str]:
    text = _clean(value)
    if not text:
        return []
    return [f"{label}: {text}"]


def build_notice_sections(normalized: dict[str, Any]) -> list[dict[str, str]]:
    """Readable field sections from normalized notice evidence."""
    sections: list[dict[str, str]] = []

    def add(field_name: str, heading: str, lines: list[str]) -> None:
        body = "\n".join(line for line in lines if line).strip()
        if body:
            sections.append(
                {"field_name": field_name, "heading": heading, "text": body}
            )

    add(
        "notice_overview",
        "Notice overview",
        [
            *_section_lines("Notice title", normalized.get("notice_title")),
            *_section_lines("Notice type", normalized.get("notice_type")),
            *_section_lines("Notice status", normalized.get("notice_status")),
            *_section_lines("Language", normalized.get("language")),
            *_section_lines("Country", normalized.get("country")),
            *_section_lines("Notice reference", normalized.get("notice_reference")),
            *_section_lines(
                "Official source URL", normalized.get("official_source_url")
            ),
            f"Unstated details: {MISSING_DETAILS_LINE}",
        ],
    )
    add(
        "project",
        "Project",
        [
            *_section_lines("Project name", normalized.get("project_name")),
            *_section_lines("Project ID", normalized.get("project_id")),
            *_section_lines("Country", normalized.get("country")),
        ],
    )
    add(
        "procuring_organization",
        "Procuring organization",
        _section_lines(
            "Procuring organization", normalized.get("procuring_organization")
        ),
    )
    missing = "Not specified in the available official notice."
    add(
        "procurement_method",
        "Procurement method and reference",
        [
            *_section_lines("Notice reference", normalized.get("notice_reference")),
            *_section_lines(
                "Procurement method",
                normalized.get("procurement_method") or missing,
            ),
            *_section_lines("Notice type", normalized.get("notice_type")),
        ],
    )
    add(
        "dates",
        "Dates",
        [
            *_section_lines(
                "Official publication date", normalized.get("publication_date")
            ),
            *_section_lines(
                "Submission deadline", normalized.get("submission_deadline")
            ),
        ],
    )
    add(
        "description",
        "Procurement description",
        _section_lines(
            "Procurement description", normalized.get("procurement_description")
        ),
    )
    add(
        "notice_text",
        "Official notice text",
        [str(normalized.get("official_notice_text") or "")],
    )
    add(
        "eligibility",
        "Eligibility information",
        [
            f"Eligibility information: "
            f"{normalized.get('eligibility_information') or missing}"
        ],
    )
    add(
        "contact",
        "Contact information",
        [str(normalized.get("contact_information") or "")],
    )
    links = normalized.get("document_links") or []
    add(
        "document_links",
        "Document links",
        [f"Document link: {link}" for link in links]
        or [f"Document links: {missing}"],
    )
    return [section for section in sections if section["text"].strip()]


def build_notice_chunks(
    normalized: dict[str, Any],
    *,
    source_type: str,
    official_source_url: str | None = None,
) -> list[dict[str, Any]]:
    """Chunk normalized notice sections with the shared chunk builder."""
    nid = normalized.get("notice_id") or "notice"
    reference = normalized.get("notice_reference")
    label = (
        f"World Bank notice {nid}"
        if source_type == SOURCE_TYPE_API
        else f"World Bank notice webpage {nid}"
    )
    official_url = (
        official_source_url
        or normalized.get("official_source_url")
        or ""
    )
    chunks: list[dict[str, Any]] = []
    for section in build_notice_sections(normalized):
        pieces = build_chunks(
            [(label, 1, section["text"])]
        )
        for piece in pieces:
            chunks.append(
                {
                    "document_name": label,
                    "page": piece.page,
                    "section": section["heading"],
                    "field_name": section["field_name"],
                    "source_url": official_url,
                    "official_source_url": official_url,
                    "notice_reference": reference,
                    "source_type": source_type,
                    "text": piece.text,
                    "content_hash": sha256_hex(piece.text.encode("utf-8")),
                }
            )
    return chunks


def extract_official_data_url(page_html: str) -> str | None:
    """The official notice API URL that the World Bank detail page renders."""
    match = _URL_VALUE_RE.search(page_html or "")
    if match is None:
        return None
    value = html_module.unescape(match.group(1)).strip()
    if not value:
        return None
    if value.startswith("//"):
        value = f"https:{value}"
    elif value.startswith("/"):
        value = f"https://projects.worldbank.org{value}"
    return value


def _canonical_english_url(url: str) -> str:
    """Keep one language variant (English) for the official notice API."""
    try:
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if "apilang" in query:
            query["apilang"] = "en"
        if "format" in query:
            query["format"] = "json"
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )
    except ValueError:
        return url


def fetch_official_notice_payload(
    source_url: str,
    *,
    client: Any = None,
    notice_id_value: str | None = None,
) -> dict[str, Any] | None:
    """Read the official page and the notice data it displays.

    The World Bank detail page is rendered from the official API URL in its
    ``app-root Urlvalue`` attribute. We read the page, keep its visible
    content aside, then read that linked official JSON. This avoids generic
    navigation/menu text and duplicate language variants.
    """
    if not source_url:
        return None
    http = client
    if http is None:
        from http_client import PoliteClient

        http = PoliteClient()
    try:
        response = http.get(source_url)
    except Exception:  # noqa: BLE001 - optional enrichment
        logger.info("World Bank notice page fetch failed: %s", source_url)
        return None
    status = int(getattr(response, "status_code", 0) or 0)
    if status >= 400:
        return None
    page_html = str(getattr(response, "text", "") or "")
    if not page_html:
        content = getattr(response, "content", b"") or b""
        page_html = bytes(content).decode("utf-8", errors="replace")
    data_url = extract_official_data_url(page_html)
    if not data_url:
        return None
    data_url = _canonical_english_url(data_url)
    if notice_id_value:
        # Make sure the linked endpoint is for this exact notice.
        if f"id={notice_id_value}" not in data_url:
            sep = "&" if "?" in data_url else "?"
            data_url = f"{data_url}{sep}{urlencode({'id': notice_id_value})}"
    try:
        response = http.get(data_url)
        status = int(getattr(response, "status_code", 0) or 0)
        if status >= 400:
            return None
        if hasattr(response, "json"):
            payload = response.json()
        else:
            payload = json.loads(
                bytes(getattr(response, "content", b"") or b"").decode(
                    "utf-8", errors="replace"
                )
            )
    except Exception:  # noqa: BLE001 - optional enrichment
        logger.info("World Bank notice data fetch failed: %s", data_url)
        return None
    notices = payload.get("procnotices") if isinstance(payload, dict) else None
    if not isinstance(notices, list):
        return None
    # Deduplicate language variants: prefer English, else the first record.
    english = [
        item
        for item in notices
        if isinstance(item, dict)
        and str(item.get("notice_lang_code") or "").upper() in ("EN", "")
    ]
    chosen = english[0] if english else next(
        (item for item in notices if isinstance(item, dict)), None
    )
    if not isinstance(chosen, dict):
        return None
    return chosen


def is_world_bank_opportunity(opportunity: dict[str, Any]) -> bool:
    """True for a World Bank notice from the official API integration."""
    source_name = str(opportunity.get("source_name") or "")
    external = str(opportunity.get("external_id") or "").upper()
    url = str(opportunity.get("source_url") or "").lower()
    return (
        source_name == SOURCE_NAME
        or source_name.lower().startswith("world bank")
        or external.startswith("WB-OP")
        or "projects.worldbank.org" in url
    )


def _source_has_usable_evidence(normalized: dict[str, Any]) -> bool:
    return bool(
        normalized.get("official_notice_text")
        or normalized.get("procurement_description")
        or normalized.get("notice_title")
    )


def index_world_bank_notice(
    storage: Any,
    opportunity: dict[str, Any],
    *,
    client: Any = None,
    embed: bool = True,
    embedding_settings: Any = None,
    transport: Any = None,
    fetch_web: str | bool = "auto",
    existing_document_urls: list[str] | None = None,
) -> dict[str, Any]:
    """Store API and (when useful) webpage evidence for one notice.

    Idempotent: existing World Bank notice chunks for this tender are
    replaced in one transaction-safe delete/insert, so repeated runs never
    create duplicate chunks.
    """
    opportunity_id = int(opportunity["id"])
    raw = parse_raw_notice(opportunity)
    normalized = normalize_world_bank_notice(opportunity, raw)
    if existing_document_urls:
        merged = list(dict.fromkeys(
            [*(normalized.get("document_links") or []), *existing_document_urls]
        ))
        normalized["document_links"] = merged
    chunks = build_notice_chunks(
        normalized, source_type=SOURCE_TYPE_API
    )
    # Repeated indexing keeps unchanged chunks' embeddings instead of
    # calling the embedding provider again for identical content.
    preserved: dict[str, tuple[list[float], str | None]] = {}
    chunk_reader = getattr(storage, "get_tender_document_chunks", None)
    if chunk_reader is not None:
        for row in chunk_reader(opportunity_id):
            if row.get("source_type") not in OFFICIAL_SOURCE_TYPES:
                continue
            digest = row.get("content_hash")
            embedding = row.get("embedding")
            if isinstance(embedding, str):
                try:
                    embedding = json.loads(embedding)
                except ValueError:
                    embedding = None
            if digest and isinstance(embedding, list) and embedding:
                preserved.setdefault(
                    str(digest), (embedding, row.get("embedding_model"))
                )
    for chunk in chunks:
        previous = preserved.get(str(chunk.get("content_hash") or ""))
        if previous is not None:
            chunk["embedding"], chunk["embedding_model"] = previous
    source_types = {SOURCE_TYPE_API} if chunks else set()
    has_api = _source_has_usable_evidence(normalized) and bool(chunks)

    web_payload: dict[str, Any] | None = None
    web_used = False
    wants_web = fetch_web is True or (
        isinstance(fetch_web, str) and fetch_web.lower() in ("1", "true", "yes", "on")
    )
    auto_web = isinstance(fetch_web, str) and fetch_web.lower() == "auto"
    api_text_len = len(normalized.get("official_notice_text") or "")
    if wants_web or (auto_web and api_text_len < 200):
        web_payload = fetch_official_notice_payload(
            str(normalized.get("official_source_url") or ""),
            client=client,
            notice_id_value=str(normalized.get("notice_id") or ""),
        )
        if web_payload:
            web_normalized = normalize_world_bank_notice(
                opportunity, web_payload
            )
            if existing_document_urls:
                web_normalized["document_links"] = list(dict.fromkeys(
                    [
                        *(web_normalized.get("document_links") or []),
                        *existing_document_urls,
                    ]
                ))
            if _source_has_usable_evidence(web_normalized):
                web_chunks = build_notice_chunks(
                    web_normalized,
                    source_type=SOURCE_TYPE_WEB,
                    official_source_url=web_normalized.get("official_source_url"),
                )
                if web_chunks:
                    for chunk in web_chunks:
                        previous = preserved.get(
                            str(chunk.get("content_hash") or "")
                        )
                        if previous is not None:
                            chunk["embedding"], chunk["embedding_model"] = previous
                    chunks.extend(web_chunks)
                    source_types.add(SOURCE_TYPE_WEB)
                    web_used = True

    embedding_model: str | None = None
    if chunks and embed:
        settings = embedding_settings or embedding_settings_from_env()
        if settings is not None:
            try:
                vectors = embed_texts(
                    [str(chunk["text"]) for chunk in chunks],
                    settings=settings,
                    transport=transport,
                )
            except ProviderError as exc:
                logger.warning(
                    "World Bank embedding failed for %s: %s",
                    opportunity_id,
                    str(exc)[:200],
                )
                vectors = None
            if vectors and len(vectors) == len(chunks):
                for chunk, vector in zip(chunks, vectors, strict=False):
                    chunk["embedding"] = vector
                embedding_model = getattr(settings, "model", None)

    for index, chunk in enumerate(chunks):
        chunk["chunk_index"] = index
        chunk["embedding_model"] = (
            chunk.get("embedding_model")
            if chunk.get("embedding")
            else None
        ) or (embedding_model if chunk.get("embedding") else None)

    stored = 0
    if chunks:
        stored = storage.replace_tender_notice_chunks(
            opportunity_id,
            chunks=chunks,
            embedding_model=embedding_model,
        )
    else:
        # Keep re-indexing idempotent even when a record has no evidence.
        storage.replace_tender_notice_chunks(
            opportunity_id,
            chunks=[],
            embedding_model=None,
        )
    return {
        "opportunity_id": opportunity_id,
        "notice_id": normalized.get("notice_id"),
        "notice_reference": normalized.get("notice_reference"),
        "notice_title": normalized.get("notice_title"),
        "official_source_url": normalized.get("official_source_url"),
        "chunks": stored,
        "api_chunks": sum(
            1 for chunk in chunks if chunk.get("source_type") == SOURCE_TYPE_API
        ),
        "web_chunks": sum(
            1 for chunk in chunks if chunk.get("source_type") == SOURCE_TYPE_WEB
        ),
        "has_api_evidence": has_api,
        "has_web_evidence": web_used,
        "has_attachments": bool(existing_document_urls),
        "deadline": normalized.get("submission_deadline"),
        "embedded": bool(embedding_model),
        "embedding_model": embedding_model,
        "source_types": sorted(source_types),
    }


def backfill_notice_embeddings(
    storage: Any,
    *,
    opportunity_ids: list[int] | None = None,
    settings: Any = None,
    transport: Any = None,
    batch_size: int = 64,
    workers: int = 1,
) -> dict[str, Any]:
    """Embed stored World Bank notice chunks in shared batches (idempotent).

    Chunks already embedded with the current model are skipped. This lets a
    re-index run make one batched embedding pass across all notices instead
    of one provider request per notice.
    """
    settings = settings or embedding_settings_from_env()
    report = {"embedded": 0, "failed_batches": 0, "model": None}
    if settings is None:
        return report
    model = getattr(settings, "model", None)
    report["model"] = model
    ids = opportunity_ids or world_bank_opportunity_ids(storage)
    pending: list[tuple[int, str]] = []
    for opportunity_id in ids:
        for row in storage.get_tender_document_chunks(opportunity_id):
            if row.get("source_type") not in OFFICIAL_SOURCE_TYPES:
                continue
            if row.get("embedding") and row.get("embedding_model") == model:
                continue
            text = str(row.get("text") or "").strip()
            if not text:
                continue
            pending.append((int(row["id"]), text))
    batches = [
        pending[start : start + batch_size]
        for start in range(0, len(pending), batch_size)
    ]

    def _embed_batch(
        batch: list[tuple[int, str]],
    ) -> tuple[list[tuple[int, str]], list[list[float]] | None]:
        import time as _time

        vectors: list[list[float]] | None = None
        for attempt in range(5):
            try:
                vectors = embed_texts(
                    [text for _row_id, text in batch],
                    settings=settings,
                    transport=transport,
                )
                break
            except ProviderError as exc:
                message = str(exc)
                logger.warning(
                    "World Bank embedding batch failed (attempt %d): %s",
                    attempt + 1,
                    message[:200],
                )
                if "429" in message and attempt < 4:
                    _time.sleep(15 * (attempt + 1))
                    continue
                return batch, None
        if not vectors or len(vectors) != len(batch):
            return batch, None
        return batch, vectors

    if workers > 1 and len(batches) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_embed_batch, batches))
    else:
        outcomes = [_embed_batch(batch) for batch in batches]
    for batch, vectors in outcomes:
        if vectors is None:
            report["failed_batches"] += 1
            continue
        for (row_id, _text), vector in zip(batch, vectors, strict=False):
            storage.set_tender_chunk_embedding(row_id, vector, model)
            report["embedded"] += 1
    return report


def world_bank_opportunity_ids(storage: Any) -> list[int]:
    """Ids of every stored World Bank notice."""
    conn = storage.conn
    if hasattr(conn, "execute"):
        rows = conn.execute(
            "SELECT id FROM opportunities WHERE source_name = ? "
            "OR source_name LIKE 'World Bank%' ORDER BY id",
            (SOURCE_NAME,),
        ).fetchall()
        return [int(row["id"]) for row in rows]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM opportunities WHERE source_name = %s "
            "OR source_name LIKE 'World Bank%%' ORDER BY id",
            (SOURCE_NAME,),
        )
        rows = cur.fetchall()
    return [int(row["id"]) for row in rows]
