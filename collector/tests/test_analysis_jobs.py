"""Tests for the in-process analysis job runner (no network, no model)."""

from __future__ import annotations

import threading

from analysis.errors import AnalysisCancelled
from analysis.jobs import AnalysisJobs
from models import NormalizedOpportunity
from storage import Storage


class FakeStorage:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def close(self) -> None:
        self.events.append("close")


def test_job_runs_the_analyzer_and_closes_storage() -> None:
    events: list[str] = []
    done = threading.Event()

    def analyzer(storage, opportunity_id, *, force=False, cancel_event=None):  # noqa: ANN001
        events.append(f"run:{opportunity_id}:{force}")
        done.set()
        return {"status": "ready"}

    jobs = AnalysisJobs(lambda: FakeStorage(events), analyzer=analyzer)
    try:
        assert jobs.start(7, force=True) is True
        assert done.wait(2) is True
        for _ in range(100):
            if not jobs.is_running(7):
                break
            threading.Event().wait(0.01)
        assert events[:2] == ["run:7:True", "close"]
        assert jobs.is_running(7) is False
    finally:
        jobs.shutdown()


def test_a_second_start_while_running_is_refused() -> None:
    gate = threading.Event()

    def analyzer(storage, opportunity_id, *, force=False, cancel_event=None):  # noqa: ANN001
        gate.wait(2)

    jobs = AnalysisJobs(lambda: Storage(":memory:"), analyzer=analyzer)
    try:
        assert jobs.start(1) is True
        assert jobs.start(1) is False
        gate.set()
    finally:
        gate.set()
        jobs.shutdown()


def test_a_failed_run_is_stored_as_failed(tmp_path) -> None:
    db_path = tmp_path / "jobs.db"
    storage = Storage(db_path)
    storage.upsert_opportunity(
        NormalizedOpportunity(
            external_id="1",
            title="T",
            source_url="https://example.gov.pk/1",
            source_name="Example",
        ),
        storage.get_or_create_source("Example", "example"),
    )
    opportunity_id = int(
        storage.conn.execute("SELECT id FROM opportunities").fetchone()["id"]
    )
    storage.close()

    def analyzer(storage, opportunity_id, *, force=False, cancel_event=None):  # noqa: ANN001
        raise RuntimeError("page broke")

    jobs = AnalysisJobs(lambda: Storage(db_path), analyzer=analyzer)
    try:
        jobs.start(opportunity_id)
        for _ in range(200):
            if not jobs.is_running(opportunity_id):
                break
            threading.Event().wait(0.01)
    finally:
        jobs.shutdown()

    check = Storage(db_path)
    try:
        row = check.get_tender_analysis(opportunity_id)
        assert row is not None
        assert row["status"] == "failed"
        assert "page broke" in (row["error_message"] or "")
    finally:
        check.close()


def test_cancel_requests_cooperative_stop_and_records_cancelled(tmp_path) -> None:
    db_path = tmp_path / "cancel.db"
    seed = Storage(db_path)
    source_id = seed.get_or_create_source("Example", "example")
    seed.upsert_opportunity(
        NormalizedOpportunity(
            external_id="cancel-1",
            title="T",
            source_url="https://example.gov.pk/1",
            source_name="Example",
        ),
        source_id,
    )
    opportunity_id = int(
        seed.conn.execute("SELECT id FROM opportunities").fetchone()["id"]
    )
    seed.close()

    entered = threading.Event()

    def analyzer(storage, opportunity_id, *, force=False, cancel_event=None):  # noqa: ANN001
        entered.set()
        cancel_event.wait(2)
        raise AnalysisCancelled("stop")

    jobs = AnalysisJobs(lambda: Storage(db_path), analyzer=analyzer)
    try:
        assert jobs.start(opportunity_id) is True
        assert entered.wait(2) is True
        assert jobs.cancel(opportunity_id) is True
        for _ in range(200):
            if not jobs.is_running(opportunity_id):
                break
            threading.Event().wait(0.01)
    finally:
        jobs.shutdown()

    check = Storage(db_path)
    try:
        row = check.get_tender_analysis(opportunity_id)
        assert row is not None
        assert row["status"] == "cancelled"
    finally:
        check.close()


def test_db_claim_blocks_a_second_fresh_worker(tmp_path) -> None:
    db_path = tmp_path / "claim.db"
    storage = Storage(db_path)
    try:
        storage.upsert_opportunity(
            NormalizedOpportunity(
                external_id="claim-1",
                title="T",
                source_url="https://example.gov.pk/claim-1",
                source_name="Example",
            ),
            storage.get_or_create_source("Example", "example"),
        )
        opportunity_id = int(
            storage.conn.execute("SELECT id FROM opportunities").fetchone()["id"]
        )
        past = "2000-01-01T00:00:00+00:00"
        future = "2999-01-01T00:00:00+00:00"
        assert storage.claim_tender_analysis(opportunity_id, stale_before=past) is True
        assert storage.claim_tender_analysis(opportunity_id, stale_before=past) is False
        assert storage.claim_tender_analysis(opportunity_id, stale_before=future) is True
    finally:
        storage.close()
