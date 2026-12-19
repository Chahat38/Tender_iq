"""Step 1: processing lifecycle schema and priority queue.

All tests run on throwaway SQLite files or by reading migration SQL; the
live Postgres backend is intentionally not exercised here (it needs a
disposable database and the 009 migration applied with approval).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from models import NormalizedOpportunity
from storage import Storage

MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
LIFECYCLE = ("pending", "scraping", "parsed", "embedded", "failed")
DEADLINE = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "lifecycle.db")
    try:
        yield st
    finally:
        st.close()


def make_tender(
    storage: Storage,
    external_id: str,
    *,
    source_name: str = "EPADS",
    title: str | None = None,
    location: str | None = None,
) -> int:
    source_id = storage.get_or_create_source(source_name, "LifecycleAdapter")
    storage.upsert_opportunity(
        NormalizedOpportunity(
            external_id=external_id,
            title=title or f"Tender {external_id}",
            source_url=f"https://{source_name.lower()}.example/{external_id}",
            source_name=source_name,
            deadline=DEADLINE,
            location=location,
            document_urls=[f"https://docs.example/{external_id}.pdf"],
        ),
        source_id,
    )
    row = storage.conn.execute(
        "SELECT id FROM opportunities WHERE external_id = ?", (external_id,)
    ).fetchone()
    return int(row["id"])


def test_009_migration_declares_full_lifecycle() -> None:
    sql = (MIGRATIONS / "009_processing_lifecycle.sql").read_text(
        encoding="utf-8"
    ).lower()
    for status in LIFECYCLE:
        assert f"'{status}'" in sql
    for column in (
        "last_updated",
        "priority",
        "relevance_score",
        "relevance_reason",
        "failure_reason",
        "processing_status",
        "processing_reason",
        "document_summary",
        "extracted_content_hash",
        "section",
        "is_corrigendum",
    ):
        assert column in sql, f"009 missing {column}"
    assert "idx_opportunities_processing_queue" in sql
    assert "status, priority desc, last_updated" in sql
    assert sql.count("add column if not exists") >= 12  # idempotent


def test_fresh_sqlite_schema_has_lifecycle_columns(storage: Storage) -> None:
    opportunity = {
        row["name"]
        for row in storage.conn.execute("PRAGMA table_info(opportunities)")
    }
    for column in (
        "status",
        "last_updated",
        "priority",
        "relevance_score",
        "relevance_reason",
        "failure_reason",
    ):
        assert column in opportunity
    document = {
        row["name"]
        for row in storage.conn.execute("PRAGMA table_info(opportunity_documents)")
    }
    for column in (
        "processing_status",
        "processing_reason",
        "document_summary",
        "extracted_content_hash",
    ):
        assert column in document
    chunk = {
        row["name"]
        for row in storage.conn.execute("PRAGMA table_info(tender_document_chunks)")
    }
    assert "section" in chunk
    indexes = {
        row["name"]
        for row in storage.conn.execute("PRAGMA index_list(opportunities)")
    }
    assert "idx_opportunities_processing_queue" in indexes


def test_old_sqlite_database_is_upgraded_in_place(tmp_path) -> None:
    """A pre-009 DB gets the columns and index when Storage opens it."""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE opportunities ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, source_id INTEGER, "
        "external_id TEXT, reference_number TEXT, content_hash TEXT NOT NULL, "
        "first_seen_at TEXT NOT NULL, deadline TEXT, published_at TEXT, "
        "category TEXT, province TEXT, duplicate_group_id TEXT)"
    )
    conn.execute(
        "CREATE TABLE sources (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "name TEXT NOT NULL UNIQUE, adapter_type TEXT NOT NULL)"
    )
    conn.commit()
    conn.close()

    st = Storage(path)
    try:
        columns = {
            row["name"]
            for row in st.conn.execute("PRAGMA table_info(opportunities)")
        }
        assert {"status", "priority", "last_updated", "failure_reason"} <= columns
        indexes = {
            row["name"]
            for row in st.conn.execute("PRAGMA index_list(opportunities)")
        }
        assert "idx_opportunities_processing_queue" in indexes
    finally:
        st.close()


def test_higher_priority_is_dequeued_first(storage: Storage) -> None:
    low = make_tender(storage, "LOW", source_name="PPRA EPMS")
    high = make_tender(storage, "HIGH", source_name="EPADS")
    storage.conn.execute("UPDATE opportunities SET priority = 9 WHERE id = ?", (low,))
    storage.conn.execute("UPDATE opportunities SET priority = 50 WHERE id = ?", (high,))

    queue = storage.list_tenders_for_processing(limit=2)
    assert [row["id"] for row in queue] == [high, low]
    assert queue[0]["source_name"] == "EPADS"


def test_oldest_updated_wins_within_same_priority(storage: Storage) -> None:
    older = make_tender(storage, "OLD")
    newer = make_tender(storage, "NEW")
    storage.conn.execute(
        "UPDATE opportunities SET last_updated = ? WHERE id = ?",
        ("2026-12-01T00:00:00+00:00", newer),
    )
    storage.conn.execute(
        "UPDATE opportunities SET last_updated = ? WHERE id = ?",
        ("2026-11-30T00:00:00+00:00", older),
    )

    assert [row["id"] for row in storage.list_tenders_for_processing()] == [
        older,
        newer,
    ]


def test_done_statuses_are_skipped_until_reprioritised(storage: Storage) -> None:
    done = make_tender(storage, "DONE")
    pending = make_tender(storage, "PENDING")
    storage.mark_tender_processing(done, "embedded")

    assert [row["id"] for row in storage.list_tenders_for_processing()] == [pending]
    storage.prioritize_tender(done)
    assert [row["id"] for row in storage.list_tenders_for_processing()] == [
        done,
        pending,
    ]


def test_claim_is_idempotent_and_stale_claims_are_reclaimable(storage: Storage) -> None:
    opportunity_id = make_tender(storage, "CLAIM")
    stale = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

    assert storage.claim_tender_processing(opportunity_id, stale_before=stale)
    assert not storage.claim_tender_processing(opportunity_id, stale_before=stale)
    assert storage.list_tenders_for_processing() == []
    assert storage.list_tenders_for_processing(statuses=("scraping",))[0]["id"] == opportunity_id

    abandoned = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    storage.conn.execute(
        "UPDATE opportunities SET last_updated = ? WHERE id = ?",
        (abandoned, opportunity_id),
    )
    assert storage.claim_tender_processing(opportunity_id, stale_before=stale)
    storage.mark_tender_processing(opportunity_id, "parsed")


def test_failed_tender_can_be_requeued(storage: Storage) -> None:
    opportunity_id = make_tender(storage, "FAILED")
    storage.mark_tender_processing(
        opportunity_id, "failed", failure_reason="captcha / session expired"
    )
    assert storage.processing_queue_counts()["failed"] == 1
    assert storage.list_tenders_for_processing() == []
    assert storage.requeue_failed_tenders() == 1
    assert storage.processing_queue_counts()["pending"] == 1
    row = storage.get_opportunity(opportunity_id)
    assert row is not None
    assert row["failure_reason"] is None


def test_content_hash_change_requeues_but_tracked_field_change_does_not(
    storage: Storage,
) -> None:
    source_id = storage.get_or_create_source("EPADS", "LifecycleAdapter")
    original = NormalizedOpportunity(
        external_id="CORRIGENDUM",
        title="Original title",
        source_url="https://epads.example/CORRIGENDUM",
        source_name="EPADS",
        deadline=DEADLINE,
        location="Peshawar",
        document_urls=["https://docs.example/a.pdf"],
    )
    storage.upsert_opportunity(original, source_id)
    opportunity_id = int(
        storage.conn.execute(
            "SELECT id FROM opportunities WHERE external_id = 'CORRIGENDUM'"
        ).fetchone()["id"]
    )
    storage.mark_tender_processing(opportunity_id, "embedded")

    # A reclassified location does not belong to content_hash: no re-scrape.
    storage.upsert_opportunity(
        NormalizedOpportunity(
            **{**original.model_dump(), "location": "Lahore"}
        ),
        source_id,
    )
    assert storage.get_opportunity(opportunity_id)["status"] == "embedded"

    # A changed title changes content_hash: back to pending, marked corrigendum.
    storage.upsert_opportunity(
        NormalizedOpportunity(
            **{**original.model_dump(), "title": "Corrected title"}
        ),
        source_id,
    )
    row = storage.get_opportunity(opportunity_id)
    assert row is not None
    assert row["status"] == "pending"
    assert row["failure_reason"] is None
    update = storage.conn.execute(
        "SELECT is_corrigendum FROM opportunity_updates "
        "WHERE opportunity_id = ? ORDER BY id DESC LIMIT 1",
        (opportunity_id,),
    ).fetchone()
    assert update["is_corrigendum"] == 1


def test_one_failed_document_does_not_fail_the_tender(storage: Storage) -> None:
    opportunity_id = make_tender(storage, "PARTIAL")
    storage.mark_tender_processing(opportunity_id, "parsed")
    document_id = int(
        storage.conn.execute(
            "SELECT id FROM opportunity_documents WHERE opportunity_id = ?",
            (opportunity_id,),
        ).fetchone()["id"]
    )

    storage.mark_document_processing(
        document_id,
        "failed",
        reason="captcha / session expired",
        extracted_at="2026-12-12T10:00:00+00:00",
    )
    document = storage.get_document(document_id)
    assert document is not None
    assert document["processing_status"] == "failed"
    assert document["processing_reason"] == "captcha / session expired"
    assert storage.get_opportunity(opportunity_id)["status"] == "parsed"

    storage.mark_document_processing(
        document_id,
        "ok",
        document_summary="BoQ and submission dates read.",
        extracted_content_hash="a" * 64,
    )
    document = storage.get_document(document_id)
    assert document is not None
    assert document["processing_status"] == "ok"
    assert document["processing_reason"] is None
    assert document["extracted_content_hash"] == "a" * 64


def test_section_metadata_is_stored_with_chunks(storage: Storage) -> None:
    opportunity_id = make_tender(storage, "CHUNKS")
    document_id = int(
        storage.conn.execute(
            "SELECT id FROM opportunity_documents WHERE opportunity_id = ?",
            (opportunity_id,),
        ).fetchone()["id"]
    )
    storage.replace_tender_document_chunks(
        opportunity_id,
        document_id,
        document_name="boq.pdf",
        source_url="https://docs.example/a.pdf",
        chunks=[
            {
                "chunk_index": 0,
                "page": 2,
                "section": "Eligibility criteria",
                "text": "NTN required",
                "content_hash": "b" * 64,
            }
        ],
    )
    chunks = storage.get_tender_document_chunks(opportunity_id)
    assert chunks[0]["section"] == "Eligibility criteria"


def test_unknown_status_is_rejected(storage: Storage) -> None:
    opportunity_id = make_tender(storage, "BAD")
    with pytest.raises(ValueError, match="unknown processing status"):
        storage.mark_tender_processing(opportunity_id, "done")
    with pytest.raises(ValueError, match="unknown processing status"):
        storage.list_tenders_for_processing(statuses=("complete",))
