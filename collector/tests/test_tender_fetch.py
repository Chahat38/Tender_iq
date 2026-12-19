"""Offline tests for details extraction and the staged fetch API/pipeline."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from analysis.details import extract_detail_fields, plan_opportunity_changes
from analysis.fetch_service import (
    fetch_document_for_run,
    finish_fetch,
    start_fetch,
)
from analysis.pipeline import tender_chat
from fastapi.testclient import TestClient
from models import NormalizedOpportunity
from storage import Storage

from api import create_app

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"


# ---------------------------------------------------------------------------
# details extraction per saved adapter fixture
# ---------------------------------------------------------------------------


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


def test_ppra_details_read_label_value_pairs() -> None:
    rows = extract_detail_fields(_fixture("ppra_detail_goods.html"), "https://x.test/p")
    labels = {row["label"]: row["value"] for row in rows}
    assert labels["Organization"].startswith("Ministry of National Health")
    assert labels["Office"] == "Shaikh Zayed Hospital (SZH)"
    assert labels["City"] == "Lahore"
    assert labels["Bid Security"] == "2,645,144.00"
    assert "11:00 AM" in labels["Closing Date & Time"]
    assert labels["Published Date"] == "October 03, 2026"
    assert "dr.salmangondal" in labels["Contact"]
    assert all(row["source_url"] == "https://x.test/p" for row in rows)


def test_epads_details_read_definition_list() -> None:
    rows = extract_detail_fields(
        _fixture("epads_detail_121966.html"),
        "https://epads.gov.pk/opportunities/federal/procurements/121966",
    )
    labels = {row["label"]: row["value"] for row in rows}
    assert labels["Reference No."] == "121966" or labels["Reference No."] == "P121966"
    assert labels["Organization"] == "Ministry of Federal Education"
    assert "office equipment" in labels["Description"]
    assert labels["Procurement Type"] == "Goods"


def test_gb_details_do_not_invent_a_corrigendum_from_navigation() -> None:
    rows = extract_detail_fields(_fixture("gb_detail_3357.html"), "https://x.test/gb")
    labels = {row["label"]: row["value"] for row in rows}
    assert labels["Reference No."] == "TSE-202611133357"
    assert labels["Organization"] == "XEN Bridges & Roads Division Gilgit"
    assert labels["Closing Date & Time"] == "23 December, 2026"
    assert "Corrigendum" not in labels


def test_pia_details_read_table_rows() -> None:
    rows = extract_detail_fields(_fixture("pia_detail_1104.html"), "https://x.test/pia")
    labels = {row["label"]: row["value"] for row in rows}
    assert labels["Reference No."] == "1104"
    assert "CIP Lounge Services" in labels["Description"]
    assert labels["Published Date"] == "2026-12-08"
    assert labels["Closing Date & Time"] == "2026-12-14"


def test_plan_changes_fills_gaps_and_only_moves_deadline_forward() -> None:
    opportunity = {
        "organization": "",
        "description": "Supply of laptops",
        "deadline": "2027-01-10T06:00:00+00:00",
        "published_at": None,
    }
    details = [
        {"label": "Organization", "value": "Ministry of Education"},
        {"label": "Description", "value": "Supply of laptops and printers"},
        {"label": "Closing Date & Time", "value": "January 05, 2027 at 11:00 AM"},
        {"label": "Published Date", "value": "December 20, 2026"},
    ]
    changes = plan_opportunity_changes(opportunity, details)
    assert changes["organization"][1] == "Ministry of Education"
    assert changes["description"][1].endswith("printers")
    assert changes["published_at"][1].startswith("2026-12-19T19:00")
    # The page deadline is older than the stored one, so it must not win.
    assert "deadline" not in changes


def test_plan_changes_updates_newer_deadline() -> None:
    opportunity = {
        "deadline": "2027-01-10T06:00:00+00:00",
        "published_at": None,
    }
    changes = plan_opportunity_changes(
        opportunity,
        [{"label": "Closing Date & Time", "value": "January 15, 2027 at 11:00 AM"}],
    )
    assert changes["deadline"][1].startswith("2027-01-15")


# ---------------------------------------------------------------------------
# schema / migration
# ---------------------------------------------------------------------------


def test_sqlite_schema_creates_detail_and_fetch_tables(tmp_path) -> None:
    store = Storage(tmp_path / "schema.db")
    try:
        tables = {
            row["name"]
            for row in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "opportunity_detail_fields" in tables
        assert "opportunity_fetch_runs" in tables
        doc_cols = {
            row["name"]
            for row in store.conn.execute("PRAGMA table_info(opportunity_documents)")
        }
        assert {"warnings", "duplicate_of"} <= doc_cols
    finally:
        store.close()


def test_postgres_migration_011_adds_tables_columns_and_rls() -> None:
    sql = (MIGRATIONS / "011_tender_detail_fields.sql").read_text(encoding="utf-8")
    lowered = sql.lower()
    assert "create table if not exists opportunity_detail_fields" in lowered
    assert "create table if not exists opportunity_fetch_runs" in lowered
    for column in ("opportunity_id", "label", "value", "source_url", "fetched_at"):
        assert column in lowered
    assert "add column if not exists warnings text" in lowered
    assert "add column if not exists duplicate_of text" in lowered
    assert "enable row level security" in lowered
    assert "for select using (true)" in lowered


# ---------------------------------------------------------------------------
# staged pipeline with fake HTTP
# ---------------------------------------------------------------------------


def _pdf_bytes() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


PAGE_URL = "https://epads.gov.pk/opportunities/federal/procurements/9001"
PDF_URL = "https://epads.gov.pk/files/notice.pdf"
COPY_URL = "https://epads.gov.pk/files/copy.pdf"
HTML_DOC_URL = "https://epads.gov.pk/download/sbd"
CAPTCHA_URL = "https://epads.gov.pk/files/captcha.pdf"
LOGIN_URL = "https://epads.gov.pk/files/login.pdf"
EVIL_URL = "https://evil.example/secret.pdf"


PAGE_HTML = """<html><body>
<h1>Supply of 200 laptops</h1>
<div class="detail-label">Organization Name</div>
<div class="detail-value">Ministry of Federal Education</div>
<div class="detail-label">Tender No</div>
<div class="detail-value">P9001</div>
<div class="detail-label">Bid Security</div>
<div class="detail-value">2% of estimated cost</div>
<div class="detail-label">Closing Date & Time</div>
<div class="detail-value">15 January, 2027 at 11:00 AM</div>
<div class="detail-label">Description</div>
<div class="detail-value">Supply and delivery of laptops to the federal secretariat.</div>
<a href="/files/notice.pdf">Tender Notice</a>
<a href="/files/copy.pdf">Duplicate Notice</a>
<a href="/download/sbd">Bidding Document</a>
<a href="/files/captcha.pdf">Protected Document</a>
<a href="/files/login.pdf">Login Document</a>
<a href="https://evil.example/secret.pdf">Outside Link</a>
</body></html>"""

SBD_HTML = (
    "<html><body><p>Bid Security: 2% of the estimated cost in the form of CDR. "
    "Closing Date: 15 January 2027 at 11:00 AM.</p></body></html>"
)
CAPTCHA_HTML = "<html><body><form><div class='g-recaptcha'></div></form></body></html>"
LOGIN_HTML = (
    "<html><body><form><input type='password' name='pw'></form></body></html>"
)


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        text: str | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        url: str = "",
    ) -> None:
        self.status_code = status_code
        self.content = content if content is not None else (text or "").encode()
        self.text = text if text is not None else self.content.decode("utf-8", "replace")
        self.headers = headers or {}
        self.url = url


class FakeHttp:
    def __init__(self, pages: dict[str, object]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(url)
        value = self.pages.get(url)
        if isinstance(value, Exception):
            raise value
        if value is None:
            return FakeResponse(404, text="not found", url=url)
        assert isinstance(value, FakeResponse)
        if not value.url:
            value.url = url
        return value


def _fake_http() -> FakeHttp:
    pdf = _pdf_bytes()
    return FakeHttp(
        {
            PAGE_URL: FakeResponse(
                200,
                text=PAGE_HTML,
                headers={"Content-Type": "text/html"},
                url=PAGE_URL,
            ),
            PDF_URL: FakeResponse(
                200,
                content=pdf,
                headers={"Content-Type": "application/pdf"},
                url=PDF_URL,
            ),
            COPY_URL: FakeResponse(
                200,
                content=pdf,
                headers={"Content-Type": "application/pdf"},
                url=COPY_URL,
            ),
            HTML_DOC_URL: FakeResponse(
                200,
                text=SBD_HTML,
                headers={"Content-Type": "text/html"},
                url=HTML_DOC_URL,
            ),
            CAPTCHA_URL: FakeResponse(
                200,
                text=CAPTCHA_HTML,
                headers={"Content-Type": "text/html"},
                url=CAPTCHA_URL,
            ),
            LOGIN_URL: FakeResponse(
                200,
                text=LOGIN_HTML,
                headers={"Content-Type": "text/html"},
                url=LOGIN_URL,
            ),
        }
    )


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    docs_dir = tmp_path / "documents"
    monkeypatch.setenv("TENDERSCOUT_DOCUMENTS_DIR", str(docs_dir))
    store = Storage(tmp_path / "fetch.db")
    source_id = store.get_or_create_source("EPADS", "EpadsAdapter")
    store.upsert_opportunity(
        NormalizedOpportunity(
            external_id="9001",
            title="Supply of 200 laptops",
            source_url=PAGE_URL,
            source_name="EPADS",
        ),
        source_id,
    )
    row = store.conn.execute(
        "SELECT id FROM opportunities WHERE external_id = '9001'"
    ).fetchone()
    opportunity_id = int(row["id"])
    try:
        yield store, opportunity_id, docs_dir
    finally:
        store.close()


def test_staged_fetch_details_documents_duplicates_and_index(seeded) -> None:
    store, opportunity_id, docs_dir = seeded
    http = _fake_http()
    start = start_fetch(store, opportunity_id, client=http)
    assert start["cached"] is False
    assert start["run_id"]
    assert start["details"]
    labels = {row["label"]: row["value"] for row in start["details"]}
    assert labels["Organization"] == "Ministry of Federal Education"
    assert labels["Reference No."] == "P9001"
    assert len(start["candidates"]) == 6
    # Detail fields are saved for GET /opportunities/{id}.
    assert store.get_opportunity_detail_fields(opportunity_id)
    # Main opportunity gaps are filled and recorded in history.
    updated = store.get_opportunity(opportunity_id)
    assert updated["organization"] == "Ministry of Federal Education"
    assert updated["reference_number"] == "P9001"
    assert any(
        row["field"] == "organization" for row in store.get_updates(opportunity_id)
    )

    first = fetch_document_for_run(store, opportunity_id, start["run_id"], 0, client=http)
    assert first["status"] == "ok"
    assert first["content_hash"]
    assert first["page_count"] == 1
    assert first["document"]["stored"] is True
    stored_path = first["document"]["storage_path"]
    assert (docs_dir / stored_path).is_file()

    second = fetch_document_for_run(
        store, opportunity_id, start["run_id"], 1, client=http
    )
    assert second["status"] == "ok"
    assert second["content_hash"] == first["content_hash"]
    assert second["duplicate_of"] == PDF_URL

    viewer = fetch_document_for_run(
        store, opportunity_id, start["run_id"], 2, client=http
    )
    assert viewer["status"] == "ok"
    assert viewer["page_count"] == 1
    assert viewer["document"]["extraction_status"] == "ok"
    assert viewer["document"]["page_count"] == 1

    captcha = fetch_document_for_run(
        store, opportunity_id, start["run_id"], 3, client=http
    )
    assert captcha["status"] == "captcha_gated"
    assert captcha["document"]["access_status"] == "captcha_gated"
    assert "captcha" in captcha["status_reason"].lower()

    login = fetch_document_for_run(
        store, opportunity_id, start["run_id"], 4, client=http
    )
    assert login["status"] == "login_required"
    assert login["document"]["access_status"] == "login_required"

    evil = fetch_document_for_run(
        store, opportunity_id, start["run_id"], 5, client=http
    )
    assert evil["status"] == "error"
    assert "source family" in evil["status_reason"]
    assert EVIL_URL not in http.calls

    # Fetching the same candidate again is idempotent (no second download).
    again = fetch_document_for_run(
        store, opportunity_id, start["run_id"], 0, client=http
    )
    assert again["cached"] is True
    assert http.calls.count(PDF_URL) == 1

    finished = finish_fetch(store, opportunity_id, start["run_id"])
    assert finished["status"] == "complete"
    assert finished["analysis_status"] == "ready"
    chunks = store.get_tender_document_chunks(opportunity_id)
    assert chunks and any("Bid Security" in row["text"] for row in chunks)
    analysis = store.get_tender_analysis(opportunity_id)
    assert analysis["status"] == "ready"

    # Chat retrieves the stored page/document passage for a Roman Urdu query.
    chat = tender_chat(store, opportunity_id, "bid security kitni hai?")
    assert chat["retrieved"]
    assert any("Bid Security" in item["text"] for item in chat["retrieved"])


def test_fetch_cache_is_reused_for_ten_minutes_unless_forced(seeded) -> None:
    store, opportunity_id, _docs_dir = seeded
    http = _fake_http()
    started = start_fetch(store, opportunity_id, client=http)
    t0 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    finish_fetch(store, opportunity_id, started["run_id"], now_iso=t0.isoformat())

    within = start_fetch(
        store,
        opportunity_id,
        client=http,
        now_iso=(t0 + timedelta(minutes=3)).isoformat(),
    )
    assert within["cached"] is True
    assert within["run_id"] == started["run_id"]

    after = start_fetch(
        store,
        opportunity_id,
        client=http,
        now_iso=(t0 + timedelta(minutes=11)).isoformat(),
    )
    assert after["cached"] is False
    assert after["run_id"] != started["run_id"]

    forced = start_fetch(
        store,
        opportunity_id,
        client=http,
        force=True,
        now_iso=(t0 + timedelta(minutes=4)).isoformat(),
    )
    assert forced["cached"] is False


# ---------------------------------------------------------------------------
# API stage routes, rate limits and fetched_details
# ---------------------------------------------------------------------------


class FakeJobs:
    def start(self, opportunity_id: int, *, force: bool = False) -> bool:
        return True

    def is_running(self, opportunity_id: int) -> bool:
        return False

    def cancel(self, opportunity_id: int) -> bool:
        return False

    def shutdown(self) -> None:
        pass


@pytest.fixture()
def api_app(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_ENABLED", "1")
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("TENDERSCOUT_ANALYSIS_TOKEN", raising=False)
    monkeypatch.setenv("TENDERSCOUT_FETCH_RUNS_PER_MINUTE", "5")
    monkeypatch.setenv("TENDERSCOUT_FETCH_CONCURRENT", "2")
    application = create_app(tmp_path / "fetch-api.db")
    application.state.analysis_jobs = FakeJobs()
    with TestClient(application) as client:
        storage = application.state.storage
        source_id = storage.get_or_create_source("EPADS", "EpadsAdapter")
        storage.upsert_opportunity(
            NormalizedOpportunity(
                external_id="9002",
                title="Supply of laptops",
                source_url=PAGE_URL,
                source_name="EPADS",
            ),
            source_id,
        )
        row = storage.conn.execute(
            "SELECT id FROM opportunities WHERE external_id = '9002'"
        ).fetchone()
        yield client, storage, int(row["id"])


def test_stage_routes_delegate_in_order(api_app, monkeypatch) -> None:
    client, _storage, opportunity_id = api_app
    seen: list[tuple] = []

    def fake_start(storage, opp_id, *, force=False):  # noqa: ANN001
        seen.append(("start", opp_id, force))
        return {
            "run_id": "run-1",
            "opportunity_id": opp_id,
            "cached": False,
            "candidates": [{"index": 0, "url": PDF_URL, "label": "Tender", "kind": "file"}],
            "details": [],
            "documents": [],
        }

    def fake_doc(storage, opp_id, run_id, index):  # noqa: ANN001
        seen.append(("document", opp_id, run_id, index))
        return {"run_id": run_id, "candidate_index": index, "status": "ok"}

    def fake_finish(storage, opp_id, run_id):  # noqa: ANN001
        seen.append(("finish", opp_id, run_id))
        return {"run_id": run_id, "status": "complete"}

    monkeypatch.setattr("api.start_fetch_service", fake_start)
    monkeypatch.setattr("api.fetch_document_service", fake_doc)
    monkeypatch.setattr("api.finish_fetch_service", fake_finish)

    started = client.post(
        f"/opportunities/{opportunity_id}/fetch/start", json={"force": False}
    )
    assert started.status_code == 200
    assert started.json()["run_id"] == "run-1"
    fetched = client.post(
        f"/opportunities/{opportunity_id}/fetch/document",
        json={"run_id": "run-1", "candidate_index": 2},
    )
    assert fetched.status_code == 200
    finished = client.post(
        f"/opportunities/{opportunity_id}/fetch/finish", json={"run_id": "run-1"}
    )
    assert finished.status_code == 200
    assert seen == [
        ("start", opportunity_id, False),
        ("document", opportunity_id, "run-1", 2),
        ("finish", opportunity_id, "run-1"),
    ]


def test_fetch_start_is_limited_to_five_runs_per_ip_per_minute(api_app, monkeypatch) -> None:
    client, _storage, opportunity_id = api_app
    monkeypatch.setattr(
        "api.start_fetch_service",
        lambda storage, opp_id, *, force=False: {
            "run_id": "r",
            "candidates": [],
            "cached": False,
        },
    )
    statuses = [
        client.post(f"/opportunities/{opportunity_id}/fetch/start", json={}).status_code
        for _ in range(6)
    ]
    assert statuses[:5] == [200] * 5
    assert statuses[5] == 429
    response = client.post(f"/opportunities/{opportunity_id}/fetch/start", json={})
    assert response.status_code == 429
    assert "Retry-After" in response.headers


def test_fetch_start_is_limited_to_two_concurrent_runs(api_app, monkeypatch) -> None:
    client, storage, opportunity_id = api_app
    for run_id in ("active-1", "active-2"):
        storage.create_fetch_run(
            run_id,
            opportunity_id,
            page_url=PAGE_URL,
            page_text="page",
            candidates=[],
            details=[],
        )
    called: list[int] = []
    monkeypatch.setattr(
        "api.start_fetch_service",
        lambda storage, opp_id, *, force=False: called.append(opp_id) or {},
    )
    response = client.post(f"/opportunities/{opportunity_id}/fetch/start", json={})
    assert response.status_code == 429
    assert called == []


def test_fetch_routes_stay_hidden_when_feature_is_off(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("TENDERSCOUT_ANALYSIS_ENABLED", raising=False)
    app = create_app(tmp_path / "off.db")
    with TestClient(app) as client:
        assert client.post("/opportunities/1/fetch/start", json={}).status_code == 404
        assert (
            client.post(
                "/opportunities/1/fetch/document",
                json={"run_id": "x", "candidate_index": 0},
            ).status_code
            == 404
        )
        assert (
            client.post("/opportunities/1/fetch/finish", json={"run_id": "x"}).status_code
            == 404
        )


def test_get_opportunity_returns_fetched_details_and_document_meta(api_app) -> None:
    client, storage, opportunity_id = api_app
    storage.replace_opportunity_detail_fields(
        opportunity_id,
        [
            {
                "label": "Bid Security",
                "value": "2% of estimated cost",
                "source_url": PAGE_URL,
                "fetched_at": "2026-12-18T10:00:00+00:00",
            }
        ],
    )
    storage.record_discovered_document(
        opportunity_id,
        url=PDF_URL,
        label="notice.pdf",
        mime_type="application/pdf",
        status="ok",
        reason=None,
        byte_size=1234,
        content_hash="abc123",
        fetched_at="2026-12-18T10:00:00+00:00",
        extraction_status="ok",
        extracted_text="Bid Security: 2%",
        page_count=3,
        extraction_method="text",
        page_texts=json.dumps([{"page": 1, "text": "Bid Security: 2%"}]),
        warnings=json.dumps(["Only 1000 of 1200 pages were processed."]),
        duplicate_of="https://epads.gov.pk/files/other.pdf",
    )
    response = client.get(f"/opportunities/{opportunity_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["fetched_details"][0]["label"] == "Bid Security"
    assert body["fetched_details"][0]["source_url"] == PAGE_URL
    doc = body["documents"][0]
    assert doc["filename"] == "notice.pdf"
    assert doc["warnings"] == ["Only 1000 of 1200 pages were processed."]
    assert doc["duplicate_of"].endswith("other.pdf")
    assert doc["content_hash"] == "abc123"
    assert doc["page_count"] == 3
