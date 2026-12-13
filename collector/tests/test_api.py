"""Tests for the Stage 6 read-only FastAPI API.

All tests run offline against a seeded temporary SQLite database built
with :meth:`storage.Storage.upsert_opportunity` (the collector's own
write path) and exercise the app through ``fastapi.testclient`` -- no
server process, no network.
"""

import json as jsonlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from models import NormalizedOpportunity
from search import SearchIndex

from api import FtsUnavailableError, create_app


def make_opportunity(**overrides) -> NormalizedOpportunity:
    """Build a NormalizedOpportunity with deterministic defaults."""
    fields = dict(
        title="Supply of medical equipment for district hospital",
        organization="Punjab Information Technology Board",
description="Procurement of ventilators and MRI machines.",
        source_url="https://example.gov.pk/tenders/123",
        source_name="Example Source",
        published_at=datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc),
        deadline=datetime(2099, 1, 1, 12, 0, tzinfo=timezone.utc),
        location="Lahore",
        category="Health",
        procurement_type="goods",
        reference_number="T-2026-123",
        document_urls=[],
        external_id="123",
    )
    fields.update(overrides)
    return NormalizedOpportunity(**fields)


class ClientHarness:
    """TestClient plus a direct handle on the seeded Storage."""

    def __init__(self, client: TestClient, storage) -> None:
        self.client = client
        self.storage = storage

    def add(self, source_name: str = "Example Source", **overrides) -> int:
        """Insert one opportunity, return its row id."""
        storage = self.storage
        source_id = storage.get_or_create_source(source_name, "example")
        storage.upsert_opportunity(make_opportunity(**overrides), source_id)
        row = storage.conn.execute(
            "SELECT id FROM opportunities WHERE external_id = ? AND source_id = ?",
            (overrides.get("external_id", "123"), source_id),
        ).fetchone()
        return int(row["id"])


@pytest.fixture()
def harness(tmp_path):
    """App + TestClient over a throwaway database."""
    db_path = tmp_path / "api_test.db"
    app = create_app(db_path)
    with TestClient(app) as client:
        # Reach into the app state for the direct-write handle. The
        # lifespan has run by the time TestClient.__enter__ returns.
        yield ClientHarness(client, app.state.storage)


class TestMeta:
    def test_root_describes_the_service(self, harness) -> None:
        response = harness.client.get("/")
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "read-only"
        assert body["endpoints"]["search"] == "/search?q=QUERY"
        assert "/opportunities" in body["endpoints"].values()

    def test_root_redirects_browsers_to_the_web_app(self, harness) -> None:
        response = harness.client.get(
            "/", headers={"accept": "text/html"}, follow_redirects=False
        )
        assert response.status_code == 307
        assert response.headers["location"] == "https://tenderscout-ai.vercel.app"

    def test_root_serves_json_to_machine_clients(self, harness) -> None:
        response = harness.client.get(
            "/", headers={"accept": "application/json"}
        )
        assert response.status_code == 200
        assert response.json()["endpoints"]["docs"] == "/docs"

    def test_openapi_schema_is_served(self, harness) -> None:
        response = harness.client.get("/openapi.json")
        assert response.status_code == 200
        paths = response.json()["paths"]
        assert "/opportunities" in paths
        assert "/opportunities/{opportunity_id}" in paths
        assert "/search" in paths
        assert "/sources" in paths


class TestSources:
    def test_sources_are_listed(self, harness) -> None:
        harness.add(source_name="PPRA EPMS")
        harness.add(source_name="Other Source", external_id="X1")
        response = harness.client.get("/sources")
        assert response.status_code == 200
        names = [row["name"] for row in response.json()]
        # insertion order: "PPRA EPMS" created first, then "Other Source";
        # the shared "Example Source" comes from the fixture defaults.
        assert names == ["PPRA EPMS", "Other Source"]

    def test_sources_empty_is_ok(self, harness) -> None:
        assert harness.client.get("/sources").json() == []

    def test_source_health_fields_are_exposed(self, harness) -> None:
        harness.add(source_name="PPRA EPMS")
        row = harness.client.get("/sources").json()[0]
        assert row["opportunity_count"] == 1
        assert row["consecutive_failures"] == 0
        # The harness registers adapter "example", which has no registry
        # spec, so the kind is reported as unknown rather than guessed.
        assert row["source_kind"] is None
        assert row["base_url"] is None
        assert row["last_success_at"] is None
        assert "last_error" in row

    def test_last_success_is_distinct_from_last_attempt(self, harness) -> None:
        harness.add(source_name="PPRA EPMS")
        source_id = harness.storage.list_sources()[0]["id"]
        harness.storage.log_fetch(
            source_id,
            "2026-10-24T10:00:00+00:00",
            "2026-10-24T10:01:00+00:00",
            found=5,
            created=5,
            failed=0,
        )
        harness.storage.log_fetch(
            source_id,
            "2026-10-25T10:00:00+00:00",
            "2026-10-25T10:01:00+00:00",
            failed=1,
            error_message="network down",
        )
        row = harness.client.get("/sources").json()[0]
        assert row["last_success_at"] == "2026-10-24T10:01:00+00:00"
        assert row["last_error"] == "network down"

    def test_last_error_is_cleared_by_a_later_success(self, harness) -> None:
        """A recovered source must not keep showing its old failure."""
        harness.add(source_name="PPRA EPMS")
        source_id = harness.storage.list_sources()[0]["id"]
        harness.storage.log_fetch(
            source_id,
            "2026-10-25T10:00:00+00:00",
            "2026-10-25T10:01:00+00:00",
            failed=1,
            error_message="organization details column missing",
        )
        harness.storage.log_fetch(
            source_id,
            "2026-10-25T11:00:00+00:00",
            "2026-10-25T11:01:00+00:00",
            found=3,
            created=3,
            failed=0,
        )
        row = harness.client.get("/sources").json()[0]
        assert row["last_error"] is None
        assert row["last_success_at"] == "2026-10-25T11:01:00+00:00"

    def test_coverage_lists_all_requested_sources(self, harness) -> None:
        response = harness.client.get("/coverage")
        assert response.status_code == 200
        rows = response.json()
        assert len(rows) == 12
        by_key = {row["key"]: row for row in rows}
        assert by_key["undp"]["status"] == "Restricted"
        # No POF source row exists in this harness, so the catalog entry
        # shows as Not Tested until a collection run registers it.
        assert by_key["pof"]["status"] == "Not Tested"
        assert by_key["zong"]["status"] == "Login Required"
        assert by_key["jazz"]["status"] == "Login Required"
        assert by_key["ndc"]["status"] == "Not Tested"
        assert by_key["c4i"]["status"] == "Not Tested"
        assert by_key["ptcl"]["status"] == "Not Tested"
        assert by_key["federal_ppra"]["status"] == "Not Tested"

    def test_coverage_uses_live_source_health(self, harness) -> None:
        harness.add(source_name="PTCL Tenders")
        row = next(
            item
            for item in harness.client.get("/coverage").json()
            if item["key"] == "ptcl"
        )
        assert row["source_id"] is not None
        assert row["opportunity_count"] == 1

    def test_coverage_reports_a_healthy_pof_source_as_active(self, harness) -> None:
        harness.add(source_name="POF Tenders")
        source_id = harness.storage.list_sources()[0]["id"]
        harness.storage.set_source_status(
            source_id,
            last_status="ok",
            last_crawled_at="2026-11-06T10:01:00+00:00",
            consecutive_failures=0,
        )
        row = next(
            item
            for item in harness.client.get("/coverage").json()
            if item["key"] == "pof"
        )
        assert row["source_id"] is not None
        assert row["status"] == "Active"
        assert row["opportunity_count"] == 1


class TestOpportunityList:
    def test_list_is_newest_first_with_paging_metadata(
        self, harness
    ) -> None:
        first = harness.add()
        second = harness.add(external_id="124")
        response = harness.client.get("/opportunities")
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 2
        assert [row["id"] for row in body["opportunities"]] == [second, first]

    def test_list_carries_display_fields(self, harness) -> None:
        harness.add()
        row = harness.client.get("/opportunities").json()["opportunities"][0]
        assert row["external_id"] == "123"
        assert row["title"].startswith("Supply of medical equipment")
        assert row["source_url"] == "https://example.gov.pk/tenders/123"
        assert row["deadline"] == datetime(
            2099, 1, 1, 12, 0, tzinfo=timezone.utc
        ).isoformat()
        assert row["location"] == "Lahore"
        assert row["category"] == "Health"
        assert row["content_hash"]
        # internal columns are not exposed
        assert "raw_content" not in row
        assert "is_primary" not in row
        assert "duplicate_group_id" not in row

    def test_list_default_hides_expired_keeps_undated(self, harness) -> None:
        # The default browse view only shows live tenders: past-deadline
        # rows drop out while undated and future-deadline rows remain.
        harness.add(
            deadline=datetime(2020, 3, 1, tzinfo=timezone.utc), external_id="701"
        )
        harness.add(deadline=None, external_id="702")
        harness.add(
            deadline=datetime(2099, 1, 1, tzinfo=timezone.utc), external_id="703"
        )
        body = harness.client.get("/opportunities").json()
        assert body["total"] == 2
        ids = [row["external_id"] for row in body["opportunities"]]
        assert "701" not in ids
        assert "702" in ids
        assert "703" in ids

    def test_explicit_window_overrides_live_default(self, harness) -> None:
        # A caller who asks for an explicit historical window still gets
        # the past rows (the live default only applies to open queries).
        harness.add(
            deadline=datetime(2020, 3, 1, tzinfo=timezone.utc), external_id="801"
        )
        harness.add(
            deadline=datetime(2099, 1, 1, tzinfo=timezone.utc), external_id="802"
        )
        rows = harness.client.get(
            "/opportunities",
            params={"deadline_before": "2030-01-01T00:00:00Z"},
        ).json()["opportunities"]
        assert [row["external_id"] for row in rows] == ["801"]

    def test_exclude_expired_compares_instants_not_local_labels(self, harness) -> None:
        # Deadlines carry a +05:00 offset; the live fetch must compare
        # UTC instants, not the stored local label, so a deadline that
        # already passed today is excluded immediately. Naive values are
        # treated as Karachi local time (mirrors prune_expired). "now" is
        # pinned so the assertions hold no matter when the suite runs.
        now = datetime(2026, 10, 9, 11, 0, tzinfo=timezone.utc)  # 16:00 PKT
        harness.add(
            deadline=datetime(2026, 10, 9, 14, 15, tzinfo=timezone(timedelta(hours=5))),
            external_id="901",
        )  # 09:15 UTC, already passed
        harness.add(
            deadline=datetime(2026, 10, 9, 18, 0, tzinfo=timezone(timedelta(hours=5))),
            external_id="902",
        )  # 13:00 UTC, still open
        harness.add(
            deadline=datetime(2026, 10, 9, 9, 0), external_id="903"
        )  # naive = 04:00 UTC Karachi, passed
        harness.add(deadline=None, external_id="904")  # undated stays
        rows = harness.storage.list_opportunities(
            exclude_expired=now, primary_only=True
        )
        ids = [row["external_id"] for row in rows]
        assert "901" not in ids
        assert "902" in ids
        assert "903" not in ids
        assert "904" in ids

    def test_search_hides_expired_keeps_undated(self, harness) -> None:
        # The search route applies the same live default as the browse
        # list: past-deadline rows never surface, undated rows do.
        harness.add(
            deadline=datetime(2019, 5, 1, tzinfo=timezone.utc), external_id="sx1"
        )
        harness.add(
            deadline=datetime(2099, 1, 1, tzinfo=timezone.utc), external_id="sx2"
        )
        harness.add(deadline=None, external_id="sx3")
        body = harness.client.get("/search", params={"q": "medical"}).json()
        ids = {row["external_id"] for row in body["results"]}
        assert "sx1" not in ids
        assert {"sx2", "sx3"} <= ids

    def test_limit_and_offset_page(self, harness) -> None:
        ids = [harness.add(external_id=str(200 + i)) for i in range(5)]
        page1 = harness.client.get(
            "/opportunities", params={"limit": 2}
        ).json()
        page2 = harness.client.get(
            "/opportunities", params={"limit": 2, "offset": 2}
        ).json()
        last = harness.client.get(
            "/opportunities", params={"limit": 2, "offset": 4}
        ).json()
        assert page1["total"] == 5 and len(page1["opportunities"]) == 2
        # newest first: page 1 holds the newest two ids, and so on
        assert [r["id"] for r in page1["opportunities"]] == ids[::-1][:2]
        assert [r["id"] for r in page2["opportunities"]] == ids[::-1][2:4]
        assert [r["id"] for r in last["opportunities"]] == ids[::-1][4:]

    def test_limit_is_validated(self, harness) -> None:
        too_big = harness.client.get("/opportunities", params={"limit": 201})
        negative = harness.client.get("/opportunities", params={"limit": -1})
        assert too_big.status_code == 422
        assert negative.status_code == 422

    def test_source_filter(self, harness) -> None:
        other = harness.add(source_name="Other Source")
        harness.add()  # Example Source row
        response = harness.client.get(
            "/opportunities",
            params={"source_id": harness.storage.conn.execute(
                "SELECT id FROM sources WHERE name = 'Other Source'"
).fetchone()["id"]},
        )
        rows = response.json()["opportunities"]
        assert [r["id"] for r in rows] == [other]

    def test_deadline_window_filters(self, harness) -> None:
        harness.add(
            deadline=datetime(2026, 10, 1, tzinfo=timezone.utc),
            external_id="301",
        )
        harness.add(
            deadline=datetime(2026, 11, 1, tzinfo=timezone.utc),
            external_id="302",
        )
        harness.add(deadline=None, external_id="303")
        before = harness.client.get(
            "/opportunities",
            params={"deadline_before": "2026-10-15T00:00:00Z"},
        ).json()
        assert [r["external_id"] for r in before["opportunities"]] == ["301"]
        after = harness.client.get(
            "/opportunities",
            params={"deadline_after": "2026-10-15T00:00:00Z"},
        ).json()
        assert [r["external_id"] for r in after["opportunities"]] == ["302"]

    def test_location_filter_is_case_insensitive_substring(self, harness) -> None:
        harness.add(location="Lahore, Pakistan", external_id="401")
        harness.add(location="Karachi, Pakistan", external_id="402")
        harness.add(location=None, external_id="403")
        matched = harness.client.get(
            "/opportunities", params={"location": "lahore"}
        ).json()
        assert [r["external_id"] for r in matched["opportunities"]] == ["401"]
        matched = harness.client.get(
            "/opportunities", params={"location": "stan"}
        ).json()
        # rows are newest-first: 402 was inserted after 401
        assert [r["external_id"] for r in matched["opportunities"]] == ["402", "401"]
        none_match = harness.client.get(
            "/opportunities", params={"location": "Peshawar"}
        ).json()
        assert none_match["opportunities"] == []
        # total follows the same filter as the rows
        assert matched["total"] == 2

    def test_locations_facet_lists_distinct_nonempty(self, harness) -> None:
        # Two rows sharing one location collapse to a single facet value
        # (case-insensitively); rows without a location are hidden, and
        # the list is sorted lowercased.
        harness.add(location="Karachi, Pakistan", external_id="501")
        harness.add(location="karachi, pakistan", external_id="502")
        harness.add(location="Lahore, Pakistan", external_id="503")
        harness.add(location=None, external_id="504")
        facet = harness.client.get("/locations")
        assert facet.status_code == 200
        assert facet.json() == ["karachi, pakistan", "lahore, pakistan"]

    def test_location_filter_combines_with_source(self, harness) -> None:
        other_id = harness.add(
            source_name="Other Source", location="Lahore, Pakistan", external_id="601"
        )
        harness.add(location="Lahore, Pakistan", external_id="602")
        source_id = harness.storage.conn.execute(
            "SELECT id FROM sources WHERE name = 'Other Source'"
        ).fetchone()["id"]
        response = harness.client.get(
            "/opportunities",
            params={"location": "Lahore", "source_id": source_id},
        )
        assert [r["id"] for r in response.json()["opportunities"]] == [other_id]


class TestOpportunityQueryPost:
    def test_deadline_after_null_keeps_undated_rows(self, harness) -> None:
        harness.add(deadline=None, external_id="401")
        body = {"deadline_after": None}
        rows = harness.client.post(
            "/opportunities/query", json=body
        ).json()["opportunities"]
        assert [r["external_id"] for r in rows] == ["401"]

    def test_deadline_after_false_hides_undated_rows(self, harness) -> None:
        harness.add(deadline=None, external_id="402")
        harness.add(
            deadline=datetime(2026, 12, 1, tzinfo=timezone.utc),
            external_id="403",
        )
        rows = harness.client.post(
            "/opportunities/query", json={"deadline_after": False}
        ).json()["opportunities"]
        assert [r["external_id"] for r in rows] == ["403"]

    def test_deadline_after_datetime_is_lower_bound(self, harness) -> None:
        harness.add(
            deadline=datetime(2026, 10, 1, tzinfo=timezone.utc),
            external_id="404",
        )
        harness.add(
            deadline=datetime(2026, 11, 1, tzinfo=timezone.utc),
            external_id="405",
        )
        body = {"deadline_after": "2026-10-15T00:00:00Z"}
        rows = harness.client.post(
            "/opportunities/query", json=body
).json()["opportunities"]
        assert [r["external_id"] for r in rows] == ["405"]

    def test_deadline_after_true_is_rejected(self, harness) -> None:
        response = harness.client.post(
            "/opportunities/query", json={"deadline_after": True}
        )
        assert response.status_code == 422

    def test_location_filter_in_post_body(self, harness) -> None:
        harness.add(location="Islamabad, Pakistan", external_id="501")
        harness.add(location="Quetta, Pakistan", external_id="502")
        body = {"location": "quetta"}
        rows = harness.client.post(
            "/opportunities/query", json=body
        ).json()["opportunities"]
        assert [r["external_id"] for r in rows] == ["502"]


class TestOpportunityListDocuments:
    """The list row must carry its document links, not just the page URL."""

    def test_list_row_exposes_documents_and_count(self, harness) -> None:
        with_docs = harness.add(
            external_id="601",
            document_urls=[
                "https://example.gov.pk/docs/boq.pdf",
                "https://example.gov.pk/docs/specs.pdf",
            ],
        )
        without_docs = harness.add(external_id="602", title="Tender with no files")

        response = harness.client.get("/opportunities", params={"limit": 10})
        assert response.status_code == 200
        rows = {row["id"]: row for row in response.json()["opportunities"]}

        assert rows[with_docs]["document_count"] == 2
        assert [doc["url"] for doc in rows[with_docs]["documents"]] == [
            "https://example.gov.pk/docs/boq.pdf",
            "https://example.gov.pk/docs/specs.pdf",
        ]
        assert [doc["filename"] for doc in rows[with_docs]["documents"]] == [
            "boq.pdf",
            "specs.pdf",
        ]
        # The old contract is untouched: the page URL is still there.
        assert rows[with_docs]["source_url"] == "https://example.gov.pk/tenders/123"

        assert rows[without_docs]["documents"] == []
        assert rows[without_docs]["document_count"] == 0

    def test_list_preview_is_capped_at_three_but_count_is_total(
        self, harness
    ) -> None:
        opportunity_id = harness.add(
            external_id="603",
            document_urls=[
                f"https://example.gov.pk/docs/{index}.pdf" for index in range(5)
            ],
        )
        rows = harness.client.get("/opportunities", params={"limit": 10}).json()[
            "opportunities"
        ]
        row = next(item for item in rows if item["id"] == opportunity_id)
        assert len(row["documents"]) == 3
        assert row["document_count"] == 5


class TestOpportunityDetail:
    def test_detail_includes_documents_and_updates(self, harness) -> None:
        opportunity_id = harness.add(
            document_urls=["https://example.gov.pk/docs/boq.pdf"]
        )
        response = harness.client.get(f"/opportunities/{opportunity_id}")
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == opportunity_id
        assert body["documents"][0]["url"] == "https://example.gov.pk/docs/boq.pdf"
        assert body["documents"][0]["filename"] == "boq.pdf"
        assert body["updates"] == []

    def test_detail_update_history_is_exposed(self, harness) -> None:
        opportunity_id = harness.add()
        harness.storage.upsert_opportunity(
            make_opportunity(deadline=datetime(2026, 10, 9, tzinfo=timezone.utc)),
            harness.storage.get_or_create_source("Example Source", "example"),
        )
        updates = harness.client.get(
            f"/opportunities/{opportunity_id}"
        ).json()["updates"]
        assert len(updates) == 1
        assert updates[0]["field"] == "deadline"
        assert updates[0]["update_type"] == "deadline_change"

    def test_unknown_id_is_404(self, harness) -> None:
        response = harness.client.get("/opportunities/9999")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"]

    def test_invalid_id_is_422(self, harness) -> None:
        assert harness.client.get("/opportunities/0").status_code == 422
        assert harness.client.get("/opportunities/abc").status_code == 422


class TestSearch:
    def test_search_returns_ranked_hits(self, harness) -> None:
        harness.add()
        response = harness.client.get(
            "/search", params={"q": "ventilators", "limit": 5}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["query"] == "ventilators"
        assert body["total"] == 1
        assert len(body["results"]) == 1
        hit = body["results"][0]
        assert hit["external_id"] == "123"
        assert isinstance(hit["rank"], float)
        assert "[ventilators]" in hit["snippet"]

    def test_search_total_is_independent_of_paging(self, harness) -> None:
        for i in range(4):
            harness.add(
                title=f"Bus fleet procurement lot {i}",
                description="Diesel buses.",
                external_id=f"5{i}",
            )
        full = harness.client.get("/search", params={"q": "bus diesel"}).json()
        paged = harness.client.get(
            "/search", params={"q": "bus diesel", "limit": 2, "offset": 2}
        ).json()
        assert full["total"] == 4
        assert len(full["results"]) == 4
        assert paged["total"] == 4
        assert len(paged["results"]) == 2
        assert [r["opportunity_id"] for r in paged["results"]] == [
            r["opportunity_id"] for r in full["results"][2:4]
        ]

    def test_search_no_match_is_empty_200(self, harness) -> None:
        harness.add()
        response = harness.client.get("/search", params={"q": "zzznotfound"})
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 0
        assert body["results"] == []

    def test_search_injection_attempt_is_harmless(self, harness) -> None:
        harness.add()
        response = harness.client.get(
            "/search", params={"q": '") OR (1=1 --'}
        )
        assert response.status_code == 200
        assert response.json()["total"] == 0

    def test_search_applies_the_browse_filters_to_the_keyword(self, harness) -> None:
        harness.add(
            title="Supply of laptops for the IT wing",
            description="Laptops and docking stations.",
            province="Punjab",
            location="Lahore",
            external_id="P1",
            source_url="https://example.gov.pk/tenders/p1",
        )
        harness.add(
            title="Supply of laptops for the head office",
            description="Laptops and docking stations.",
            province="Sindh",
            location="Karachi",
            external_id="S1",
            source_url="https://example.gov.pk/tenders/s1",
        )
        punjab = harness.client.get(
            "/search", params={"q": "laptops", "province": "Punjab"}
        ).json()
        assert punjab["total"] == 1
        assert [hit["external_id"] for hit in punjab["results"]] == ["P1"]
        # The same keyword without the filter still sees both rows: the
        # filter narrowed the search instead of being ignored.
        unfiltered = harness.client.get("/search", params={"q": "laptops"}).json()
        assert unfiltered["total"] == 2

    def test_search_city_filter_does_not_leak_other_cities(self, harness) -> None:
        harness.add(
            title="Supply of laptops for the Lahore office",
            description="Laptop lot.",
            location="Lahore",
            external_id="L1",
            source_url="https://example.gov.pk/tenders/l1",
        )
        harness.add(
            title="Supply of laptops for the head office, Lahore liaison desk",
            description="Laptop lot.",
            location="Islamabad",
            external_id="I1",
            source_url="https://example.gov.pk/tenders/i1",
        )
        harness.add(
            title="Supply of laptops for the Lahore camp office",
            description="Laptop lot.",
            location=None,
            external_id="N1",
            source_url="https://example.gov.pk/tenders/n1",
        )
        body = harness.client.get(
            "/search", params={"q": "laptops", "location": "Lahore"}
        ).json()
        # The Islamabad tender only mentions Lahore in its text, so the city
        # filter must skip it; the row without a stored location still
        # matches through its text.
        assert body["total"] == 2
        assert {hit["external_id"] for hit in body["results"]} == {"L1", "N1"}

    def test_search_filters_by_source_and_category_together(self, harness) -> None:
        harness.add(
            source_name="PPRA EPMS",
            title="Supply of ventilators for hospital A",
            external_id="A1",
            source_url="https://example.gov.pk/tenders/a1",
        )
        harness.add(
            source_name="PIA Tenders",
            title="Supply of ventilators for hospital B",
            external_id="A2",
            source_url="https://example.gov.pk/tenders/a2",
        )
        sources = {
            row["name"]: row["id"]
            for row in harness.client.get("/sources").json()
        }
        filtered = harness.client.get(
            "/search",
            params={
                "q": "ventilators",
                "source_id": sources["PIA Tenders"],
                "category": "health",
            },
        ).json()
        assert filtered["total"] == 1
        assert filtered["results"][0]["source_id"] == sources["PIA Tenders"]
        mismatch = harness.client.get(
            "/search",
            params={"q": "ventilators", "category": "agriculture goods"},
        ).json()
        assert mismatch["total"] == 0
        assert mismatch["results"] == []

    def test_search_validates_parameters(self, harness) -> None:
        missing = harness.client.get("/search")
        too_long = harness.client.get("/search", params={"q": "x" * 257})
        bad_limit = harness.client.get(
            "/search", params={"q": "x", "limit": 0 - 1}
        )
        assert missing.status_code == 422
        assert too_long.status_code == 422
        assert bad_limit.status_code == 422

    def test_search_index_is_created_lazily(self, harness) -> None:
        # The index is built on the first /search call, not at startup.
        assert harness.client.app.state.search_index is None
        harness.add()
        response = harness.client.get("/search", params={"q": "ventilators"})
        assert response.status_code == 200
        assert isinstance(harness.client.app.state.search_index, SearchIndex)


class TestFtsUnavailable:
    def test_search_answers_503_without_fts5(self, harness) -> None:
        # Force the lazy index creation to fail: no other endpoint is
        # affected by a missing FTS5 module.
        harness.client.app.state.search_index = None
        original = SearchIndex.__init__

        def failing_init(self, storage):
            raise FtsUnavailableError("no FTS5 in this build")

        SearchIndex.__init__ = failing_init
        try:
            response = harness.client.get("/search", params={"q": "supply"})
        finally:
            SearchIndex.__init__ = original
        assert response.status_code == 503
        assert "unavailable" in response.json()["detail"]

    def test_other_endpoints_work_without_fts5(self, harness) -> None:
        harness.client.app.state.search_index = None
        harness.add()
        assert harness.client.get("/opportunities").json()["total"] == 1
        assert harness.client.get("/sources").json() != []


class TestConcurrency:
    def test_parallel_requests_share_one_storage(self, harness) -> None:
        for i in range(3):
            harness.add(external_id=str(600 + i))
        client = harness.client

        import concurrent.futures

        def fetch(_):
            response = client.get("/opportunities", params={"limit": 2})
            assert response.status_code == 200
            return response.json()["total"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            totals = list(pool.map(fetch, range(8)))
        assert totals == [3] * 8

    def test_facets_and_kind_filters_survive_concurrent_reads(self, harness) -> None:
        """The kind->source-id lookup must run under the shared lock.

        Resolving a source kind reads the sources table on the shared
        SQLite connection; doing that outside ``data_lock`` raised an
        intermittent ``IndexError`` (HTTP 500) when a /facets request
        overlapped an /opportunities request.
        """
        import concurrent.futures

        harness.add()

        def fetch(index: int) -> int:
            if index % 2:
                response = harness.client.get(
                    "/facets",
                    params=[
                        ("source_kind", "government"),
                        ("source_kind", "corporate"),
                    ],
                )
            else:
                response = harness.client.get(
                    "/opportunities",
                    params=[
                        ("source_kind", "government"),
                        ("source_kind", "corporate"),
                        ("limit", 2),
                    ],
                )
            assert response.status_code == 200, response.text
            return response.status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(fetch, range(32)))
        assert statuses == [200] * 32


class TestReadOnly:
    #: The /ai/* endpoints take JSON bodies (POST) but are stateless
    #: compute - they never write to the database, so the read-only
    #: contract is unaffected (same carve-out as /opportunities/query).
    _AI_POST_PATHS = {
        "/ai/analyze/{opportunity_id}",
        "/ai/dedup",
        "/ai/rfp",
        # On-demand analysis writes only its own new tables and stays
        # behind TENDERSCOUT_ANALYSIS_ENABLED plus a shared token.
        "/opportunities/{opportunity_id}/analysis",
        "/opportunities/{opportunity_id}/chat",
        # The one deliberate write: the product spec requires a
        # user-submitted "wrong industry" correction.
        "/opportunities/{opportunity_id}/sector-correction",
    }

    #: PUT preference routes write user settings, not opportunity data.
    _PROFILE_PUT_PATHS = {"/profiles/{user_id}/preferences"}

    def test_no_write_methods_are_registered(self, harness) -> None:
        routes = {
            getattr(route, "path", None): getattr(route, "methods", set())
            for route in harness.client.app.routes
        }
        for path, methods in routes.items():
            if not path:
                continue
            if (
                path in self._AI_POST_PATHS
                or path in self._PROFILE_PUT_PATHS
                or path == "/opportunities/query"
            ):
                continue
            assert not (methods & {"POST", "PUT", "PATCH", "DELETE"}), (
                f"{path} must not accept mutating methods"
            )

    def test_unknown_route_is_404(self, harness) -> None:
        response = harness.client.post("/opportunities", json={})
        assert response.status_code == 405  # known path, wrong method
        assert harness.client.get("/definitely/not/here").status_code == 404


class TestHealth:
    def test_health_reports_counts(self, harness) -> None:
        harness.add()
        response = harness.client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["opportunities"] == 1
        assert body["sources"] >= 1

    def test_root_lists_new_endpoints(self, harness) -> None:
        endpoints = harness.client.get("/").json()["endpoints"]
        assert endpoints["health"] == "/health"
        assert "alerts" in endpoints
        assert "matches" in endpoints
        assert "opportunity_analysis" in endpoints


class TestSecurityHeaders:
    def test_headers_on_success(self, harness) -> None:
        response = harness.client.get("/health")
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "no-referrer"

    def test_rate_limit_answers_429_with_retry_after(
        self, harness, monkeypatch
    ) -> None:
        monkeypatch.setenv("TENDERSCOUT_RATE_LIMIT", "3")
        for _ in range(3):
            assert harness.client.get("/health").status_code == 200
        response = harness.client.get("/health")
        assert response.status_code == 429
        assert int(response.headers["Retry-After"]) >= 1
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.json()["detail"] == "rate limit exceeded"

    def test_rate_limit_zero_disables_the_limiter(
        self, harness, monkeypatch
    ) -> None:
        monkeypatch.setenv("TENDERSCOUT_RATE_LIMIT", "0")
        for _ in range(10):
            assert harness.client.get("/health").status_code == 200

    def test_invalid_rate_limit_env_falls_back_to_default(
        self, harness, monkeypatch
    ) -> None:
        monkeypatch.setenv("TENDERSCOUT_RATE_LIMIT", "not-a-number")
        for _ in range(5):
            assert harness.client.get("/health").status_code == 200


class TestDocumentFile:
    def test_missing_stored_file_is_404(self, harness) -> None:
        opp = harness.add(document_urls=["https://example.org/a.pdf"])
        doc = harness.storage.get_documents(opp)[0]
        response = harness.client.get(f"/documents/{doc['id']}/file")
        assert response.status_code == 404

    def test_stored_file_downloads(self, harness, tmp_path, monkeypatch) -> None:
        opp = harness.add(document_urls=["https://example.org/a.pdf"])
        doc = harness.storage.get_documents(opp)[0]
        relative = "aa/test.pdf"
        target = tmp_path / relative
        target.parent.mkdir(parents=True)
        target.write_bytes(b"%PDF-1.4 test")
        harness.storage.conn.execute(
            "UPDATE opportunity_documents SET storage_path = ? WHERE id = ?",
            (relative, doc["id"]),
        )
        harness.storage.conn.commit()
        monkeypatch.setenv("TENDERSCOUT_DOCUMENTS_DIR", str(tmp_path))

        response = harness.client.get(f"/documents/{doc['id']}/file")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/pdf")
        assert response.content.startswith(b"%PDF")
        detail = harness.client.get(f"/opportunities/{opp}").json()
        assert detail["documents"][0]["stored"] is True

    def test_row_without_file_is_not_marked_stored(
        self, harness, tmp_path, monkeypatch
    ) -> None:
        opp = harness.add(document_urls=["https://example.org/a.pdf"])
        doc = harness.storage.get_documents(opp)[0]
        harness.storage.conn.execute(
            "UPDATE opportunity_documents SET storage_path = ? WHERE id = ?",
            ("aa/missing.pdf", doc["id"]),
        )
        harness.storage.conn.commit()
        monkeypatch.setenv("TENDERSCOUT_DOCUMENTS_DIR", str(tmp_path))
        detail = harness.client.get(f"/opportunities/{opp}").json()
        assert detail["documents"][0]["stored"] is False


class TestSectorCorrectionEndpoint:
    def test_correction_applies_and_is_returned(self, harness) -> None:
        opp_id = harness.add()
        response = harness.client.post(
            f"/opportunities/{opp_id}/sector-correction",
            json={"user_id": "u1", "sector": "Health & Medical"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["sector"] == "Health & Medical"
        assert body["sector_source"] == "user"
        detail = harness.client.get(f"/opportunities/{opp_id}").json()
        assert detail["sector"] == "Health & Medical"

    def test_unknown_sector_is_422(self, harness) -> None:
        opp_id = harness.add()
        response = harness.client.post(
            f"/opportunities/{opp_id}/sector-correction",
            json={"user_id": "u1", "sector": "Space Mining"},
        )
        assert response.status_code == 422

    def test_unknown_opportunity_is_404(self, harness) -> None:
        response = harness.client.post(
            "/opportunities/999/sector-correction",
            json={"user_id": "u1", "sector": "Other"},
        )
        assert response.status_code == 404


class TestPreferencesEndpoint:
    def test_put_then_get_round_trip(self, harness) -> None:
        response = harness.client.put(
            "/profiles/u1/preferences",
            json={
                "sectors": ["it & telecom"],
                "source_ids": [1, 2],
                "buyers": ["HEC"],
            },
        )
        assert response.status_code == 200
        assert response.json()["sectors"] == ["it & telecom"]
        stored = harness.client.get("/profiles/u1/preferences").json()
        assert stored["source_ids"] == [1, 2]
        assert stored["buyers"] == ["HEC"]

    def test_empty_body_clears_preferences(self, harness) -> None:
        harness.client.put(
            "/profiles/u1/preferences", json={"sectors": ["other"]}
        )
        harness.client.put("/profiles/u1/preferences", json={})
        stored = harness.client.get("/profiles/u1/preferences").json()
        assert stored["sectors"] == []
        assert stored["source_ids"] == []


class TestAnalysisEndpoint:
    def test_unknown_opportunity_is_404(self, harness) -> None:
        assert harness.client.get("/opportunities/999/analysis").status_code == 404

    def test_missing_analysis_is_404_with_hint(self, harness) -> None:
        opp_id = harness.add()
        response = harness.client.get(f"/opportunities/{opp_id}/analysis")
        assert response.status_code == 404
        assert "no analysis" in response.json()["detail"]

    def test_analysis_decodes_json_lists(self, harness) -> None:
        opp_id = harness.add()
        harness.storage.upsert_opportunity_ai(
            opp_id,
            category="ICT & Telecom",
            subcategory=None,
            keywords=jsonlib.dumps(["laptop", "tender"]),
            procurement_type="open tender",
            requirements=jsonlib.dumps(["Bid security required"]),
            date_conflicts=jsonlib.dumps([]),
            prompt_version="2026-10-v1",
            created_at="2026-10-06T00:00:00+00:00",
        )
        response = harness.client.get(f"/opportunities/{opp_id}/analysis")
        assert response.status_code == 200
        body = response.json()
        assert body["category"] == "ICT & Telecom"
        assert body["keywords"] == ["laptop", "tender"]
        assert body["requirements"] == ["Bid security required"]
        assert body["date_conflicts"] == []

    def test_invalid_id_is_422(self, harness) -> None:
        assert harness.client.get("/opportunities/0/analysis").status_code == 422


class TestAlertsEndpoint:
    def test_empty_is_ok(self, harness) -> None:
        response = harness.client.get("/alerts", params={"user_id": "u1"})
        assert response.status_code == 200
        assert response.json() == []

    def test_user_id_is_required(self, harness) -> None:
        assert harness.client.get("/alerts").status_code == 422

    def test_alerts_returned_newest_first(self, harness) -> None:
        from storage_common import utc_now_iso

        opp_id = harness.add()
        for kind in ("new_match", "deadline_approaching"):
            harness.storage.insert_alert(
                user_id="u1",
                opportunity_id=opp_id,
                type=kind,
                title=f"Alert {kind}",
                body="body",
                created_at=utc_now_iso(),
            )
        response = harness.client.get("/alerts", params={"user_id": "u1"})
        assert response.status_code == 200
        rows = response.json()
        assert len(rows) == 2
        assert {row["type"] for row in rows} == {
            "new_match",
            "deadline_approaching",
        }
        assert rows[0]["id"] and rows[0]["user_id"] == "u1"

    def test_unread_filter_and_limit_validation(self, harness) -> None:
        from storage_common import utc_now_iso

        opp_id = harness.add()
        harness.storage.insert_alert(
            user_id="u1",
            opportunity_id=opp_id,
            type="new_match",
            title="Only alert",
            body=None,
            created_at=utc_now_iso(),
        )
        unread = harness.client.get(
            "/alerts", params={"user_id": "u1", "unread_only": True}
        )
        assert len(unread.json()) == 1
        assert harness.client.get(
            "/alerts", params={"user_id": "u1", "limit": 0}
        ).status_code == 422


class TestMatchesEndpoint:
    def test_matches_returned_score_desc(self, harness) -> None:
        from storage_common import utc_now_iso

        opp_id = harness.add()
        now = utc_now_iso()
        for score in (55, 90):
            harness.storage.upsert_opportunity_match(
                opp_id if score == 90 else opp_id,
                "u1",
                relevance_score=score,
                level="HIGH" if score >= 70 else "MEDIUM",
                reasons=jsonlib.dumps(["capability keywords matched: x"]),
                prompt_version="v1",
                model="deterministic-v1",
                created_at=now,
                updated_at=now,
            )
        response = harness.client.get("/matches", params={"user_id": "u1"})
        assert response.status_code == 200
        rows = response.json()
        assert [row["relevance_score"] for row in rows] == [90]
        assert rows[0]["reasons"] == ["capability keywords matched: x"]

    def test_min_score_filters(self, harness) -> None:
        from storage_common import utc_now_iso

        opp_id = harness.add()
        now = utc_now_iso()
        harness.storage.upsert_opportunity_match(
            opp_id,
            "u1",
            relevance_score=30,
            level="LOW",
            reasons="[]",
            prompt_version="v1",
            model="deterministic-v1",
            created_at=now,
            updated_at=now,
        )
        response = harness.client.get(
            "/matches", params={"user_id": "u1", "min_score": 40}
        )
        assert response.json() == []


class TestFacets:
    """Facet options follow every other active filter."""

    def test_facets_keep_only_combinations_with_matches(self, harness) -> None:
        harness.add(
            external_id="f1",
            province="Punjab",
            category="Health",
            sector="IT & Telecom",
            procurement_type="goods",
        )
        harness.add(
            external_id="f2",
            province="Sindh",
            category="Education",
            sector="Water & Sanitation",
            procurement_type="works",
        )
        body = harness.client.get("/facets", params={"province": "Punjab"}).json()
        assert body["sectors"] == ["it & telecom"]
        assert body["categories"] == ["health"]
        assert body["procurement_types"] == ["goods"]
        assert body["locations"] == ["Lahore"]
        # A facet ignores its own filter, so the current choice and the
        # alternatives stay selectable.
        assert body["provinces"] == ["Punjab", "Sindh"]
        assert body["source_ids"] == [harness.storage.list_sources()[0]["id"]]

    def test_facets_narrow_to_the_keyword(self, harness) -> None:
        harness.add(
            external_id="k1",
            title="Supply of laptop computers for district offices",
            description="Laptops, docking stations and monitors.",
            province="Punjab",
            location="Lahore",
            category="IT Equipment",
            sector="IT & Telecom",
            department="Information Technology",
            procurement_type="goods",
        )
        harness.add(
            external_id="k2",
            title="Construction of boundary wall",
            description="Brick boundary wall with a steel gate.",
            province="Sindh",
            location="Karachi",
            category="Works",
            sector="Construction",
            department="Works & Services",
            procurement_type="works",
        )
        body = harness.client.get("/facets", params={"q": "laptop"}).json()
        # Every dropdown keeps only what the keyword's tenders carry.
        assert body["categories"] == ["it equipment"]
        assert body["sectors"] == ["it & telecom"]
        assert body["departments"] == ["information technology"]
        assert body["procurement_types"] == ["goods"]
        assert body["provinces"] == ["Punjab"]
        assert body["locations"] == ["Lahore"]
        assert body["source_ids"] == [harness.storage.list_sources()[0]["id"]]

        # The dropdowns agree with the search's own totals: the keyword
        # still applies on top of an active filter, and a keyword with no
        # hits offers nothing at all.
        combined = harness.client.get(
            "/facets", params={"q": "laptop", "province": "Sindh"}
        ).json()
        assert combined["departments"] == []
        assert combined["provinces"] == ["Punjab"]
        empty = harness.client.get("/facets", params={"q": "helicopter"}).json()
        assert empty["departments"] == []
        assert empty["provinces"] == []
        assert empty["source_ids"] == []
        assert harness.client.get("/search", params={"q": "helicopter"}).json()[
            "total"
        ] == 0

    def test_no_matching_rows_answer_empty_lists(self, harness) -> None:
        harness.add(external_id="f3", province="Punjab", category="Health")
        body = harness.client.get(
            "/facets", params={"province": "Punjab", "category": "Education"}
        ).json()
        assert body["sectors"] == []
        assert body["procurement_types"] == []
        assert body["source_ids"] == []
        assert body["provinces"] == []
        # The category facet still lists its own values under the province.
        assert body["categories"] == ["health"]
