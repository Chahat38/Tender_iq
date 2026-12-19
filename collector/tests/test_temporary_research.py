"""Offline tests for the temporary research-session and agent path.

No test in this module uses the network, a real model, Supabase, or the
production database. All model calls are injected transports; all HTTP
fetches are injected clients.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from analysis import pipeline as pipeline_module
from analysis.config import AnalysisSettings
from analysis.discover import discover
from analysis.fetch_docs import validate_target_url
from analysis.pipeline import EXPIRED_ANSWER, analyze_opportunity, tender_chat
from analysis.providers import ToolCall, ask_json, ask_tools
from analysis.relevance import relevant_links
from analysis.research import research_tender
from analysis.session import (
    SessionChunk,
    SessionExpiredError,
    SessionManager,
    stamp,
    utc_now,
)
from documents import PageText
from fastapi.testclient import TestClient
from models import NormalizedOpportunity
from storage import Storage

from api import create_app

SOURCE_URL = "https://epads.gov.pk/opportunities/federal/procurements/121966"
PAGE_URL = "https://epads.gov.pk/opportunities/federal/procurements/121966/details"
PDF_URL = "https://pa.epads.gov.pk/procurement/goods/121966/sbd.pdf"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        url: str = SOURCE_URL,
        content: bytes | None = None,
        headers: dict | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.url = url
        self.content = content if content is not None else text.encode("utf-8")
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return json.loads(self.content.decode("utf-8"))


class FakeClient:
    def __init__(self, pages: dict[str, FakeResponse]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def get(self, url: str, **_kwargs) -> FakeResponse:
        self.calls.append(url)
        response = self.pages.get(url)
        if response is None:
            raise AssertionError(f"unexpected fetch: {url}")
        return response


class FakeTransport:
    """Gemini-shaped transport with a fixed JSON model answer."""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[dict] = []

    def post(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        body = {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(self.payload)}]
                    }
                }
            ],
            "usageMetadata": {"totalTokenCount": 7},
        }
        return FakeResponse(content=json.dumps(body).encode("utf-8"))


class ToolTransport:
    """Returns scripted Gemini tool calls, then an empty final turn."""

    def __init__(self, script: list[list[dict]]) -> None:
        self.script = script
        self.calls: list[dict] = []

    def post(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        step = min(len(self.calls) - 1, len(self.script) - 1)
        parts: list[dict] = []
        for tool_call in self.script[step]:
            parts.append(
                {
                    "functionCall": {
                        "name": tool_call["name"],
                        "args": tool_call.get("args", {}),
                    }
                }
            )
        if not parts:
            parts.append({"text": json.dumps({"reason": "done"})})
        body = {
            "candidates": [{"content": {"parts": parts}}],
            "usageMetadata": {"totalTokenCount": 3},
        }
        return FakeResponse(content=json.dumps(body).encode("utf-8"))


SOURCE_HTML = """
<html><body>
<h1>Supply of Laptops</h1>
<p>Bids are invited from registered firms for the supply of 200 laptops.
The bid security is 2 percent of the estimated cost.</p>
<a href="/details">Tender details and eligibility criteria</a>
<a href="/sbd.pdf">Download SBD</a>
<a href="/login">Login</a>
</body></html>
"""

DETAILS_HTML = """
<html><body><h1>Eligibility criteria</h1>
<p>Bidders must have five years of relevant experience.</p>
</body></html>
"""


def _seed(storage: Storage) -> int:
    source_id = storage.get_or_create_source("EPADS", "EpadsAdapter")
    storage.upsert_opportunity(
        NormalizedOpportunity(
            external_id="121966",
            title="Supply of Laptops",
            source_url=SOURCE_URL,
            source_name="EPADS",
        ),
        source_id,
    )
    row = storage.conn.execute(
        "SELECT id FROM opportunities WHERE external_id = '121966'"
    ).fetchone()
    return int(row["id"])


def _fake_extract(*_args, **_kwargs):
    from analysis.extract import ExtractedDocument

    return ExtractedDocument(
        pages=[
            PageText(
                1,
                "Bids are invited from registered firms for the supply of "
                "200 laptops. The bid security is 2 percent of the estimated cost.",
                "text",
            )
        ],
        method="text",
        status="ok",
    )


@pytest.fixture()
def gemini_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_MODEL", "gemini-test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


@pytest.fixture()
def db(tmp_path):
    storage = Storage(tmp_path / "research.db")
    try:
        yield storage
    finally:
        storage.close()


# ---------------------------------------------------------------------------
# ephemeral sessions
# ---------------------------------------------------------------------------


def test_session_manager_expires_and_isolates(tmp_path) -> None:
    manager = SessionManager(tmp_path / "sessions", ttl_seconds=60)
    session = manager.create(1, source_url=SOURCE_URL)
    session.chunks.append(SessionChunk("SBD.pdf", 1, "bid security", SOURCE_URL))
    manager.save(session, touch=False)

    loaded = manager.load_strict(session.session_id, opportunity_id=1)
    assert loaded.chunks[0].document == "SBD.pdf"
    with pytest.raises(LookupError):
        manager.load_strict(session.session_id, opportunity_id=2)

    expired = stamp(utc_now() - timedelta(seconds=5))
    loaded.expires_at = expired
    manager.save(loaded, touch=False)
    with pytest.raises(SessionExpiredError):
        manager.load_strict(session.session_id, opportunity_id=1)
    assert manager.cleanup_expired() == 0, "expired session was removed on load"


def test_relevance_keeps_tender_links_and_drops_navigation() -> None:
    links = relevant_links(
        SOURCE_HTML,
        SOURCE_URL,
        allowed_hosts={"epads.gov.pk"},
        title="Supply of Laptops",
    )
    assert [link.url for link in links] == ["https://epads.gov.pk/details"]
    assert "eligibility" in (links[0].label or "").lower()


# ---------------------------------------------------------------------------
# SSRF and tool calling
# ---------------------------------------------------------------------------


def test_duplicate_documents_are_deduplicated_by_content_hash() -> None:
    html = """
    <html><body><h1>Duplicate attachments</h1>
    <a href="/a.pdf">Tender document A</a>
    <a href="/b.pdf">Tender document B</a>
    </body></html>
    """
    urls = {
        SOURCE_URL: FakeResponse(text=html, url=SOURCE_URL),
        "https://epads.gov.pk/a.pdf": FakeResponse(
            content=b"%PDF-1.4 identical",
            headers={"Content-Type": "application/pdf"},
            url="https://epads.gov.pk/a.pdf",
        ),
        "https://epads.gov.pk/b.pdf": FakeResponse(
            content=b"%PDF-1.4 identical",
            headers={"Content-Type": "application/pdf"},
            url="https://epads.gov.pk/b.pdf",
        ),
    }
    discovery = discover({"source_url": SOURCE_URL, "title": "Laptops"}, client=FakeClient(urls))
    outcome = research_tender(
        {"source_url": SOURCE_URL, "title": "Laptops"},
        discovery,
        client=FakeClient(urls),
        settings=AnalysisSettings(research_pages=0),
        extractor=_fake_extract,
        use_ocr=False,
    )
    assert len(outcome.documents) == 1
    assert any("duplicate document skipped" in note for note in outcome.notes)


def test_ssrf_validator_blocks_private_targets_and_dns() -> None:
    allowed = {"epads.gov.pk"}
    with pytest.raises(ValueError, match="only http"):
        validate_target_url("file:///etc/passwd", allowed)
    with pytest.raises(ValueError, match="private or reserved"):
        validate_target_url("http://127.0.0.1/admin", {"127.0.0.1"})
    with pytest.raises(ValueError, match="credentials"):
        validate_target_url("https://user:pass@epads.gov.pk/x", allowed)

    def private_dns(_host, _family, _socktype):
        return [(2, 1, 6, "", ("10.0.0.5", 80))]

    with pytest.raises(ValueError, match="private address"):
        validate_target_url(
            "https://epads.gov.pk/x", allowed, resolve_dns=True, resolver=private_dns
        )
    validate_target_url("https://epads.gov.pk/x", allowed)


def test_ask_tools_reads_gemini_function_calls(gemini_env) -> None:
    body = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "functionCall": {
                                "name": "fetch_page",
                                "args": {"url": PAGE_URL},
                            }
                        }
                    ]
                }
            }
        ]
    }
    transport = FakeTransport({})
    transport.post = lambda url, **kwargs: FakeResponse(  # type: ignore[assignment]
        content=json.dumps(body).encode("utf-8")
    )
    answer = ask_tools(
        "system",
        "user",
        [{"name": "fetch_page", "description": "x", "parameters": {}}],
        transport=transport,
    )
    assert answer.tool_calls == [ToolCall("fetch_page", {"url": PAGE_URL})]
    assert answer.final is None


def test_research_agent_uses_real_tool_results(gemini_env) -> None:
    client = FakeClient(
        {
            SOURCE_URL: FakeResponse(text=SOURCE_HTML, url=SOURCE_URL),
            PAGE_URL: FakeResponse(text=DETAILS_HTML, url=PAGE_URL),
            PDF_URL: FakeResponse(
                content=b"%PDF-1.4",
                headers={"Content-Type": "application/pdf"},
                url=PDF_URL,
            ),
        }
    )
    discovery = discover(
        {"source_url": SOURCE_URL, "title": "Supply of Laptops"}, client=client
    )
    transport = ToolTransport(
        [
            [{"name": "fetch_page", "args": {"url": PAGE_URL}}],
            [{"name": "finish", "args": {"reason": "enough evidence"}}],
        ]
    )
    settings = AnalysisSettings(research_agent=True, research_pages=0)
    outcome = research_tender(
        {"source_url": SOURCE_URL, "title": "Supply of Laptops"},
        discovery,
        client=client,
        settings=settings,
        transport=transport,
        extractor=_fake_extract,
        use_ocr=False,
    )
    assert [call["name"] for call in outcome.tool_calls] == [
        "fetch_page",
        "finish",
    ]
    assert any("five years" in text for _name, _page, text in outcome.pages)
    assert PAGE_URL in client.calls


def test_ask_json_retries_a_rate_limited_response(gemini_env, monkeypatch) -> None:
    from analysis import providers

    monkeypatch.setattr(providers.time, "sleep", lambda _seconds: None)
    payload = {"ok": True}
    valid = {
        "candidates": [
            {"content": {"parts": [{"text": json.dumps(payload)}]}}
        ]
    }
    calls: list[int] = []

    class RateLimitedTransport:
        def post(self, _url, **_kwargs):
            calls.append(1)
            if len(calls) == 1:
                return FakeResponse(
                    status_code=429,
                    content=json.dumps({"error": "slow down"}).encode("utf-8"),
                )
            return FakeResponse(content=json.dumps(valid).encode("utf-8"))

    answer = ask_json(
        "system", "user", transport=RateLimitedTransport(), retry_attempts=2
    )
    assert answer.data == payload
    assert len(calls) == 2


def test_pdf_page_cap_is_reported_instead_of_silently_truncating(
    monkeypatch,
) -> None:
    from analysis import extract as extract_module
    from documents import PageText

    monkeypatch.setattr(
        extract_module,
        "_pdfplumber_text_pages",
        lambda *_args, **_kwargs: [PageText(1, "first page text", "text")],
    )
    monkeypatch.setattr(extract_module, "_pdf_page_count", lambda _data: 3)
    monkeypatch.setattr(extract_module, "_pdfplumber_pages", lambda *_a, **_k: [])
    extracted = extract_module.extract_document(
        b"%PDF-1.4", "application/pdf", settings=AnalysisSettings(max_pages=1)
    )
    assert extracted.status == "ok"
    assert any("1 of 3 pages" in warning for warning in extracted.warnings)


def test_optional_render_tool_uses_an_injected_renderer(gemini_env) -> None:
    from analysis.render import RenderResult

    client = FakeClient(
        {SOURCE_URL: FakeResponse(text=SOURCE_HTML, url=SOURCE_URL)}
    )
    discovery = discover({"source_url": SOURCE_URL, "title": "Laptops"}, client=client)
    transport = ToolTransport(
        [
            [{"name": "render_page", "args": {"url": PAGE_URL}}],
            [{"name": "finish", "args": {"reason": "rendered evidence"}}],
        ]
    )
    renderer_calls: list[str] = []

    def renderer(url: str, **_kwargs):
        renderer_calls.append(url)
        return RenderResult(status="ok", text=DETAILS_HTML, final_url=url)

    outcome = research_tender(
        {"source_url": SOURCE_URL, "title": "Laptops"},
        discovery,
        client=client,
        settings=AnalysisSettings(
            research_agent=True,
            research_pages=0,
            playwright_fallback=True,
        ),
        transport=transport,
        renderer=renderer,
        extractor=_fake_extract,
        use_ocr=False,
    )
    assert renderer_calls == [PAGE_URL]
    assert any("five years" in text for _name, _page, text in outcome.pages)
    assert outcome.tool_calls[0]["name"] == "render_page"


# ---------------------------------------------------------------------------
# temporary pipeline + chat
# ---------------------------------------------------------------------------


def test_temporary_analysis_keeps_text_out_of_db(
    db, tmp_path, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr(pipeline_module, "extract_document", _fake_extract)
    opportunity_id = _seed(db)
    manager = SessionManager(tmp_path / "sessions", ttl_seconds=600)
    client = FakeClient(
        {
            SOURCE_URL: FakeResponse(text=SOURCE_HTML, url=SOURCE_URL),
            PAGE_URL: FakeResponse(text=DETAILS_HTML, url=PAGE_URL),
            PDF_URL: FakeResponse(
                content=b"%PDF-1.4",
                headers={"Content-Type": "application/pdf"},
                url=PDF_URL,
            ),
        }
    )
    transport = FakeTransport(
        {
            "summary": {
                "value": "Supply of 200 laptops.",
                "evidence_quote": "Bids are invited from registered firms for the supply of 200 laptops.",
                "document": "Tender page",
                "page": 1,
            }
        }
    )
    result = analyze_opportunity(
        db,
        opportunity_id,
        client=client,
        transport=transport,
        settings=AnalysisSettings(research_pages=1),
        temporary=True,
        session_manager=manager,
        use_ocr=False,
    )
    assert result["status"] == "ready"
    assert result["session_id"]

    analysis_row = db.get_tender_analysis(opportunity_id)
    assert analysis_row["research_session_id"] == result["session_id"]
    sources = json.loads(analysis_row["sources"] or "{}")
    assert sources.get("page_text") is None
    assert "Bids are invited" not in (analysis_row["sources"] or "")

    for document in db.get_documents(opportunity_id):
        assert document.get("extracted_text") is None
        assert document.get("page_texts") is None
    assert db.get_tender_document_chunks(opportunity_id) == []

    chat = tender_chat(
        db,
        opportunity_id,
        "What is the bid security?",
        transport=FakeTransport({"answer": "Not found", "citations": []}),
        session_manager=manager,
    )
    assert chat["session_id"] == result["session_id"]
    assert chat.get("reason") != "this tender has not been analyzed yet"


def test_expired_session_chat_tells_user_to_analyze_again(
    db, tmp_path, gemini_env, monkeypatch
) -> None:
    monkeypatch.setattr(pipeline_module, "extract_document", _fake_extract)
    opportunity_id = _seed(db)
    manager = SessionManager(tmp_path / "sessions", ttl_seconds=600)
    client = FakeClient(
        {
            SOURCE_URL: FakeResponse(text=SOURCE_HTML, url=SOURCE_URL),
            PDF_URL: FakeResponse(
                content=b"%PDF-1.4",
                headers={"Content-Type": "application/pdf"},
                url=PDF_URL,
            ),
        }
    )
    result = analyze_opportunity(
        db,
        opportunity_id,
        client=client,
        transport=FakeTransport({}),
        temporary=True,
        session_manager=manager,
        use_ocr=False,
    )
    assert manager.delete(result["session_id"]) is True
    answer = tender_chat(
        db,
        opportunity_id,
        "What is the bid security?",
        session_manager=manager,
    )
    assert answer["answer"] == EXPIRED_ANSWER


# ---------------------------------------------------------------------------
# API cleanup
# ---------------------------------------------------------------------------


def test_api_cleanup_removes_a_temporary_session(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_ENABLED", "1")
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("TENDERSCOUT_ANALYSIS_TOKEN", raising=False)
    application = create_app(tmp_path / "cleanup.db")
    manager = SessionManager(tmp_path / "api-sessions", ttl_seconds=600)
    application.state.session_manager = manager
    with TestClient(application) as client:
        storage = application.state.storage
        opportunity_id = _seed(storage)
        session = manager.create(opportunity_id)
        storage.upsert_tender_analysis(
            opportunity_id,
            status="ready",
            stage="done",
            research_session_id=session.session_id,
            research_expires_at=session.expires_at,
        )
        response = client.post(f"/opportunities/{opportunity_id}/analysis/cleanup")
        assert response.status_code == 200
        assert response.json() == {
            "opportunity_id": opportunity_id,
            "session_id": session.session_id,
            "deleted": True,
        }
        assert manager.load(session.session_id) is None
        assert storage.get_tender_analysis(opportunity_id)["status"] == "expired"
