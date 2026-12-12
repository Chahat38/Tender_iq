"""The document download queue rotates across sources.

A plain ``ORDER BY opportunity_id DESC`` let the portal with the highest
ids fill every batch, so the older portals never left the queue. These
tests pin the round-robin order on a throwaway SQLite file.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from models import NormalizedOpportunity
from storage import Storage
from storage_common import interleave_by_source

DEADLINE = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "queue.db")
    try:
        yield st
    finally:
        st.close()


def add_tender(storage, source_name: str, external_id: str, document_urls: list[str]) -> None:
    source_id = storage.get_or_create_source(source_name, "QueueAdapter")
    storage.upsert_opportunity(
        NormalizedOpportunity(
            external_id=external_id,
            title=f"Tender {external_id}",
            source_url=f"https://{source_name.lower().replace(' ', '-')}.example/{external_id}",
            source_name=source_name,
            deadline=DEADLINE,
            document_urls=document_urls,
        ),
        source_id,
    )


def queue_sources(storage, limit: int = 0, source_name: str | None = None) -> list[str]:
    return [
        row["source_name"]
        for row in storage.list_documents_needing_fetch(limit, source_name=source_name)
    ]


def test_two_sources_three_pending_limit_four_gets_two_each(storage) -> None:
    # "Old" is inserted first, so it holds the LOW ids; "New" holds the
    # high ones and used to win every slot under newest-first ordering.
    add_tender(
        storage,
        "Old Portal",
        "OLD-1",
        ["https://old.example/1a.pdf", "https://old.example/1b.pdf"],
    )
    add_tender(storage, "Old Portal", "OLD-2", ["https://old.example/2a.pdf"])
    add_tender(
        storage,
        "New Portal",
        "NEW-1",
        ["https://new.example/1a.pdf", "https://new.example/1b.pdf"],
    )
    add_tender(storage, "New Portal", "NEW-2", ["https://new.example/2a.pdf"])

    assert queue_sources(storage, limit=4) == [
        "Old Portal",
        "New Portal",
        "Old Portal",
        "New Portal",
    ]
    # The limit really caps the batch, and both sources are represented.
    assert len(storage.list_documents_needing_fetch(limit=4)) == 4


def test_oldest_source_is_not_starved(storage) -> None:
    # One old tender with one document, five new tenders with documents.
    add_tender(storage, "Old Portal", "OLD-1", ["https://old.example/1.pdf"])
    for index in range(5):
        add_tender(
            storage,
            "New Portal",
            f"NEW-{index}",
            [f"https://new.example/{index}.pdf"],
        )

    first = queue_sources(storage, limit=1)
    assert first == ["Old Portal"]

    # A second batch without fetching the first one still starts with
    # the old source: the queue is stateless and always interleaves.
    assert queue_sources(storage, limit=6)[:2] == ["Old Portal", "New Portal"]


def test_limit_smaller_than_source_count(storage) -> None:
    for name in ("A Portal", "B Portal", "C Portal"):
        add_tender(storage, name, f"{name[0]}-1", [f"https://{name[0]}.example/1.pdf"])

    assert queue_sources(storage, limit=2) == ["A Portal", "B Portal"]


def test_source_filter_keeps_newest_first_within_source(storage) -> None:
    add_tender(
        storage,
        "Old Portal",
        "OLD-1",
        ["https://old.example/1a.pdf", "https://old.example/1b.pdf"],
    )
    add_tender(storage, "Old Portal", "OLD-2", ["https://old.example/2a.pdf"])
    add_tender(storage, "New Portal", "NEW-1", ["https://new.example/1.pdf"])

    urls = [row["url"] for row in storage.list_documents_needing_fetch(source_name="Old Portal")]
    assert urls == [
        "https://old.example/2a.pdf",
        "https://old.example/1a.pdf",
        "https://old.example/1b.pdf",
    ]
    assert queue_sources(storage, source_name="New Portal") == ["New Portal"]


def test_zero_limit_returns_everything_interleaved(storage) -> None:
    add_tender(storage, "A Portal", "A-1", ["https://a.example/1a.pdf", "https://a.example/1b.pdf"])
    add_tender(storage, "B Portal", "B-1", ["https://b.example/1.pdf"])

    sources = queue_sources(storage, limit=0)
    assert len(sources) == 3
    assert sources == ["A Portal", "B Portal", "A Portal"]


def test_fetched_documents_leave_the_queue(storage) -> None:
    add_tender(
        storage,
        "Old Portal",
        "OLD-1",
        ["https://old.example/1a.pdf", "https://old.example/1b.pdf"],
    )
    add_tender(storage, "New Portal", "NEW-1", ["https://new.example/1.pdf"])

    first = storage.list_documents_needing_fetch(limit=1)[0]
    storage.mark_document_fetched(
        first["id"],
        content_hash="d" * 64,
        storage_path="dd/ddd.pdf",
        mime_type="application/pdf",
        byte_size=5,
        fetched_at="2026-12-10T09:00:00+00:00",
    )

    sources = queue_sources(storage, limit=2)
    # Old Portal still has a second queued document, so it keeps its slot.
    assert sources == ["Old Portal", "New Portal"]
    assert first["id"] not in {row["id"] for row in storage.list_documents_needing_fetch()}


# ----------------------------------------------------------------------
# The interleaver itself (pure function shared by both backends)
# ----------------------------------------------------------------------
def test_interleaver_preserves_order_inside_a_source() -> None:
    rows = [
        {"id": 1, "source_name": "A"},
        {"id": 2, "source_name": "A"},
        {"id": 3, "source_name": "B"},
    ]
    assert [row["id"] for row in interleave_by_source(rows)] == [1, 3, 2]


def test_interleaver_groups_rows_without_a_source() -> None:
    rows = [{"id": 1}, {"id": 2, "source_name": "B"}]
    assert [row["id"] for row in interleave_by_source(rows)] == [1, 2]


def test_interleaver_on_empty_input() -> None:
    assert interleave_by_source([]) == []


def test_interleaver_follows_the_given_source_order() -> None:
    # Rows arrive newest-first ("B" first); the collection order puts
    # "A" (registered earlier) ahead of it.
    rows = [
        {"id": 1, "source_name": "B"},
        {"id": 2, "source_name": "A"},
    ]
    assert [row["id"] for row in interleave_by_source(rows, source_order=["A", "B"])] == [
        2,
        1,
    ]


def test_interleaver_puts_unknown_sources_last() -> None:
    rows = [
        {"id": 1, "source_name": "Ghost"},
        {"id": 2, "source_name": "A"},
    ]
    assert [row["id"] for row in interleave_by_source(rows, source_order=["A"])] == [
        2,
        1,
    ]
