"""Document-list sync: preserve-upsert instead of delete-all + reinsert.

The sync must never lose data that a previous download produced. These
tests use a throwaway SQLite file and a fake disk directory only; no
network, no production database.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

import pytest
from models import NormalizedOpportunity
from storage import Storage
from storage_common import (
    filename_from_url,
    normalize_document_url,
    plan_document_sync,
)

DEADLINE = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
SOURCE = "Doc Sync Source"
PDF_A = "https://example.gov.pk/docs/a.pdf"
PDF_B = "https://example.gov.pk/docs/b.pdf"


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "sync.db")
    try:
        yield st
    finally:
        st.close()


@pytest.fixture()
def source_id(storage) -> int:
    return storage.get_or_create_source(SOURCE, "DocSyncAdapter")


def make_opportunity(**overrides) -> NormalizedOpportunity:
    fields = dict(
        external_id="SYNC-1",
        title="Supply of CCTV cameras",
        organization="Example Buyer",
        source_url="https://example.gov.pk/tender/1",
        source_name=SOURCE,
        deadline=DEADLINE,
        document_urls=[PDF_A],
    )
    fields.update(overrides)
    return NormalizedOpportunity(**fields)


def doc_rows(storage, opportunity_id: int) -> list[dict]:
    return storage.get_documents(opportunity_id)


def doc_row(storage, opportunity_id: int, url: str) -> dict:
    for row in doc_rows(storage, opportunity_id):
        if row["url"] == url:
            return row
    raise AssertionError(
        f"{url} not stored; have {[r['url'] for r in doc_rows(storage, opportunity_id)]}"
    )


def opportunity_id_for(storage, source_id: int) -> int:
    row = storage.conn.execute(
        "SELECT id FROM opportunities WHERE source_id = ? AND external_id = ?",
        (source_id, "SYNC-1"),
    ).fetchone()
    return int(row["id"])


# ----------------------------------------------------------------------
# 1. fetched metadata survives a re-collection that also adds a URL
# ----------------------------------------------------------------------
def test_fetched_document_keeps_metadata_when_new_url_is_added(storage, source_id) -> None:
    storage.upsert_opportunity(make_opportunity(), source_id)
    opportunity_id = opportunity_id_for(storage, source_id)
    first = doc_row(storage, opportunity_id, PDF_A)
    storage.mark_document_fetched(
        first["id"],
        content_hash="a" * 64,
        storage_path="aa/aaa.pdf",
        mime_type="application/pdf",
        byte_size=1234,
        fetched_at="2026-12-01T10:00:00+00:00",
    )
    storage.mark_document_extracted(
        first["id"],
        extracted_text="Bill of quantities for CCTV cameras.",
        extracted_at="2026-12-01T10:01:00+00:00",
        extraction_method="pypdf",
        extraction_status="ok",
        page_count=4,
        page_texts='[{"page": 1, "text": "BOQ"}]',
    )

    status = storage.upsert_opportunity(make_opportunity(document_urls=[PDF_A, PDF_B]), source_id)
    assert status == "updated"

    kept = doc_row(storage, opportunity_id, PDF_A)
    assert kept["id"] == first["id"]
    assert kept["content_hash"] == "a" * 64
    assert kept["storage_path"] == "aa/aaa.pdf"
    assert kept["fetched_at"] == "2026-12-01T10:00:00+00:00"
    assert kept["extracted_text"] == "Bill of quantities for CCTV cameras."
    assert kept["extraction_status"] == "ok"
    assert kept["page_texts"] == '[{"page": 1, "text": "BOQ"}]'

    added = doc_row(storage, opportunity_id, PDF_B)
    assert added["id"] != first["id"]
    assert added["storage_path"] is None
    assert added["extracted_text"] is None
    assert [row["url"] for row in doc_rows(storage, opportunity_id)] == [
        PDF_A,
        PDF_B,
    ]


# ----------------------------------------------------------------------
# 2. a listing-only upsert (empty list) never drops a detail document
# ----------------------------------------------------------------------
def test_detail_document_survives_a_listing_only_upsert(storage, source_id) -> None:
    # Detail pass: description + two documents.
    storage.upsert_opportunity(
        make_opportunity(
            description="CCTV system with allied equipment.",
            document_urls=[PDF_A, PDF_B],
        ),
        source_id,
    )
    opportunity_id = opportunity_id_for(storage, source_id)
    detail_doc = doc_row(storage, opportunity_id, PDF_B)
    storage.mark_document_fetched(
        detail_doc["id"],
        content_hash="b" * 64,
        storage_path="bb/bbb.pdf",
        mime_type="application/pdf",
        byte_size=99,
        fetched_at="2026-12-02T09:00:00+00:00",
    )

    # Listing-only pass: same tender, no document links at all.
    storage.upsert_opportunity(make_opportunity(document_urls=[]), source_id)

    urls = [row["url"] for row in doc_rows(storage, opportunity_id)]
    assert urls == [PDF_A, PDF_B]
    assert doc_row(storage, opportunity_id, PDF_B)["storage_path"] == "bb/bbb.pdf"
    assert doc_row(storage, opportunity_id, PDF_B)["content_hash"] == "b" * 64


# ----------------------------------------------------------------------
# 3. a URL that disappears from a non-empty list is removed and reported
# ----------------------------------------------------------------------
def test_missing_url_is_deleted_and_reported(storage, source_id, caplog) -> None:
    storage.upsert_opportunity(make_opportunity(document_urls=[PDF_A, PDF_B]), source_id)
    opportunity_id = opportunity_id_for(storage, source_id)

    with caplog.at_level(logging.WARNING, logger="storage"):
        report = storage._sync_documents(opportunity_id, [PDF_A])
        storage.conn.commit()

    assert report["removed"] == [PDF_B]
    assert report["added"] == 0
    assert report["kept"] == 1
    assert [row["url"] for row in doc_rows(storage, opportunity_id)] == [PDF_A]
    assert any("removed 1 document row" in record.getMessage() for record in caplog.records)


# ----------------------------------------------------------------------
# 4. an empty list deletes nothing
# ----------------------------------------------------------------------
def test_empty_url_list_deletes_nothing(storage, source_id) -> None:
    storage.upsert_opportunity(make_opportunity(document_urls=[PDF_A, PDF_B]), source_id)
    opportunity_id = opportunity_id_for(storage, source_id)

    report = storage._sync_documents(opportunity_id, [])

    assert report == {"added": 0, "kept": 2, "removed": []}
    assert [row["url"] for row in doc_rows(storage, opportunity_id)] == [
        PDF_A,
        PDF_B,
    ]


def test_blank_urls_only_delete_nothing(storage, source_id) -> None:
    storage.upsert_opportunity(make_opportunity(), source_id)
    opportunity_id = opportunity_id_for(storage, source_id)

    report = storage._sync_documents(opportunity_id, ["", "   "])

    assert report == {"added": 0, "kept": 1, "removed": []}
    assert [row["url"] for row in doc_rows(storage, opportunity_id)] == [PDF_A]


# ----------------------------------------------------------------------
# 5. disk files are never touched by a sync
# ----------------------------------------------------------------------
def test_disk_file_survives_a_removal(storage, source_id, tmp_path) -> None:
    storage.upsert_opportunity(make_opportunity(document_urls=[PDF_A, PDF_B]), source_id)
    opportunity_id = opportunity_id_for(storage, source_id)
    stored = tmp_path / "documents" / "bb" / "bbb.pdf"
    stored.parent.mkdir(parents=True)
    payload = b"%PDF-1.4 stored document"
    stored.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    storage.mark_document_fetched(
        doc_row(storage, opportunity_id, PDF_B)["id"],
        content_hash=digest,
        storage_path="bb/bbb.pdf",
        mime_type="application/pdf",
        byte_size=len(payload),
        fetched_at="2026-12-03T08:00:00+00:00",
    )

    report = storage._sync_documents(opportunity_id, [PDF_A])
    storage.conn.commit()

    assert report["removed"] == [PDF_B]
    assert stored.is_file()
    assert stored.read_bytes() == payload
    assert stored.parent.is_dir()


# ----------------------------------------------------------------------
# URL normalization rules
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("HTTPS://Example.GOV.PK/docs/a.pdf", "https://example.gov.pk/docs/a.pdf"),
        ("https://example.gov.pk/docs/a.pdf/", "https://example.gov.pk/docs/a.pdf"),
        ("https://example.gov.pk/docs/a.pdf#page=2", "https://example.gov.pk/docs/a.pdf"),
        ("https://example.gov.pk/", "https://example.gov.pk"),
        ("https://EXAMPLE.gov.pk/Docs/A.pdf#x", "https://example.gov.pk/Docs/A.pdf"),
    ],
)
def test_normalization_matches_equivalent_spellings(left: str, right: str) -> None:
    assert normalize_document_url(left) == normalize_document_url(right)


def test_query_string_is_kept_verbatim() -> None:
    # On PPRA the query IS the file; two different queries are two files.
    first = "https://ppra.gov.pk/pdf?file=AAAA"
    second = "https://ppra.gov.pk/pdf?file=BBBB"
    assert normalize_document_url(first) != normalize_document_url(second)
    assert normalize_document_url(first).endswith("?file=AAAA")


def test_trailing_slash_url_keeps_the_existing_row(storage, source_id) -> None:
    storage.upsert_opportunity(make_opportunity(), source_id)
    opportunity_id = opportunity_id_for(storage, source_id)
    original = doc_row(storage, opportunity_id, PDF_A)
    storage.mark_document_fetched(
        original["id"],
        content_hash="c" * 64,
        storage_path="cc/ccc.pdf",
        mime_type="application/pdf",
        byte_size=10,
        fetched_at="2026-12-04T08:00:00+00:00",
    )

    report = storage._sync_documents(opportunity_id, ["https://EXAMPLE.gov.pk/docs/a.pdf/#page=3"])

    assert report == {"added": 0, "kept": 1, "removed": []}
    rows = doc_rows(storage, opportunity_id)
    assert len(rows) == 1
    assert rows[0]["id"] == original["id"]
    assert rows[0]["storage_path"] == "cc/ccc.pdf"


# ----------------------------------------------------------------------
# Planner (pure function shared by both backends)
# ----------------------------------------------------------------------
def test_ppra_file_parameter_gives_the_real_name() -> None:
    encoded = "dGVuZGVyX2F0dGFjaG1lbnRzL2JvYV9ib3EuUERG"
    assert filename_from_url(f"https://epms.ppra.gov.pk/pdf?file={encoded}") == "boa_boq.PDF"


def test_a_plain_file_url_keeps_its_name_without_the_query() -> None:
    assert filename_from_url("https://x.example/docs/a%20b.pdf?x=1#p2") == "a b.pdf"


def test_a_query_that_is_not_base64_falls_back_to_the_path() -> None:
    assert filename_from_url("https://x.example/download?file=%%%") == "download"


def test_an_empty_url_has_no_name() -> None:
    assert filename_from_url("") is None


def test_planner_deduplicates_incoming_urls() -> None:
    plan = plan_document_sync([], ["https://x.example/a.pdf", "https://X.example/a.pdf/#p1"])
    assert plan["insert"] == ["https://x.example/a.pdf"]
    assert plan["delete"] == []
    assert plan["removed"] == []


def test_planner_keeps_one_row_per_normalized_url() -> None:
    plan = plan_document_sync(
        [(7, "https://x.example/a.pdf"), (8, "https://X.example/a.pdf/")],
        ["https://x.example/a.pdf"],
    )
    assert plan["insert"] == []
    assert plan["delete"] == [8]
    assert plan["removed"] == ["https://X.example/a.pdf/"]
