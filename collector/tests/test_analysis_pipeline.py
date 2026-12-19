"""Offline tests for the on-demand tender analysis.

Every test uses a temporary SQLite file, a fake HTTP client and a stub
model transport. No test touches the network, a real model, the
production database or the documents folder.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest
from adapters.detail_generic import looks_like_document
from analysis.analyze import (
    NOT_FOUND,
    build_result,
    deterministic_fields,
    validate_quote,
)
from analysis.chat import _select_hits, answer_question, build_chunks, is_broad_question
from analysis.config import AnalysisSettings
from analysis.discover import (
    DocumentCandidate,
    discover,
    html_text,
    label_value_fields,
    linked_documents,
)
from analysis.extract import ExtractedDocument, extract_document
from analysis.fetch_docs import (
    STATUS_BLOCKED,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_TOO_LARGE,
    fetch_candidate,
    host_allowed,
    source_family,
)
from analysis.pipeline import _document_name, analyze_opportunity, tender_chat
from analysis.providers import ProviderError, ProviderSettings, ask_json
from documents import PageText
from http_client import RobotsDisallowedError
from models import NormalizedOpportunity
from storage import Storage

DEADLINE = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
SOURCE_URL = "https://epads.gov.pk/opportunities/federal/procurements/233733"
SBD_URL = "https://pa.epads.gov.pk/procurement/goods/224366/sbd"

PAGE_HTML = """
<html><head><title>EPADS</title>
<meta name="description" content="Public Procurement Regulatory Authority">
</head><body>
<nav>Home | Login</nav>
<h1>Supply of Laptops</h1>
<table>
  <tr><th>Department</th><td>Federal Directorate of Education</td></tr>
  <tr><th>Closing Date</th><td>Monday, January 15, 2027 11:00 AM</td></tr>
</table>
<p>Bids are invited from registered firms for the supply of 200 laptops.
The bid security is 2 percent of the estimated cost.</p>
<iframe src="https://pa.epads.gov.pk/procurement/goods/224366/sbd"></iframe>
<iframe src="https://www.googletagmanager.com/ns.html?id=GTM-X"></iframe>
</body></html>
"""


class FakeResponse:
    def __init__(
        self,
        status_code=200,
        text="",
        url="https://example.gov.pk/",
        content=None,
        headers=None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.url = url
        self.content = content if content is not None else text.encode()
        self.headers = headers or {}

    def json(self):
        return json.loads(self.content.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeClient:
    """Maps URL -> response; records every call."""

    def __init__(self, pages: dict[str, object] | None = None) -> None:
        self.pages = pages or {}
        self.calls: list[str] = []

    def get(self, url, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append(url)
        page = self.pages.get(url)
        if isinstance(page, Exception):
            raise page
        if page is None:
            raise AssertionError(f"unexpected fetch: {url}")
        return page


class FakeTransport:
    """Records model calls and returns a fixed JSON body."""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[dict] = []

    def post(self, url, **kwargs):  # noqa: ANN001, ANN003
        self.calls.append({"url": url, **kwargs})
        if "batchEmbedContents" in url:
            requests = (kwargs.get("json") or {}).get("requests") or []
            embeddings = []
            for request in requests:
                text = ""
                try:
                    text = request["content"]["parts"][0]["text"]
                except (KeyError, IndexError, TypeError):
                    pass
                digest = hashlib.sha256(text.encode("utf-8")).digest()
                embeddings.append(
                    {"values": [(b - 127.5) / 127.5 for b in digest]}
                )
            body = {"embeddings": embeddings}
        else:
            content = json.dumps(self.payload)
            if "generateContent" in url:
                body = {
                    "candidates": [{"content": {"parts": [{"text": content}]}}],
                    "usageMetadata": {"totalTokenCount": 42},
                }
            else:
                body = {"choices": [{"message": {"content": content}}]}
        return FakeResponse(status_code=200, content=json.dumps(body).encode(), text="")


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "analysis.db")
    try:
        yield st
    finally:
        st.close()


@pytest.fixture()
def opportunity_id(storage) -> int:
    source_id = storage.get_or_create_source("EPADS", "EpadsAdapter")
    storage.upsert_opportunity(
        NormalizedOpportunity(
            external_id="233733",
            title="Supply of Laptops",
            source_url=SOURCE_URL,
            source_name="EPADS",
            deadline=DEADLINE,
            document_urls=[],
        ),
        source_id,
    )
    rows = storage.conn.execute(
        "SELECT id FROM opportunities WHERE external_id = '233733'"
    ).fetchall()
    return int(rows[0]["id"])


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------


def test_discover_finds_embedded_document_and_ignores_tracking() -> None:
    client = FakeClient({SOURCE_URL: FakeResponse(text=PAGE_HTML, url=SOURCE_URL)})
    discovery = discover(
        {"source_url": SOURCE_URL, "external_id": "233733"}, client=client
    )
    urls = [candidate.url for candidate in discovery.candidates]
    assert urls == [SBD_URL]
    assert discovery.candidates[0].kind == "embedded viewer"
    assert "supply of 200 laptops" in discovery.text.lower()
    pairs = dict(discovery.fields)
    assert pairs.get("department") == "Federal Directorate of Education"


def test_discover_reports_robots_refusal() -> None:
    from analysis.discover import DiscoveryError

    client = FakeClient({SOURCE_URL: RobotsDisallowedError("robots says no")})
    with pytest.raises(DiscoveryError) as excinfo:
        discover({"source_url": SOURCE_URL}, client=client)
    assert "blocked by robots" in excinfo.value.reason


def test_html_text_drops_navigation_and_scripts() -> None:
    text = html_text("<nav>menu</nav><script>x()</script><p>Hello</p>")
    assert "menu" not in text and "x()" not in text and "Hello" in text


def test_label_value_fields_reads_table_rows() -> None:
    pairs = dict(label_value_fields(PAGE_HTML))
    assert pairs["closing date"].startswith("Monday, January 15, 2027")


def test_linked_documents_finds_the_pdf_inside_an_epads_viewer() -> None:
    html = (
        '<a class="btn" href="/procurement/SBD/p233733/bidding-document.pdf'
        '?download=true">Download Document</a>'
    )
    found = linked_documents(
        html, "https://pa.epads.gov.pk/procurement/goods/224366/sbd"
    )
    assert [item.url for item in found] == [
        "https://pa.epads.gov.pk/procurement/SBD/p233733/bidding-document.pdf?download=true"
    ]
    assert found[0].label == "Download Document"


# ---------------------------------------------------------------------------
# fetch guards (SSRF, size, robots, redirects)
# ---------------------------------------------------------------------------


def test_host_allowlist_allows_only_the_source_family() -> None:
    allowed = source_family(SOURCE_URL, "https://epads.gov.pk")
    assert host_allowed("https://pa.epads.gov.pk/x/sbd", allowed) is True
    assert host_allowed("https://epads.gov.pk/files/a.pdf", allowed) is True
    assert host_allowed("http://127.0.0.1:8000/admin", allowed) is False
    assert host_allowed("http://169.254.169.254/latest/meta-data", allowed) is False
    assert host_allowed("https://evil.example/x.pdf", allowed) is False


def test_ssrf_guard_blocks_an_internal_address() -> None:
    client = FakeClient({})
    result = fetch_candidate(
        DocumentCandidate("http://127.0.0.1:8017/opportunities", None, "file", "t"),
        allowed_hosts=source_family(SOURCE_URL, None),
        client=client,
    )
    assert result.status == STATUS_ERROR
    assert "outside the tender's source family" in (result.reason or "")
    assert client.calls == []


def test_size_cap_refuses_a_large_document_without_reading_it() -> None:
    client = FakeClient(
        {SBD_URL: FakeResponse(headers={"Content-Length": str(50 * 1024 * 1024)})}
    )
    result = fetch_candidate(
        DocumentCandidate(SBD_URL, "SBD", "embedded viewer", "iframe"),
        allowed_hosts=source_family(SOURCE_URL, None),
        client=client,
    )
    assert result.status == STATUS_TOO_LARGE
    assert result.data is None


def test_size_cap_also_applies_to_the_body_without_a_length_header() -> None:
    big = b"%PDF-1.4 " + b"0" * (2 * 1024 * 1024)
    client = FakeClient({SBD_URL: FakeResponse(content=big)})
    result = fetch_candidate(
        DocumentCandidate(SBD_URL, "SBD", "embedded viewer", "iframe"),
        allowed_hosts=source_family(SOURCE_URL, None),
        client=client,
        settings=AnalysisSettings(max_document_bytes=1024 * 1024),
    )
    assert result.status == STATUS_TOO_LARGE


def test_robots_refusal_is_a_reported_status() -> None:
    client = FakeClient({SBD_URL: RobotsDisallowedError("disallowed")})
    result = fetch_candidate(
        DocumentCandidate(SBD_URL, "SBD", "embedded viewer", "iframe"),
        allowed_hosts=source_family(SOURCE_URL, None),
        client=client,
    )
    assert result.status == STATUS_BLOCKED


def test_cross_host_redirect_is_refused() -> None:
    class Redirecting(FakeClient):
        def get(self, url, **kwargs):  # noqa: ANN001, ANN003
            self.calls.append(url)
            return FakeResponse(status_code=302, headers={"Location": "http://127.0.0.1/x"})

    client = Redirecting({})
    result = fetch_candidate(
        DocumentCandidate(SBD_URL, "SBD", "embedded viewer", "iframe"),
        allowed_hosts=source_family(SOURCE_URL, None),
        client=client,
    )
    assert result.status == STATUS_ERROR
    assert "redirect leaves" in (result.reason or "")


def test_document_is_fetched_when_host_is_in_the_family() -> None:
    client = FakeClient(
        {SBD_URL: FakeResponse(content=b"%PDF-1.4 fake", headers={"Content-Type": "application/pdf"})}
    )
    result = fetch_candidate(
        DocumentCandidate(SBD_URL, "SBD", "embedded viewer", "iframe"),
        allowed_hosts=source_family(SOURCE_URL, None),
        client=client,
    )
    assert result.status == STATUS_OK
    assert result.mime_type == "application/pdf"


# ---------------------------------------------------------------------------
# extract
# ---------------------------------------------------------------------------


def test_extract_reads_html_viewer_as_text() -> None:
    extracted = extract_document(b"<html><body><p>Bidding document</p></body></html>", "text/html")
    assert extracted.status == "ok"
    assert extracted.pages[0].page_number == 1
    assert "Bidding document" in extracted.text


def test_extract_reports_unsupported_type() -> None:
    extracted = extract_document(b"xxx", "image/png")
    assert extracted.status == "unsupported"


def test_extract_reads_xlsx_rows() -> None:
    import io

    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Bid security", "2 percent"])
    sheet.append(["Deadline", "15 January 2027"])
    buffer = io.BytesIO()
    book.save(buffer)
    extracted = extract_document(
        buffer.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    assert extracted.status == "ok"
    assert "Bid security | 2 percent" in extracted.text
    assert "Deadline | 15 January 2027" in extracted.text


# ---------------------------------------------------------------------------
# evidence verification
# ---------------------------------------------------------------------------

SOURCES = [
    ("Tender page", 1, "The bid security is 2 percent of the estimated cost."),
    ("SBD.pdf", 3, "Bidders must have five years of relevant experience."),
]


def test_quote_on_the_cited_page_verifies() -> None:
    assert validate_quote(
        "Bidders must have five years of relevant experience.",
        "SBD.pdf",
        3,
        SOURCES,
    )


def test_quote_from_another_page_is_unverified() -> None:
    assert not validate_quote(
        "Bidders must have five years of relevant experience.",
        "SBD.pdf",
        1,
        SOURCES,
    )


def test_wrong_document_name_is_unverified() -> None:
    assert not validate_quote(
        "The bid security is 2 percent of the estimated cost.",
        "Other.pdf",
        1,
        SOURCES,
    )


def test_build_result_marks_unverified_fields() -> None:
    result = build_result(
        {
            "bid_security": {
                "value": "2 percent",
                "evidence_quote": "The bid security is 2 percent of the estimated cost.",
                "document": "Tender page",
                "page": 1,
            },
            "experience": {
                "value": "ten years",
                "evidence_quote": "Ten years of experience required.",
                "document": "SBD.pdf",
                "page": 3,
            },
        },
        SOURCES,
        provider="stub",
        model="stub",
    )
    assert result.fields["bid_security"]["status"] == "verified"
    assert result.fields["experience"]["status"] == "unverified"
    assert result.fields["summary"]["value"] == NOT_FOUND


def test_deterministic_fields_quote_the_page_label() -> None:
    result = deterministic_fields(
        [("Closing Date", "Monday, January 15, 2027 11:00 AM")], SOURCES
    )
    field = result.fields["submission_deadline"]
    assert field["status"] in ("verified", "unverified")
    assert field["value"] == "Monday, January 15, 2027 11:00 AM"


# ---------------------------------------------------------------------------
# provider, cache, force, chat
# ---------------------------------------------------------------------------


@pytest.fixture()
def gemini_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_MODEL", "gemini-test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def _run(storage, opportunity_id, transport, *, force=False):
    client = FakeClient(
        {
            SOURCE_URL: FakeResponse(text=PAGE_HTML, url=SOURCE_URL),
            SBD_URL: FakeResponse(
                content=b"%PDF-1.4 fake", headers={"Content-Type": "application/pdf"}
            ),
        }
    )
    return analyze_opportunity(
        storage,
        opportunity_id,
        client=client,
        transport=transport,
        force=force,
        use_ocr=False,
    )


def test_pipeline_verifies_model_fields_and_caches(
    storage, opportunity_id, gemini_env
) -> None:
    transport = FakeTransport(
        {
            "summary": {
                "value": "Supply of 200 laptops for a federal directorate.",
                "evidence_quote": "Bids are invited from registered firms for the supply of 200 laptops.",
                "document": "Tender page",
                "page": 1,
            },
            "bid_security": {
                "value": "2 percent of estimated cost",
                "evidence_quote": "The bid security is 2 percent of the estimated cost.",
                "document": "Tender page",
                "page": 1,
            },
        }
    )
    first = _run(storage, opportunity_id, transport)
    assert first["status"] == "ready"
    assert first["fields"]["bid_security"]["status"] == "verified"
    assert len(transport.calls) == 1
    assert any(document["status"] == "ok" for document in first["documents"])

    second = _run(storage, opportunity_id, transport)
    assert second.get("cached") is True
    assert len(transport.calls) == 1, "a cached analysis must not call the model"

    third = _run(storage, opportunity_id, transport, force=True)
    assert not third.get("cached")
    assert len(transport.calls) == 2


def test_pipeline_without_provider_still_returns_fields(
    storage, opportunity_id, monkeypatch
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    result = _run(storage, opportunity_id, None)
    assert result["status"] == "ready"
    assert result["provider"] == "deterministic"
    assert result["fields"]["submission_deadline"]["value"] != NOT_FOUND


def test_pipeline_reports_a_blocked_page(storage, opportunity_id) -> None:
    client = FakeClient({SOURCE_URL: RobotsDisallowedError("no")})
    result = analyze_opportunity(storage, opportunity_id, client=client)
    assert result["status"] == "failed"
    assert "robots" in result["error"]
    row = storage.get_tender_analysis(opportunity_id)
    assert row["status"] == "failed"


def test_unknown_opportunity_raises(storage) -> None:
    with pytest.raises(LookupError):
        analyze_opportunity(storage, 999999)


class _FailingTransport:
    def __init__(self, message: str) -> None:
        self.message = message

    def post(self, url, **kwargs):  # noqa: ANN001, ANN003
        raise RuntimeError(self.message)


def test_provider_uses_a_header_and_never_leaks_the_key() -> None:
    seen: dict = {}

    class _Capturing:
        def post(self, url, **kwargs):  # noqa: ANN001, ANN003
            seen.update(kwargs)
            raise RuntimeError(f"failed at {url}?key={kwargs['headers']['x-goog-api-key']}")

    settings = ProviderSettings("gemini", "gemini-test", "secret-key")
    try:
        ask_json("system", "user", settings=settings, transport=_Capturing())
    except ProviderError as exc:
        assert "secret-key" not in str(exc)
        assert "[REDACTED]" in str(exc)
    else:
        raise AssertionError("the transport error must surface as ProviderError")
    assert seen["headers"] == {"x-goog-api-key": "secret-key"}
    assert "key" not in seen, "the key must not be a query parameter"


def test_gemini_404_does_not_expose_the_key() -> None:
    settings = ProviderSettings("gemini", "gemini-test", "secret-key")
    try:
        ask_json(
            "system",
            "user",
            settings=settings,
            transport=_FailingTransport("404 at https://example.test?key=secret-key"),
        )
    except ProviderError as exc:
        assert "secret-key" not in str(exc)
        assert "[REDACTED]" in str(exc)


def test_chat_normalizes_a_page_header_in_the_document_name(
    gemini_env
) -> None:
    transport = FakeTransport(
        {
            "answer": "Ten years.",
            "citations": [
                {
                    "document": "SBD.pdf | PAGE 3",
                    "page": 3,
                    "quote": "Bidders must have five years of relevant experience.",
                }
            ],
        }
    )
    result = answer_question(
        "experience", SOURCES, transport=transport
    )
    assert result["citations"][0]["document"] == "SBD.pdf"
    assert result["citations"][0]["verified"] is True


def test_deterministic_fields_read_specifications_and_delivery_schedule() -> None:
    sources = [
        (
            "Tender page",
            1,
            "Delivery Period: 60 days Technical Specification: Core i5 laptops",
        )
    ]
    result = deterministic_fields(
        [
            ("Delivery Period", "60 days"),
            ("Technical Specification", "Core i5 laptops"),
        ],
        sources,
    )
    assert result.fields["delivery_schedule"]["value"] == "60 days"
    assert result.fields["specifications"]["value"] == "Core i5 laptops"
    assert result.fields["delivery_schedule"]["status"] == "verified"


def test_default_limits_cover_a_303_page_tender_package() -> None:
    from analysis.analyze import render_sources

    settings = AnalysisSettings()
    assert settings.max_pages >= 1000
    assert settings.max_prompt_chars >= 1_000_000
    sources = [
        ("SBD.pdf", page, "tender clause text " * 100)
        for page in range(1, 304)
    ]
    rendered = render_sources(sources, cap=settings.max_prompt_chars)
    assert len(rendered) > 400_000
    assert "PAGE 303" in rendered


def test_document_citations_use_file_name_for_generic_labels() -> None:
    url = "https://pa.epads.gov.pk/procurement/SBD/p233733/bidding-document.pdf?download=true"
    assert _document_name(url, "Download Document") == "bidding-document.pdf"
    assert _document_name(url, "Annexure A") == "Annexure A"


def test_chat_without_retrieval_says_not_found() -> None:
    result = answer_question("what is the moon made of", [("Tender page", 1, "laptops")])
    assert result["answer"] == NOT_FOUND
    assert result["citations"] == []


def test_chat_without_a_verified_citation_says_not_found(gemini_env) -> None:
    transport = FakeTransport({"answer": "Ten years.", "citations": []})
    result = answer_question("experience", SOURCES, transport=transport)
    assert result["answer"] == NOT_FOUND
    assert result["citations"] == []


def test_chat_returns_verified_citation(storage, opportunity_id, gemini_env) -> None:
    _run(storage, opportunity_id, FakeTransport({}))
    transport = FakeTransport(
        {
            "answer": "The bid security is 2 percent of the estimated cost.",
            "citations": [
                {
                    "document": "Tender page",
                    "page": 1,
                    "quote": "The bid security is 2 percent of the estimated cost.",
                }
            ],
        }
    )
    result = tender_chat(storage, opportunity_id, "What is the bid security?", transport=transport)
    assert result["citations"][0]["verified"] is True
    assert "2 percent" in result["answer"]
    history = storage.list_tender_chat_messages(opportunity_id)
    assert [item["role"] for item in history][-2:] == ["user", "assistant"]


def test_broad_question_retrieves_chunks_across_pages() -> None:
    page_texts = [
        ("SBD.pdf", page, f"General clause {page} " + "lorem ipsum " * 120)
        for page in range(1, 8)
    ]
    chunks = build_chunks(page_texts)
    assert is_broad_question("Summarize the document") is True
    hits = _select_hits(chunks, "Summarize the document", None)
    assert len(hits) >= 4
    assert {hit.page for hit in hits} == {1, 2, 3, 4, 5, 6, 7}


def test_follow_up_question_uses_history_for_retrieval_and_prompt(gemini_env) -> None:
    transport = FakeTransport(
        {
            "answer": "The bid security is 2 percent of the estimated cost.",
            "citations": [
                {
                    "document": "Tender page",
                    "page": 1,
                    "quote": "The bid security is 2 percent of the estimated cost.",
                }
            ],
        }
    )
    history = [
        {"role": "user", "message": "What is the bid security?"},
        {"role": "assistant", "message": "The bid security is 2 percent."},
    ]
    result = answer_question(
        "And what about that?",
        SOURCES,
        transport=transport,
        history=history,
    )
    assert result["citations"][0]["verified"] is True
    prompt = str(transport.calls[0]["json"]["contents"][0]["parts"][0]["text"])
    assert "CONVERSATION HISTORY" in prompt
    assert "What is the bid security?" in prompt


def test_existing_chat_table_is_migrated_with_user_id(tmp_path) -> None:
    db_path = tmp_path / "old.db"
    old = Storage(db_path)
    old.conn.execute("DROP INDEX idx_tender_chat_user")
    old.conn.execute("ALTER TABLE tender_chat_messages DROP COLUMN user_id")
    old.conn.commit()
    old.close()

    reopened = Storage(db_path)
    try:
        columns = {
            row["name"]
            for row in reopened.conn.execute(
                "PRAGMA table_info(tender_chat_messages)"
            )
        }
        assert "user_id" in columns
    finally:
        reopened.close()


def test_chunks_keep_page_numbers() -> None:
    chunks = build_chunks([("a.pdf", 7, "word " * 200)])
    assert all(chunk.document == "a.pdf" and chunk.page == 7 for chunk in chunks)


def test_document_rows_are_stored_without_files(storage, opportunity_id, gemini_env) -> None:
    _run(storage, opportunity_id, FakeTransport({}))
    documents = storage.get_documents(opportunity_id)
    assert documents, "the discovered document must be stored"
    assert all(document.get("storage_path") is None for document in documents)
    assert any(document.get("access_status") == "ok" for document in documents)


def test_looks_like_document_helper_still_matches_download_endpoints() -> None:
    assert looks_like_document("https://epms.ppra.gov.pk/pdf?file=abc")


# ---------------------------------------------------------------------------
# RAG chunks, embeddings, reuse, source URLs
# ---------------------------------------------------------------------------


def _fake_extract(*_args, **_kwargs) -> ExtractedDocument:
    return ExtractedDocument(
        pages=[
            PageText(
                1,
                "Bids are invited from registered firms for the supply of 200 "
                "laptops. The bid security is 2 percent of the estimated cost.",
                "text",
            )
        ],
        method="text",
        status="ok",
    )


def _model_payload() -> dict:
    return {
        "summary": {
            "value": "Supply of 200 laptops for a federal directorate.",
            "evidence_quote": "Bids are invited from registered firms for the supply of 200 laptops.",
            "document": "Tender page",
            "page": 1,
        },
        "bid_security": {
            "value": "2 percent of estimated cost",
            "evidence_quote": "The bid security is 2 percent of the estimated cost.",
            "document": "Tender page",
            "page": 1,
        },
    }


def test_pipeline_stores_chunks_embeddings_and_reuses_unchanged(
    storage, opportunity_id, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr("analysis.pipeline.extract_document", _fake_extract)
    transport = FakeTransport(_model_payload())
    first = _run(storage, opportunity_id, transport)
    assert first["status"] == "ready"
    assert first["fields"]["bid_security"]["source_url"] == SOURCE_URL

    chunks = storage.get_tender_document_chunks(opportunity_id)
    assert chunks
    assert all(row["embedding"] for row in chunks)
    assert {row["source_url"] for row in chunks} == {SBD_URL}
    assert sum("batchEmbedContents" in call["url"] for call in transport.calls) == 1
    assert sum("generateContent" in call["url"] for call in transport.calls) == 1

    calls_after_first = len(transport.calls)
    second = _run(storage, opportunity_id, transport)
    assert second.get("cached") is True
    assert second["documents"][0].get("reused") is True
    assert len(transport.calls) == calls_after_first
    assert storage.get_tender_analysis(opportunity_id)["status"] == "ready"


def test_pipeline_reprocesses_only_a_changed_document(
    storage, opportunity_id, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr("analysis.pipeline.extract_document", _fake_extract)
    transport = FakeTransport(_model_payload())
    first = _run(storage, opportunity_id, transport)
    assert first["status"] == "ready"
    calls_after_first = len(transport.calls)

    changed_client = FakeClient(
        {
            SOURCE_URL: FakeResponse(text=PAGE_HTML, url=SOURCE_URL),
            SBD_URL: FakeResponse(
                content=b"%PDF-1.4 changed",
                headers={"Content-Type": "application/pdf"},
            ),
        }
    )
    changed = analyze_opportunity(
        storage,
        opportunity_id,
        client=changed_client,
        transport=transport,
        use_ocr=False,
    )
    assert not changed.get("cached")
    assert changed["documents"][0].get("reused") is False
    assert len(transport.calls) > calls_after_first
    assert storage.get_tender_document_chunks(opportunity_id)


def test_tender_chat_uses_embeddings_and_includes_source_url(
    storage, opportunity_id, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr("analysis.pipeline.extract_document", _fake_extract)
    assert _run(storage, opportunity_id, FakeTransport(_model_payload()))["status"] == "ready"
    chat_transport = FakeTransport(
        {
            "answer": "The bid security is 2 percent of the estimated cost.",
            "citations": [
                {
                    "document": "Embedded document viewer",
                    "page": 1,
                    "quote": "The bid security is 2 percent of the estimated cost.",
                }
            ],
        }
    )
    result = tender_chat(
        storage,
        opportunity_id,
        "What is the bid security?",
        transport=chat_transport,
        embedding_transport=chat_transport,
    )
    assert result["answer"] == "The bid security is 2 percent of the estimated cost."
    citation = result["citations"][0]
    assert citation["document"] == "Embedded document viewer"
    assert citation["page"] == 1
    assert citation["source_url"] == SBD_URL
    assert citation["verified"] is True
    assert any("batchEmbedContents" in call["url"] for call in chat_transport.calls)


def test_tender_chat_absent_question_stays_not_found_with_chunks(
    storage, opportunity_id, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr("analysis.pipeline.extract_document", _fake_extract)
    assert _run(storage, opportunity_id, FakeTransport(_model_payload()))["status"] == "ready"
    chat_transport = FakeTransport({"answer": "must not be used", "citations": []})
    result = tender_chat(
        storage,
        opportunity_id,
        "What is the serial number of the manufactured device?",
        transport=chat_transport,
        embedding_transport=chat_transport,
    )
    assert result["answer"] == NOT_FOUND
    assert result["citations"] == []
    assert not any("generateContent" in call["url"] for call in chat_transport.calls)


def test_tender_chat_keeps_separate_history_per_user(
    storage, opportunity_id, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr("analysis.pipeline.extract_document", _fake_extract)
    assert _run(storage, opportunity_id, FakeTransport(_model_payload()))["status"] == "ready"
    answer = {
        "answer": "The bid security is 2 percent of the estimated cost.",
        "citations": [
            {
                "document": "Embedded document viewer",
                "page": 1,
                "quote": "The bid security is 2 percent of the estimated cost.",
            }
        ],
    }
    first = tender_chat(
        storage,
        opportunity_id,
        "What is the bid security?",
        transport=FakeTransport(answer),
        user_id="device-a",
    )
    second = tender_chat(
        storage,
        opportunity_id,
        "Bid security amount?",
        transport=FakeTransport(answer),
        user_id="device-b",
    )
    assert len(first["history"]) == 2
    assert len(second["history"]) == 2
    a_messages = storage.list_tender_chat_messages(
        opportunity_id, user_id="device-a"
    )
    b_messages = storage.list_tender_chat_messages(
        opportunity_id, user_id="device-b"
    )
    assert [item["message"] for item in a_messages if item["role"] == "user"] == [
        "What is the bid security?"
    ]
    assert [item["message"] for item in b_messages if item["role"] == "user"] == [
        "Bid security amount?"
    ]
    assert len(storage.list_tender_chat_messages(opportunity_id)) == 4


def test_pipeline_handles_multiple_attachments_and_new_documents(
    storage, opportunity_id, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr("analysis.pipeline.extract_document", _fake_extract)
    first_pdf = "https://pa.epads.gov.pk/procurement/SBD/p233733/bidding-document.pdf?download=true"
    second_pdf = "https://pa.epads.gov.pk/procurement/SBD/p233733/annexure.pdf"

    def page_html(links: list[tuple[str, str]]) -> str:
        anchors = "".join(
            f'<a href="{url}">{label}</a>' for url, label in links
        )
        return (
            "<html><head><title>EPADS</title></head><body>"
            "<h1>Supply of Laptops</h1>"
            "<p>Bids are invited from registered firms for the supply of "
            "200 laptops. The bid security is 2 percent of the estimated "
            "cost.</p>"
            f"{anchors}</body></html>"
        )

    transport = FakeTransport(_model_payload())
    one = FakeClient(
        {
            SOURCE_URL: FakeResponse(
                text=page_html([(first_pdf, "Download Document")]),
                url=SOURCE_URL,
            ),
            first_pdf: FakeResponse(
                content=b"%PDF-1.4 one",
                headers={"Content-Type": "application/pdf"},
                url=first_pdf,
            ),
        }
    )
    first = analyze_opportunity(
        storage, opportunity_id, client=one, transport=transport, use_ocr=False
    )
    assert first["status"] == "ready"
    assert len(first["documents"]) == 1
    assert first["documents"][0]["name"] == "bidding-document.pdf"

    two = FakeClient(
        {
            SOURCE_URL: FakeResponse(
                text=page_html(
                    [
                        (first_pdf, "Download Document"),
                        (second_pdf, "Annexure"),
                    ]
                ),
                url=SOURCE_URL,
            ),
            first_pdf: FakeResponse(
                content=b"%PDF-1.4 one",
                headers={"Content-Type": "application/pdf"},
                url=first_pdf,
            ),
            second_pdf: FakeResponse(
                content=b"%PDF-1.4 two",
                headers={"Content-Type": "application/pdf"},
                url=second_pdf,
            ),
        }
    )
    second = analyze_opportunity(
        storage, opportunity_id, client=two, transport=transport, use_ocr=False
    )
    assert second["status"] == "ready"
    assert len(second["documents"]) == 2
    reused = {doc["name"]: doc.get("reused") for doc in second["documents"]}
    assert reused == {"bidding-document.pdf": True, "Annexure": False}
    chunks = storage.get_tender_document_chunks(opportunity_id)
    assert {row["source_url"] for row in chunks} == {first_pdf, second_pdf}


def test_pipeline_reports_embedding_progress_stage(
    storage, opportunity_id, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr("analysis.pipeline.extract_document", _fake_extract)
    stages: list[str] = []
    from analysis import store as store_module

    original = store_module.save_status

    def record(storage_arg, opp_id, **kwargs):  # noqa: ANN001, ANN003
        if kwargs.get("stage"):
            stages.append(str(kwargs["stage"]))
        return original(storage_arg, opp_id, **kwargs)

    monkeypatch.setattr(store_module, "save_status", record)
    _run(storage, opportunity_id, FakeTransport(_model_payload()))
    assert "reading_documents" in stages
    assert "embedding_documents" in stages
    assert "analyzing" in stages


def test_epads_hook_reuses_fetched_page_without_second_get(
    storage, opportunity_id, monkeypatch
) -> None:
    """An adapter able to parse HTML must not re-fetch through its own client.

    Regression guard: making EPADS a detail-capable adapter previously let
    discover() call enrich_listing(), which used a fresh PoliteClient and
    added an extra, unfetched document to the result.
    """
    from adapters.epads import EpadsAdapter

    monkeypatch.setattr(
        "analysis.pipeline.adapter_for", lambda source_name: EpadsAdapter(offline=True)
    )
    html = (
        "<html><body><p>Bids are invited from registered firms for the "
        "supply of 200 laptops with a two percent bid security.</p>"
        '<a href="https://pa.epads.gov.pk/boq.pdf">BOQ</a></body></html>'
    )
    client = FakeClient(
        {SOURCE_URL: FakeResponse(text=html, url=SOURCE_URL)}
    )

    def forbid_fetch(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("adapter must not re-fetch during discovery")

    adapter = EpadsAdapter(offline=True)
    monkeypatch.setattr(adapter, "enrich_listing", forbid_fetch)
    monkeypatch.setattr("analysis.pipeline.adapter_for", lambda source_name: adapter)

    result = analyze_opportunity(
        storage, opportunity_id, client=client, use_ocr=False
    )
    assert result["status"] == "ready"
    assert result["documents"][0]["url"] == "https://pa.epads.gov.pk/boq.pdf"
