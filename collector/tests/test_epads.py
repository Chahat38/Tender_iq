"""EPADS adapter tests (offline, saved fixtures)."""

from __future__ import annotations

import re
from datetime import datetime

import pytest
from adapters.epads import OFFLINE_LISTING_GLOB, SOURCE_NAME, EpadsAdapter

_REF_RE = re.compile(r"^P\d+$")


@pytest.fixture()
def adapter() -> EpadsAdapter:
    return EpadsAdapter(offline=True)


def _parse(adapter: EpadsAdapter, page: str):
    return adapter._parse_listing_page(adapter.read_fixture(page))


class TestListingParse:
    def test_parses_all_100_rows_per_page(self, adapter) -> None:
        assert len(_parse(adapter, "epads_listing_p1.html")) == 100
        assert len(_parse(adapter, "epads_listing_p2.html")) == 100

    def test_row_fields(self, adapter) -> None:
        first = _parse(adapter, "epads_listing_p1.html")[0]
        data = first.raw_data
        assert first.external_id.isdigit()
        assert data["reference_number"] == f"P{first.external_id}"
        assert data["title"] and len(data["title"]) > 20
        assert data["organization"]
        assert data["published_text"] and data["closing_text"]
        assert data["procurement_type"]

    def test_reference_badge_is_p_plus_id_on_every_row(self, adapter) -> None:
        for page in ("epads_listing_p1.html", "epads_listing_p2.html"):
            for row in _parse(adapter, page):
                assert row.raw_data["reference_number"] == f"P{row.external_id}"
                assert _REF_RE.match(row.raw_data["reference_number"])

    def test_source_url_is_the_detail_page(self, adapter) -> None:
        first = _parse(adapter, "epads_listing_p1.html")[0]
        assert first.url == (
            f"https://epads.gov.pk/opportunities/federal/procurements/"
            f"{first.external_id}"
        )

    def test_missing_headers_raise(self, adapter) -> None:
        html = "<table><thead><tr><th>Nope</th></tr></thead></table>"
        with pytest.raises(ValueError, match="Unexpected EPADS listing"):
            adapter._parse_listing_page(html)

    def test_page_without_table_is_empty(self, adapter) -> None:
        assert adapter._parse_listing_page("<html><body>maintenance</body></html>") == []

    def test_rows_without_detail_link_are_skipped(self, adapter) -> None:
        html = """
        <table><thead><tr>
          <th>#</th><th>Procurement Title</th><th>Procurement Status</th>
          <th>Type/Procedure</th><th>Details</th>
        </tr></thead><tbody>
          <tr><td>1</td><td>maintenance row</td></tr>
        </tbody></table>
        """
        assert adapter._parse_listing_page(html) == []


class TestNormalize:
    @pytest.fixture()
    def normalized(self, adapter):
        first = _parse(adapter, "epads_listing_p1.html")[0]
        return adapter.normalize(first), first

    def test_identity_fields(self, normalized) -> None:
        opp, raw = normalized
        assert opp.external_id == raw.external_id
        assert opp.reference_number == f"P{raw.external_id}"
        assert opp.source_name == SOURCE_NAME
        assert opp.source_url == raw.url

    def test_timestamps_are_karachi(self, normalized) -> None:
        opp, _ = normalized
        assert opp.published_at is not None
        assert opp.deadline is not None
        assert opp.published_at.tzinfo is not None
        assert opp.published_at.utcoffset().total_seconds() == 5 * 3600
        # Source format: "Monday, September 14, 2026 02:18 PM"
        assert opp.deadline.year >= 2026
        assert isinstance(opp.deadline, datetime)

    def test_federal_rows_have_no_province(self, normalized) -> None:
        opp, _ = normalized
        assert opp.province is None
        assert opp.location is None
        assert opp.category is None
        assert opp.description is None
        assert opp.procurement_type  # kept from the type badge

    def test_titles_keep_full_text_from_title_attribute(self, adapter) -> None:
        rows = _parse(adapter, "epads_listing_p1.html")
        # The visible span text is truncated; the parsed title must be
        # the full title= attribute value when both exist.
        for row in rows[:10]:
            title = row.raw_data["title"]
            assert "..." not in title


class TestRunOffline:
    def test_run_stores_both_fixture_pages(self, tmp_path) -> None:
        from storage import Storage

        adapter = EpadsAdapter(offline=True)
        db = Storage(tmp_path / "epads.db")
        try:
            result = adapter.run(storage=db)
            assert result.found == 200
            # The two saved pages overlap on 4 ids (live data shifted
            # slightly between saves); the rest are distinct.
            assert result.created == 196
            assert result.failed == 0
            stored = db.conn.execute(
                "SELECT COUNT(*) AS n FROM opportunities"
            ).fetchone()
            assert stored["n"] == 196
        finally:
            db.close()

    def test_offline_without_fixtures_raises(self, monkeypatch, tmp_path) -> None:
        import adapters.epads as mod

        monkeypatch.setattr(mod, "FIXTURES_DIR", tmp_path)
        adapter = EpadsAdapter(offline=True)
        with pytest.raises(FileNotFoundError, match="epads_listing"):
            adapter.fetch_listings()
        assert OFFLINE_LISTING_GLOB == "epads_listing*.html"


class TestDetailDocumentDiscovery:
    def test_detail_enrichment_is_supported(self, adapter) -> None:
        # Enables the Stage 2 worker's adapter path (fetch_opportunity is
        # implemented now rather than inherited from SourceAdapter).
        assert adapter.supports_detail_enrichment() is True

    def test_listing_page_still_has_no_documents(self, adapter) -> None:
        assert adapter.extract_documents(_parse(adapter, "epads_listing_p1.html")[0]) == []

    def test_offline_detail_fetch_uses_saved_fixture(self, adapter) -> None:
        raw = adapter.fetch_opportunity("121966")
        assert raw.external_id == "121966"
        assert raw.url == (
            "https://epads.gov.pk/opportunities/federal/procurements/121966"
        )
        assert "Standard Bidding Document" in (raw.raw_html or "")

    def test_offline_detail_fetch_missing_fixture_raises(self, adapter) -> None:
        with pytest.raises(FileNotFoundError, match="No detail fixture"):
            adapter.fetch_opportunity("999999999")

    def test_invalid_external_id_is_rejected(self, adapter) -> None:
        with pytest.raises(ValueError, match="invalid EPADS external id"):
            adapter.fetch_opportunity("not-a-number")

    def test_detail_documents_include_embedded_viewer_and_pdf(self, adapter) -> None:
        detail = adapter.normalize_detail(adapter.fetch_opportunity("121966"))
        urls = detail.document_urls
        assert (
            "https://pa.epads.gov.pk/procurement/goods/224366/sbd" in urls
        ), "EPADS' iframe viewer must be discovered (it is the real document)"
        assert any(url.endswith("notice.pdf") for url in urls)
        assert all(url.startswith("https://") for url in urls)

    def test_detail_description_is_read_from_labelled_field(self, adapter) -> None:
        detail = adapter.normalize_detail(adapter.fetch_opportunity("121966"))
        assert detail.description is not None
        assert "office equipment" in detail.description.lower()

    def test_detail_identity_matches_listing_url(self, adapter) -> None:
        listing = _parse(adapter, "epads_listing_p1.html")[0]
        detail = adapter.fetch_opportunity(listing.external_id)
        # A detail page must never rewrite identity fields on merge.
        assert detail.url == listing.url

    def test_detail_deadline_comes_from_bidding_timer(self, adapter) -> None:
        raw = adapter.fetch_opportunity("121966")
        raw.raw_html = (
            (raw.raw_html or "")
            + '<script>showBiddingTimer("1796908680", "0");</script>'
        )
        detail = adapter.normalize_detail(raw)
        assert detail.deadline is not None
        assert detail.deadline.utcoffset().total_seconds() == 5 * 3600
        assert detail.deadline.isoformat() == "2026-12-10T18:18:00+05:00"

    def test_run_with_detail_enrichment_stores_document_links(self, tmp_path) -> None:
        from storage import Storage

        adapter = EpadsAdapter(offline=True)
        db = Storage(tmp_path / "epads_detail.db")
        try:
            result = adapter.run(storage=db, enrich_details=True, enrich_limit=1)
            assert result.enriched >= 1
            rows = db.conn.execute(
                "SELECT od.url FROM opportunity_documents od "
                "JOIN opportunities o ON o.id = od.opportunity_id "
                "WHERE o.external_id = ?",
                ("121966",),
            ).fetchall()
            urls = [row["url"] for row in rows]
            assert any("224366/sbd" in url for url in urls)
        finally:
            db.close()
