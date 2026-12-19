"""Step 2: batch worker over the lifecycle queue.

Offline tests only: a fake analyzer replaces the real pipeline (no HTTP,
no Gemini), a fake client factory replaces PoliteClient. Every write goes
to a throwaway SQLite file; the production DB is never opened.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from models import NormalizedOpportunity
from processing_worker import (
    DomainClients,
    WorkerSettings,
    process_one,
    run_batch,
)
from storage import Storage

DEADLINE = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
STALE = "2020-01-01T00:00:00+00:00"


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "worker.db"


def seed(db_path, ext_id: str, source: str = "EPADS") -> int:
    st = Storage(db_path)
    try:
        source_id = st.get_or_create_source(source, "WorkerAdapter")
        st.upsert_opportunity(
            NormalizedOpportunity(
                external_id=ext_id,
                title=f"Tender {ext_id}",
                source_url=f"https://{source.lower()}.example/{ext_id}",
                source_name=source,
                deadline=DEADLINE,
                document_urls=[f"https://docs.example/{ext_id}.pdf"],
            ),
            source_id,
        )
        row = st.conn.execute(
            "SELECT id FROM opportunities WHERE external_id = ?", (ext_id,)
        ).fetchone()
        return int(row["id"])
    finally:
        st.close()


def fake_analyzer(report: dict) -> object:
    def analyze(storage, opportunity_id, **kwargs):
        return dict(report, opportunity_id=opportunity_id)

    return analyze


class FakeClient:
    def __init__(self):
        self.urls: list[str] = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        raise AssertionError("the real pipeline is not called in worker tests")


def test_settings_clamp_delay_and_worker_count(monkeypatch) -> None:
    monkeypatch.setenv("TENDERSCOUT_FETCH_DELAY", "0.2")
    monkeypatch.setenv("TENDERSCOUT_WORKERS", "99")
    settings = WorkerSettings.from_env()
    assert settings.delay_seconds == 1.0
    assert settings.max_workers == 15

    monkeypatch.setenv("TENDERSCOUT_FETCH_DELAY", "1.4")
    monkeypatch.setenv("TENDERSCOUT_WORKERS", "3")
    settings = WorkerSettings.from_env()
    assert settings.delay_seconds == 1.4
    assert settings.max_workers == 8  # clamped into the 8-15 band


def test_domain_clients_reuse_one_client_per_host() -> None:
    clients = DomainClients(WorkerSettings(), client_factory=lambda delay: FakeClient())
    a = clients.client_for("https://epads.gov.pk/opportunities/1")
    b = clients.client_for("https://epads.gov.pk/opportunities/2")
    other = clients.client_for("https://ppra.gov.pk/tender/3")
    assert a is b
    assert a is not other


def test_process_one_marks_parsed_when_no_embeddings(db_path) -> None:
    tender_id = seed(db_path, "W1")
    st = Storage(db_path)
    try:
        row = dict(
            st.conn.execute("SELECT * FROM opportunities WHERE id = ?", (tender_id,)).fetchone()
        )
        result = process_one(
            st,
            row,
            settings=WorkerSettings(),
            analyzer=fake_analyzer({"status": "ready", "documents": []}),
            client=FakeClient(),
            stale_before=STALE,
        )
        assert result == "claimed"
        fresh = st.get_opportunity(tender_id)
        assert fresh["status"] == "parsed"
        assert fresh["failure_reason"] is None
    finally:
        st.close()


def test_process_one_marks_embedded_when_chunks_embedded(db_path) -> None:
    tender_id = seed(db_path, "W2")
    st = Storage(db_path)
    try:
        row = dict(
            st.conn.execute("SELECT * FROM opportunities WHERE id = ?", (tender_id,)).fetchone()
        )
        process_one(
            st,
            row,
            settings=WorkerSettings(),
            analyzer=fake_analyzer(
                {
                    "status": "ready",
                    "documents": [{"url": "https://docs.example/W2.pdf", "embedded": True}],
                }
            ),
            client=FakeClient(),
            stale_before=STALE,
        )
        assert st.get_opportunity(tender_id)["status"] == "embedded"
    finally:
        st.close()


def test_process_one_reports_failure_without_crashing(db_path) -> None:
    tender_id = seed(db_path, "W3")
    st = Storage(db_path)
    try:
        row = dict(
            st.conn.execute("SELECT * FROM opportunities WHERE id = ?", (tender_id,)).fetchone()
        )

        def boom(*args, **kwargs):
            raise RuntimeError("gemini quota exhausted")

        outcome = process_one(
            st,
            row,
            settings=WorkerSettings(),
            analyzer=boom,
            client=FakeClient(),
            stale_before=STALE,
        )
        assert outcome == "failed"
        fresh = st.get_opportunity(tender_id)
        assert fresh["status"] == "failed"
        assert "gemini quota exhausted" in fresh["failure_reason"]
    finally:
        st.close()


def test_one_bad_document_does_not_fail_the_tender(db_path) -> None:
    tender_id = seed(db_path, "W4")
    st = Storage(db_path)
    try:
        doc_id = st.record_discovered_document(
            tender_id,
            url="https://docs.example/W4.pdf",
            label="boq.pdf",
            mime_type="application/pdf",
            status="ok",
            reason=None,
            byte_size=10,
            content_hash="abc",
            fetched_at=STALE,
            extraction_status="ok",
            extracted_text="text",
            page_count=1,
            extraction_method="text",
            page_texts='[{"page": 1, "text": "text"}]',
        )
        row = dict(
            st.conn.execute("SELECT * FROM opportunities WHERE id = ?", (tender_id,)).fetchone()
        )
        process_one(
            st,
            row,
            settings=WorkerSettings(),
            analyzer=fake_analyzer(
                {
                    "status": "ready",
                    "documents": [
                        {
                            "url": "https://docs.example/W4.pdf",
                            "status": "ok",
                            "extraction_status": "failed: unreadable PDF",
                            "extraction_reason": "unreadable PDF",
                            "content_hash": "abc",
                        }
                    ],
                }
            ),
            client=FakeClient(),
            stale_before=STALE,
        )
        assert st.get_opportunity(tender_id)["status"] == "parsed"
        doc = next(d for d in st.get_documents(tender_id) if d["id"] == doc_id)
        assert doc["processing_status"] == "failed"
        assert doc["processing_reason"] == "unreadable PDF"
        assert doc["extracted_content_hash"] == "abc"
    finally:
        st.close()


def test_scraping_claim_is_not_stolen(db_path) -> None:
    tender_id = seed(db_path, "W5")
    st = Storage(db_path)
    try:
        now = datetime.now(timezone.utc).isoformat()
        assert st.claim_tender_processing(tender_id, stale_before=STALE)
        row = dict(
            st.conn.execute("SELECT * FROM opportunities WHERE id = ?", (tender_id,)).fetchone()
        )
        outcome = process_one(
            st,
            row,
            settings=WorkerSettings(),
            analyzer=fake_analyzer({"status": "ready", "documents": []}),
            client=FakeClient(),
            stale_before=now,
        )
        assert outcome == "skipped"
        assert st.get_opportunity(tender_id)["status"] == "scraping"
    finally:
        st.close()


def test_run_batch_processes_priority_first(db_path) -> None:
    seed(db_path, "LOW", source="EPADS")
    high = seed(db_path, "HIGH", source="EPADS")
    st = Storage(db_path)
    st.prioritize_tender(high)
    st.close()

    processed: list[str] = []
    calls = DomainClients(WorkerSettings(max_workers=1), client_factory=lambda delay: FakeClient())

    def analyze(storage, opportunity_id, **kwargs):
        row = storage.get_opportunity(opportunity_id)
        processed.append(row["external_id"])
        return {"status": "ready", "documents": []}

    report = run_batch(
        lambda: Storage(db_path),
        settings=WorkerSettings(max_workers=1),
        analyzer=analyze,
        clients=calls,
    )
    assert report.claimed == 2
    assert processed[0] == "HIGH"  # priority outranks insertion order
    assert processed[1] == "LOW"
