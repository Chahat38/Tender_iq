"""The detail budget goes to listings with no stored documents first.

``enrich_limit`` used to take the listings in listing order, so the same
few tenders were fetched on every run and the documents hidden on other
detail pages never reached the database. These tests use a fake adapter
and a throwaway SQLite file; no network.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from adapters.base import SourceAdapter
from models import NormalizedOpportunity, RawListing
from storage import Storage

SOURCE = "Rotation Source"
DEADLINE = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
BASE = "https://rotation.example.gov.pk"


class FakeAdapter(SourceAdapter):
    """Two-field fake: the detail page adds a description and one PDF."""

    source_name = SOURCE
    base_url = BASE

    def __init__(self, external_ids: list[str], documents: bool = True) -> None:
        super().__init__(offline=True)
        self._ids = external_ids
        self._documents = documents
        self.fetch_calls: list[str] = []

    def fetch_listings(self, since: datetime | None = None) -> list[RawListing]:
        return [
            RawListing(
                external_id=external_id,
                url=f"{BASE}/tender/{external_id}",
                raw_data={"title": f"Tender {external_id}"},
            )
            for external_id in self._ids
        ]

    def normalize(self, raw: RawListing) -> NormalizedOpportunity:
        return NormalizedOpportunity(
            external_id=raw.external_id,
            title=raw.raw_data["title"],
            source_url=raw.url,
            source_name=self.source_name,
            deadline=DEADLINE,
            document_urls=[],
        )

    def extract_documents(self, raw: RawListing) -> list[str]:
        return []

    def fetch_opportunity(self, ref: str) -> RawListing:
        self.fetch_calls.append(ref)
        return RawListing(
            external_id=ref,
            url=f"{BASE}/tender/{ref}",
            raw_data={"description": f"Detail description for {ref}"},
        )

    def normalize_detail(self, raw: RawListing) -> NormalizedOpportunity:
        return NormalizedOpportunity(
            external_id=raw.external_id,
            title=None,
            source_url=raw.url,
            source_name=self.source_name,
            description=raw.raw_data["description"],
            document_urls=(
                [f"{BASE}/files/{raw.external_id}.pdf"] if self._documents else []
            ),
        )


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "rotation.db")
    try:
        yield st
    finally:
        st.close()


def seed_covered(storage: Storage, adapter: FakeAdapter, external_id: str) -> None:
    """Store one listing that already has a description and a document."""
    source_id = storage.get_or_create_source(SOURCE, "FakeAdapter")
    raw = RawListing(
        external_id=external_id,
        url=f"{BASE}/tender/{external_id}",
        raw_data={"title": f"Tender {external_id}"},
    )
    opportunity = adapter.normalize(raw)
    opportunity.description = "Already collected"
    opportunity.document_urls = [f"{BASE}/files/{external_id}.pdf"]
    storage.upsert_opportunity(opportunity, source_id)


def stored_urls(storage: Storage, external_id: str) -> list[str]:
    row = storage.conn.execute(
        "SELECT id FROM opportunities WHERE external_id = ?", (external_id,)
    ).fetchone()
    return [doc["url"] for doc in storage.get_documents(int(row["id"]))]


def test_the_budget_goes_to_a_listing_without_documents(storage) -> None:
    adapter = FakeAdapter(["A", "B"])
    seed_covered(storage, adapter, "A")

    adapter.run(storage=storage, enrich_details=True, enrich_limit=1)

    assert adapter.fetch_calls == ["B"]
    assert stored_urls(storage, "B") == [f"{BASE}/files/B.pdf"]
    assert stored_urls(storage, "A") == [f"{BASE}/files/A.pdf"]


def test_covered_listings_are_not_fetched_again(storage) -> None:
    adapter = FakeAdapter(["A", "B", "C"])
    seed_covered(storage, adapter, "A")
    seed_covered(storage, adapter, "B")

    adapter.run(storage=storage, enrich_details=True, enrich_limit=1)

    assert adapter.fetch_calls == ["C"]


def test_rows_without_a_description_come_before_rows_with_one(storage) -> None:
    adapter = FakeAdapter(["A", "B"])
    seed_covered(storage, adapter, "A")
    # B exists with a description but no documents (a page that had none).
    source_id = storage.get_or_create_source(SOURCE, "FakeAdapter")
    raw = RawListing(external_id="B", url=f"{BASE}/tender/B", raw_data={"title": "B"})
    opportunity = adapter.normalize(raw)
    opportunity.description = "Listing text only"
    storage.upsert_opportunity(opportunity, source_id)
    # C is new: no description, no documents.
    adapter._ids = ["A", "B", "C"]
    adapter.run(storage=storage, enrich_details=True, enrich_limit=1)
    assert adapter.fetch_calls == ["C"]


def test_without_a_limit_the_order_is_unchanged(storage) -> None:
    adapter = FakeAdapter(["A", "B"])
    seed_covered(storage, adapter, "A")

    adapter.run(storage=storage, enrich_details=True, enrich_limit=None)

    assert adapter.fetch_calls == ["A", "B"]


def test_without_storage_the_order_is_unchanged() -> None:
    adapter = FakeAdapter(["A", "B"])

    adapter.run(enrich_details=True, enrich_limit=1)

    assert adapter.fetch_calls == ["A"]


def test_detail_coverage_reports_both_flags(storage) -> None:
    adapter = FakeAdapter(["A", "B"])
    seed_covered(storage, adapter, "A")
    source_id = storage.get_or_create_source(SOURCE, "FakeAdapter")
    raw = RawListing(external_id="B", url=f"{BASE}/tender/B", raw_data={"title": "B"})
    stored = adapter.normalize(raw)
    stored.description = "Only a description"
    storage.upsert_opportunity(stored, source_id)

    coverage = storage.detail_coverage(source_id)

    assert coverage["A"] == (True, True)
    assert coverage["B"] == (True, False)


def test_the_ordering_is_stable_within_each_group(storage) -> None:
    adapter = FakeAdapter(["A", "B", "C", "D"])
    seed_covered(storage, adapter, "A")
    seed_covered(storage, adapter, "D")

    adapter.run(storage=storage, enrich_details=True, enrich_limit=2)

    # B and C are uncovered and keep their listing order.
    assert adapter.fetch_calls == ["B", "C"]


def test_a_zero_limit_fetches_nothing(storage) -> None:
    adapter = FakeAdapter(["A", "B"])
    result = adapter.run(storage=storage, enrich_details=True, enrich_limit=0)
    assert adapter.fetch_calls == []
    assert result.detail_failures == 0
