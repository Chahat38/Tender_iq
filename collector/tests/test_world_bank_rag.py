"""Offline tests for World Bank web/API notice RAG indexing and retrieval."""

from __future__ import annotations

import hashlib
import json

import pytest
from analysis.chat import DEADLINE_NOT_SPECIFIED, build_chunks
from analysis.pipeline import tender_chat
from analysis.world_bank import (
    SOURCE_TYPE_API,
    build_notice_chunks,
    extract_official_data_url,
    fetch_official_notice_payload,
    index_world_bank_notice,
    normalize_world_bank_notice,
)
from models import NormalizedOpportunity
from storage import Storage

NOTICE_ID = "OP00001539"
SOURCE_URL = (
    "https://projects.worldbank.org/en/projects-operations/"
    "procurement-detail/OP00001539"
)
NOTICE = {
    "id": NOTICE_ID,
    "noticetitle": "PROCUREMENT OF 11KV SWITCHGEAR PANELS",
    "bid_description": "Supply and installation of 11KV switchgear panels",
    "project_id": "P123456",
    "project_name": "Pakistan Power Modernization Project",
    "project_ctry_code": "PK",
    "project_ctry_name": "Pakistan",
    "bid_reference_no": "MEPCO/WB-STG-07",
    "agency_name": "Multan Electric Power Company (MEPCO)",
    "procurement_method_name": "Request for Bids",
    "notice_type": "Invitation for Bids",
    "notice_status": "Published",
    "noticedate": "21-Nov-2026",
    "notice_lang_code": "EN",
    "notice_lang_name": "English",
    "notice_text": (
        "<p>Supply and installation of 11KV switchgear panels.</p>"
        "<p>Bidders must be eligible firms registered with the relevant "
        "authority and must have five years of experience.</p>"
        "<p>Submission deadline is 15 December 2026.</p>"
        '<p><a href="https://example.org/tender/boq.pdf">BOQ</a></p>'
    ),
    "contact_organization": "MEPCO",
    "contact_name": "Manager Procurement",
    "contact_email": "procurement@mepco.example",
    "contact_phone_no": "92-61-9210290",
}
NOTICE_NO_DEADLINE = {
    **NOTICE,
    "id": "OP00001466",
    "noticetitle": "General Procurement Notice",
    "bid_description": "General procurement notice for the social safety net project",
    "submission_deadline_date": None,
    "notice_type": "General Procurement Notice",
    "notice_text": (
        "<p>This General Procurement Notice covers goods and consulting "
        "services under the project.</p>"
    ),
    "bid_reference_no": "GPN-01",
}


class FakeResponse:
    def __init__(self, *, status_code=200, text="", content=None) -> None:
        self.status_code = status_code
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")

    def json(self):
        return json.loads(self.content.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _url_key(url: str) -> tuple:
    from urllib.parse import parse_qsl, urlsplit

    parts = urlsplit(url)
    query = tuple(sorted(dict(parse_qsl(parts.query)).items()))
    return (parts.scheme, parts.netloc, parts.path, query)


class FakeClient:
    def __init__(self, pages: dict[str, object]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def get(self, url, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append(url)
        value = self.pages.get(url)
        if value is None:
            key = _url_key(url)
            for candidate, response in self.pages.items():
                if _url_key(candidate) == key:
                    value = response
                    break
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise AssertionError(f"unexpected fetch: {url}")
        return value


class FakeTransport:
    def __init__(self, payload: dict | None = None) -> None:
        self.payload = payload or {}
        self.calls: list[dict] = []

    def post(self, url, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append({"url": url, **kwargs})
        if "batchEmbedContents" in url:
            requests = (kwargs.get("json") or {}).get("requests") or []
            embeddings = []
            for request in requests:
                text = request["content"]["parts"][0]["text"]
                digest = hashlib.sha256(text.encode("utf-8")).digest()
                embeddings.append(
                    {"values": [(byte - 127.5) / 127.5 for byte in digest]}
                )
            body = {"embeddings": embeddings}
        else:
            body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": json.dumps(self.payload)}]
                        }
                    }
                ],
                "usageMetadata": {"totalTokenCount": 10},
            }
        return FakeResponse(content=json.dumps(body).encode("utf-8"))


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "wb.db")
    try:
        yield st
    finally:
        st.close()


def _add_notice(storage: Storage, raw: dict, *, deadline=None) -> int:
    source_id = storage.get_or_create_source(
        "World Bank Procurement Notices", "WorldBankAdapter"
    )
    storage.upsert_opportunity(
        NormalizedOpportunity(
            external_id=f"WB-{raw['id']}",
            title=raw["noticetitle"],
            organization=raw.get("agency_name"),
            description=raw.get("bid_description"),
            source_url=(
                "https://projects.worldbank.org/en/projects-operations/"
                f"procurement-detail/{raw['id']}"
            ),
            source_name="World Bank Procurement Notices",
            deadline=deadline,
            reference_number=raw.get("bid_reference_no"),
            procurement_type=raw.get("notice_type"),
        ),
        source_id,
        raw_content=json.dumps(raw, sort_keys=True),
    )
    rows = storage.conn.execute(
        "SELECT id FROM opportunities WHERE external_id = ?",
        (f"WB-{raw['id']}",),
    ).fetchall()
    return int(rows[0]["id"])


def test_normalization_keeps_official_fields_and_missing_deadline() -> None:
    opportunity = {
        "id": 1,
        "external_id": f"WB-{NOTICE_ID}",
        "source_name": "World Bank Procurement Notices",
        "source_url": SOURCE_URL,
        "raw_content": json.dumps(NOTICE_NO_DEADLINE),
    }
    normalized = normalize_world_bank_notice(opportunity)
    assert normalized["notice_title"] == "General Procurement Notice"
    assert normalized["project_name"] == "Pakistan Power Modernization Project"
    assert normalized["project_id"] == "P123456"
    assert normalized["procuring_organization"] == (
        "Multan Electric Power Company (MEPCO)"
    )
    assert normalized["notice_reference"] == "GPN-01"
    assert normalized["procurement_method"] == "Request for Bids"
    assert normalized["notice_type"] == "General Procurement Notice"
    assert normalized["publication_date"] == "21-Nov-2026"
    assert normalized["submission_deadline"] == DEADLINE_NOT_SPECIFIED
    assert "General Procurement Notice covers goods" in (
        normalized["official_notice_text"] or ""
    )
    assert normalized["official_source_url"] == SOURCE_URL
    assert "contact@mepco.example" not in (
        normalized["contact_information"] or ""
    )
    assert "procurement@mepco.example" in normalized["contact_information"]
    assert "goods and consulting" in normalized["official_notice_text"].lower()


def test_chunks_have_source_metadata_and_official_url() -> None:
    normalized = normalize_world_bank_notice(
        {
            "id": 1,
            "external_id": f"WB-{NOTICE_ID}",
            "source_name": "World Bank Procurement Notices",
            "source_url": SOURCE_URL,
            "raw_content": json.dumps(NOTICE),
        }
    )
    chunks = build_notice_chunks(normalized, source_type=SOURCE_TYPE_API)
    assert chunks
    assert {chunk["source_type"] for chunk in chunks} == {SOURCE_TYPE_API}
    assert {chunk["official_source_url"] for chunk in chunks} == {SOURCE_URL}
    assert all(chunk["notice_reference"] == "MEPCO/WB-STG-07" for chunk in chunks)
    assert all(chunk["field_name"] for chunk in chunks)
    assert all(chunk["content_hash"] for chunk in chunks)
    assert any(
        chunk["field_name"] == "notice_text"
        and "five years of experience" in chunk["text"]
        for chunk in chunks
    )
    assert any(
        chunk["field_name"] == "document_links"
        and "https://example.org/tender/boq.pdf" in chunk["text"]
        for chunk in chunks
    )


def test_indexing_is_idempotent_and_stores_embeddings(storage, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    opportunity_id = _add_notice(storage, NOTICE)
    opportunity = storage.get_opportunity(opportunity_id)
    transport = FakeTransport()
    first = index_world_bank_notice(
        storage,
        opportunity,
        embed=True,
        transport=transport,
        fetch_web="never",
    )
    assert first["chunks"] > 0
    assert first["embedded"] is True
    rows_first = storage.get_tender_document_chunks(opportunity_id)
    assert len(rows_first) == first["chunks"]
    assert all(row["embedding"] for row in rows_first)
    assert {row["source_type"] for row in rows_first} == {SOURCE_TYPE_API}
    assert all(row["document_id"] is None for row in rows_first)

    second = index_world_bank_notice(
        storage,
        opportunity,
        embed=True,
        transport=transport,
        fetch_web="never",
    )
    rows_second = storage.get_tender_document_chunks(opportunity_id)
    assert second["chunks"] == first["chunks"]
    assert len(rows_second) == len(rows_first)
    assert [row["content_hash"] for row in rows_second] == [
        row["content_hash"] for row in rows_first
    ]


def test_webpage_fetch_extracts_official_page_data_url() -> None:
    html = (
        '<html><body><nav>Home | Menu</nav>'
        '<app-root Urlvalue="//search.worldbank.org/api/v2/procnotices'
        '?format=json&apilang=en&fl=*&id=OP00001539&apilang=en">'
        "</app-root></body></html>"
    )
    assert extract_official_data_url(html) == (
        "https://search.worldbank.org/api/v2/procnotices"
        "?format=json&apilang=en&fl=*&id=OP00001539&apilang=en"
    )
    client = FakeClient(
        {
            SOURCE_URL: FakeResponse(text=html),
            "https://search.worldbank.org/api/v2/procnotices"
            "?format=json&apilang=en&fl=*&id=OP00001539&apilang=en": FakeResponse(
                content=json.dumps({"procnotices": [NOTICE]}).encode()
            ),
        }
    )
    payload = fetch_official_notice_payload(
        SOURCE_URL, client=client, notice_id_value=NOTICE_ID
    )
    assert payload is not None
    assert payload["id"] == NOTICE_ID


def test_world_bank_chat_retrieves_without_pdf_and_cites_source(
    storage, monkeypatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    opportunity_id = _add_notice(storage, NOTICE)
    opportunity = storage.get_opportunity(opportunity_id)
    index_world_bank_notice(
        storage, opportunity, embed=False, fetch_web="never"
    )
    assert storage.get_documents(opportunity_id) == []

    transport = FakeTransport(
        {
            "answer": "Bidders must have five years of experience.",
            "citations": [
                {
                    "document": f"World Bank notice {NOTICE_ID}",
                    "page": 1,
                    "quote": "Bidders must be eligible firms registered "
                    "with the relevant authority and must have five years "
                    "of experience.",
                }
            ],
        }
    )
    result = tender_chat(
        storage,
        opportunity_id,
        "What are the eligibility requirements?",
        transport=transport,
        embedding_transport=transport,
    )
    assert "five years" in result["answer"]
    citation = result["citations"][0]
    assert citation["verified"] is True
    assert citation["source_type"] == SOURCE_TYPE_API
    assert citation["official_source_url"] == SOURCE_URL
    assert citation["source_url"] == SOURCE_URL
    assert citation["notice_reference"] == "MEPCO/WB-STG-07"
    assert citation["field_name"] == "notice_text"


def test_missing_deadline_answer_is_exact_and_traceable(storage, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    opportunity_id = _add_notice(storage, NOTICE_NO_DEADLINE)
    opportunity = storage.get_opportunity(opportunity_id)
    index_world_bank_notice(
        storage, opportunity, embed=False, fetch_web="never"
    )
    transport = FakeTransport({"answer": "Not found.", "citations": []})
    result = tender_chat(
        storage,
        opportunity_id,
        "What is the submission deadline?",
        transport=transport,
        embedding_transport=transport,
    )
    assert result["answer"] == DEADLINE_NOT_SPECIFIED
    citation = result["citations"][0]
    assert citation["verified"] is True
    assert citation["source_url"] == (
        "https://projects.worldbank.org/en/projects-operations/"
        "procurement-detail/OP00001466"
    )


def test_chat_combines_pdf_and_world_bank_chunks(storage, monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    opportunity_id = _add_notice(storage, NOTICE)
    opportunity = storage.get_opportunity(opportunity_id)
    # Simulate one existing PDF chunk alongside the API notice chunks.
    doc_id = storage.record_discovered_document(
        opportunity_id,
        url="https://example.org/tender/boq.pdf",
        label="BOQ",
        mime_type="application/pdf",
        status="ok",
        reason=None,
        byte_size=100,
        content_hash="abc",
        fetched_at="2026-12-01T00:00:00Z",
        extraction_status="ok",
        extracted_text="Bill of quantities: 12 switchgear panels.",
        page_count=1,
        extraction_method="text",
        page_texts=json.dumps(
            [{"page": 1, "text": "Bill of quantities: 12 switchgear panels."}]
        ),
    )
    pieces = build_chunks(
        [("BOQ.pdf", 1, "Bill of quantities: 12 switchgear panels.")]
    )
    storage.replace_tender_document_chunks(
        opportunity_id,
        doc_id,
        document_name="BOQ.pdf",
        source_url="https://example.org/tender/boq.pdf",
        chunks=[
            {
                "chunk_index": index,
                "page": piece.page,
                "text": piece.text,
                "content_hash": hashlib.sha256(
                    piece.text.encode()
                ).hexdigest(),
            }
            for index, piece in enumerate(pieces)
        ],
    )
    index_world_bank_notice(
        storage, opportunity, embed=False, fetch_web="never"
    )
    chunks = storage.get_tender_document_chunks(opportunity_id)
    assert {chunk["source_type"] for chunk in chunks} == {
        None,
        SOURCE_TYPE_API,
    }
    transport = FakeTransport(
        {
            "answer": "The BOQ lists 12 switchgear panels.",
            "citations": [
                {
                    "document": "BOQ.pdf",
                    "page": 1,
                    "quote": "Bill of quantities: 12 switchgear panels.",
                }
            ],
        }
    )
    result = tender_chat(
        storage,
        opportunity_id,
        "How many switchgear panels are in the BOQ?",
        transport=transport,
        embedding_transport=transport,
    )
    assert result["citations"][0]["document"] == "BOQ.pdf"
    assert result["citations"][0]["source_url"] == (
        "https://example.org/tender/boq.pdf"
    )
    assert result["citations"][0]["verified"] is True


def test_old_chunk_table_is_migrated_to_nullable_document_id(tmp_path) -> None:
    db_path = tmp_path / "old.db"
    storage = Storage(db_path)
    storage.conn.execute("PRAGMA foreign_keys = OFF")
    storage.conn.executescript(
        """
        DROP TABLE tender_document_chunks;
        CREATE TABLE tender_document_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            opportunity_id INTEGER NOT NULL,
            document_id INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL,
            document_name TEXT NOT NULL,
            page INTEGER NOT NULL,
            section TEXT,
            source_url TEXT NOT NULL,
            text TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            embedding_model TEXT,
            embedding TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (document_id, chunk_index)
        );
        """
    )
    storage.conn.commit()
    storage.close()
    reopened = Storage(db_path)
    try:
        cols = {
            row["name"]: row
            for row in reopened.conn.execute(
                "PRAGMA table_info(tender_document_chunks)"
            )
        }
        assert cols["document_id"]["notnull"] == 0
        for name in (
            "source_type",
            "official_source_url",
            "field_name",
            "notice_reference",
        ):
            assert name in cols
    finally:
        reopened.close()
