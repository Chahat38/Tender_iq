"""Crawler quality tests: snapshot accumulation, pagination, guards, docs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from adapters.base import RunResult, env_page_cap
from adapters.gb_ppra import GbPpraAdapter
from adapters.kppra import KppraActiveTendersAdapter
from adapters.punjab_eproc import PunjabEprocAdapter
from adapters.sindh_sppra import SindhSppraAdapter
from models import NormalizedOpportunity
from ops import run_source
from registry import SourceSpec, register_source
from storage import Storage

NOW = datetime.now(timezone.utc)
FUTURE = NOW + timedelta(days=30)
PAST = NOW - timedelta(days=2)


def make(**overrides: Any) -> NormalizedOpportunity:
    values: dict[str, Any] = dict(
        title="Supply of laptops and servers",
        organization="Punjab Information Technology Board",
        description="Supply of computers for offices.",
        source_url="https://example.test/t/1",
        source_name="Example",
        deadline=FUTURE,
        location="Lahore",
        province="Punjab",
        sector="IT & Telecom",
        department="Information Technology",
        category="Equipment & IT Infrastructure",
        procurement_type="goods",
        external_id="1",
    )
    values.update(overrides)
    return NormalizedOpportunity(**values)


class FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text
        self.status_code = 200


class FakeHttp:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.urls: list[str] = []

    def get(self, url: str) -> FakeResponse:
        self.urls.append(url)
        return FakeResponse(self.pages[url])


def sindh_page(rows: list[tuple[str, str, str]], serial_start: int) -> str:
    body = []
    for index, (title, close_date, _location) in enumerate(rows):
        serial = str(serial_start + index)
        body.append(
            "<tr>"
            f'<td class="column-Serial">{serial}</td>'
            f'<td class="column-sppra_id">S{serial}</td>'
            '<td class="column-organization_name">Works Department</td>'
            '<td class="column-advertise_date">01 Dec, 2026</td>'
            f'<td class="column-close_date">{close_date}</td>'
            '<td class="column-upload_on">01 Dec, 2026</td>'
            f'<td class="column-tender_title">{title}</td>'
            "</tr>"
        )
    return (
        '<table id="tender_list"><thead><tr>'
        '<th class="column-Serial">Serial</th>'
        '<th class="column-sppra_id">ID</th>'
        '<th class="column-organization_name">Org</th>'
        '<th class="column-advertise_date">Ad</th>'
        '<th class="column-close_date">Close</th>'
        '<th class="column-upload_on">Upload</th>'
        '<th class="column-tender_title">Title</th>'
        "</tr></thead><tbody>" + "".join(body) + "</tbody></table>"
    )


def gb_page(cards: list[tuple[str, str]]) -> str:
    blocks = []
    for index, (title, closing) in enumerate(cards):
        ref = f"TSE-2026120{index}001"
        blocks.append(
            '<div class="job-post-item">'
            f"<h2>[{ref}]</h2><h2>{title}</h2>"
            '<span class="badge">Tender Notice</span>'
            '<div><i class="fa-university"></i><a>GB Works Department</a></div>'
            '<div class="mr-3 text-success"><span class="fa-calendar"></span>'
            "01 Dec, 2026</div>"
            '<div class="mr-3 text-danger"><span class="fa-calendar"></span>'
            f"{closing}</div>"
            f'<a href="/storage/proc_files/{ref}.pdf">Notice</a>'
            f'<a href="/procurementdetails/{index + 1}">View Details</a>'
            "</div>"
        )
    return "<html><body>" + "".join(blocks) + "</body></html>"


class TestThreeRunAccumulation:
    def test_new_updated_unchanged_and_expired_rows(self, tmp_path) -> None:
        storage = Storage(tmp_path / "accumulate.db")
        source_id = storage.get_or_create_source("Example", "ExampleAdapter")

        # Run 1: three new rows (A/B open, C expires after this run, E open).
        assert storage.upsert_opportunity(make(external_id="A"), source_id) == "created"
        assert storage.upsert_opportunity(make(external_id="B"), source_id) == "created"
        assert (
            storage.upsert_opportunity(
                make(external_id="C", deadline=PAST), source_id
            )
            == "created"
        )
        assert storage.upsert_opportunity(make(external_id="E"), source_id) == "created"
        first_seen = {
            row["external_id"]: row["first_seen_at"]
            for row in storage.conn.execute(
                "SELECT external_id, first_seen_at FROM opportunities"
            )
        }
        # Age last_seen_at so the next run visibly refreshes it.
        old_seen = (NOW - timedelta(days=2)).isoformat()
        storage.conn.execute("UPDATE opportunities SET last_seen_at = ?", (old_seen,))
        storage.conn.commit()
        storage.prune_expired(now=NOW)
        assert storage.count_opportunities() == 3  # A, B, E (C expired)

        # Run 2: A unchanged, B changed, C still expired, E missing (kept open),
        # D new. The listing no longer contains C.
        assert storage.upsert_opportunity(make(external_id="A"), source_id) == "unchanged"
        assert (
            storage.upsert_opportunity(
                make(external_id="B", title="Supply of laptops and servers (revised)"),
                source_id,
            )
            == "updated"
        )
        assert storage.upsert_opportunity(make(external_id="D"), source_id) == "created"
        storage.prune_expired(now=NOW)
        rows = {
            row["external_id"]: row
            for row in storage.conn.execute(
                "SELECT * FROM opportunities ORDER BY external_id"
            )
        }
        assert sorted(rows) == ["A", "B", "D", "E"]
        assert rows["A"]["last_seen_at"] > old_seen
        assert rows["A"]["first_seen_at"] == first_seen["A"]
        assert rows["B"]["first_seen_at"] == first_seen["B"]
        assert rows["B"]["title"].endswith("(revised)")
        history = storage.conn.execute(
            "SELECT field, new_value FROM opportunity_updates WHERE opportunity_id = ?",
            (rows["B"]["id"],),
        ).fetchall()
        assert any(row["field"] == "title" for row in history)

        # Run 3: A/B/D unchanged; C (expired, no longer listed) is pruned;
        # a stale undated row is pruned too; fresh undated row stays.
        assert storage.upsert_opportunity(make(external_id="A"), source_id) == "unchanged"
        assert storage.upsert_opportunity(make(external_id="D"), source_id) == "unchanged"
        storage.upsert_opportunity(make(external_id="U-old", deadline=None), source_id)
        storage.upsert_opportunity(make(external_id="U-new", deadline=None), source_id)
        stale = (NOW - timedelta(days=45)).isoformat()
        storage.conn.execute(
            "UPDATE opportunities SET last_seen_at = ? WHERE external_id = 'U-old'",
            (stale,),
        )
        storage.conn.commit()
        removed = storage.prune_expired(now=NOW)
        assert removed == 1  # C was already pruned in run 2; U-old is stale
        remaining = [
            row["external_id"]
            for row in storage.conn.execute(
                "SELECT external_id FROM opportunities ORDER BY external_id"
            )
        ]
        assert remaining == ["A", "B", "D", "E", "U-new"]
        storage.close()

    def test_listing_documents_get_kind(self, tmp_path) -> None:
        storage = Storage(tmp_path / "docs.db")
        source_id = storage.get_or_create_source("Example", "ExampleAdapter")
        urls = [
            "https://kppra.gov.pk/staff/force_download.php?file=abc.pdf",
            "https://www.gbppra.gov.pk/storage/proc_files/x.pdf",
            "https://www.ajkppra.gov.pk/uploadfiles/tenderdocuments/x.pdf",
            "https://ndma.gov.pk/storage/tenders/2026/x.pdf",
            "https://epads.gov.pk/sbd/123",
            "https://epms.ppra.gov.pk/pdf?file=abc",
        ]
        storage.upsert_opportunity(make(document_urls=urls), source_id)
        kinds = {
            row["url"]: row["kind"]
            for row in storage.conn.execute(
                "SELECT url, kind FROM opportunity_documents"
            )
        }
        assert kinds[urls[0]] == "notice"
        assert kinds[urls[1]] == "notice"
        assert kinds[urls[2]] == "notice"
        assert kinds[urls[3]] == "notice"
        assert kinds[urls[4]] == "bidding_document"
        assert kinds[urls[5]] == "notice"
        storage.close()


class TestAdaptivePagination:
    def test_sindh_filters_open_rows_and_stops_after_k_no_open_pages(
        self, monkeypatch
    ) -> None:
        monkeypatch.delenv("TENDERSCOUT_MAX_PAGES_SINDH_SPPRA", raising=False)
        monkeypatch.delenv("TENDERSCOUT_ADAPTIVE_K", raising=False)
        pages = {}
        for page in range(1, 7):
            rows = []
            if page == 1:
                rows.append(("Open tender one", "2099-12-31 23:59:59", "Karachi"))
            if page == 5:
                rows.append(("Open tender five", "2099-12-31 23:59:59", "Karachi"))
            if page != 1:
                rows.append(("Old archive row", "2020-01-01 00:00:00", "Karachi"))
            pages[f"http://e.pprasindh.gov.pk/tenderlst?tender_list[page]={page}"] = (
                sindh_page(rows, page * 100)
            )
        http = FakeHttp(pages)
        adapter = SindhSppraAdapter(http_client=http)
        rows = adapter.fetch_listings()
        assert [row.raw_data["title"] for row in rows] == ["Open tender one"]
        assert len(http.urls) == 4  # pages 1..4: 3 consecutive no-open pages
        assert "page]=5" not in " ".join(http.urls)

    def test_sindh_env_cap_and_k_override(self, monkeypatch) -> None:
        monkeypatch.setenv("TENDERSCOUT_MAX_PAGES_SINDH_SPPRA", "2")
        pages = {}
        for page in range(1, 5):
            pages[f"http://e.pprasindh.gov.pk/tenderlst?tender_list[page]={page}"] = (
                sindh_page([("Old", "2020-01-01 00:00:00", "Karachi")], page)
            )
        http = FakeHttp(pages)
        SindhSppraAdapter(http_client=http).fetch_listings()
        assert len(http.urls) == 2

        monkeypatch.setenv("TENDERSCOUT_MAX_PAGES_SINDH_SPPRA", "10")
        monkeypatch.setenv("TENDERSCOUT_ADAPTIVE_K", "1")
        http2 = FakeHttp(pages)
        SindhSppraAdapter(http_client=http2).fetch_listings()
        assert len(http2.urls) == 1  # page 1 has no open row -> stop after K=1

    def test_gb_ppra_stops_after_three_no_open_pages(self, monkeypatch) -> None:
        monkeypatch.delenv("TENDERSCOUT_MAX_PAGES_GB_PPRA", raising=False)
        monkeypatch.delenv("TENDERSCOUT_ADAPTIVE_K", raising=False)
        pages = {}
        for page in range(1, 7):
            closing = "31 Dec, 2099" if page in (1, 5) else "01 Jan, 2020"
            pages[f"https://www.gbppra.gov.pk/viewall?page={page}"] = gb_page(
                [(f"GB tender page {page}", closing)]
            )
        http = FakeHttp(pages)
        adapter = GbPpraAdapter(http_client=http)
        rows = adapter.fetch_listings()
        assert [row.raw_data["title"] for row in rows] == [
            "GB tender page 1",
            "GB tender page 2",
            "GB tender page 3",
            "GB tender page 4",
        ]
        assert len(http.urls) == 4
        monkeypatch.setenv("TENDERSCOUT_MAX_PAGES_GB_PPRA", "2")
        http2 = FakeHttp(pages)
        GbPpraAdapter(http_client=http2).fetch_listings()
        assert len(http2.urls) == 2

    def test_env_page_cap(self, monkeypatch) -> None:
        monkeypatch.setenv("TENDERSCOUT_MAX_PAGES_TEST_SOURCE", "7")
        assert env_page_cap("test-source", 200) == 7
        monkeypatch.setenv("TENDERSCOUT_MAX_PAGES_TEST_SOURCE", "bad")
        assert env_page_cap("test-source", 200) == 200


class TestClearErrors:
    def test_kppra_without_table_raises(self) -> None:
        adapter = KppraActiveTendersAdapter(http_client=FakeHttp({}))
        with pytest.raises(ValueError, match="no results table"):
            adapter._parse_listing_page("<html><body>blocked</body></html>")

    def test_kppra_empty_table_raises_on_fetch(self) -> None:
        headers = "".join(
            f"<th>{name}</th>"
            for name in (
                "Tender No",
                "Tender Description",
                "Procurement Entity",
                "Date of Advertisement",
                "Closing Date",
                "Tender/EOI",
                "Bidding Documents",
                "Action",
            )
        )
        html = (
            "<html><table><thead><tr>" + headers + "</tr></thead>"
            "<tbody></tbody></table></html>"
        )
        adapter = KppraActiveTendersAdapter(
            http_client=FakeHttp({"https://kppra.gov.pk/activetenders": html})
        )
        with pytest.raises(RuntimeError, match="parsed 0 rows"):
            adapter.fetch_listings()

    def test_punjab_empty_grid_raises_on_fetch(self) -> None:
        html = (
            '<html><body><input name="__VIEWSTATE" value="x">'
            "Server Error</body></html>"
        )
        adapter = PunjabEprocAdapter(
            http_client=FakeHttp(
                {"https://eproc.punjab.gov.pk/Admin_Tender_Search.aspx": html}
            )
        )
        with pytest.raises(RuntimeError, match="parsed 0 rows"):
            adapter.fetch_listings()


class TestZeroRowGuard:
    def test_zero_rows_marks_run_failed_with_clear_error(self, tmp_path) -> None:
        storage = Storage(tmp_path / "guard.db")
        register_source(
            storage,
            SourceSpec(
                key="guard_fake",
                source_name="Guard Source",
                base_url="https://guard.example",
                adapter_type="GuardAdapter",
                terms_checked=True,
            ),
        )

        class GuardAdapter:
            source_name = "Guard Source"

            def run(self, **kwargs: Any) -> RunResult:
                return RunResult(found=0, created=0)

        outcome = run_source(storage, GuardAdapter(), "guard_fake")
        assert outcome["result"].failed >= 1
        assert any("zero-row guard" in message for message in outcome["result"].errors)
        source = storage.get_source_by_id(outcome["source_id"])
        assert source["last_status"] == "failed"
        assert source["consecutive_failures"] == 1
        logs = storage.list_sources()
        assert logs[0]["last_found"] == 0
        storage.close()
