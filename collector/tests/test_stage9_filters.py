"""Stage 9 filter tests: category, organization and province facets.

Storage-level: :meth:`Storage.list_opportunities` /
:meth:`Storage.count_opportunities` and the new facet helpers.
API-level (via the existing harness elsewhere in this directory): the
expanded GET/POST parameters answer exactly the rows the storage layer
selects, and the facet endpoints list lowercase distinct values.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from models import NormalizedOpportunity
from storage import Storage


def _opp(**overrides) -> NormalizedOpportunity:
    """A deterministic opportunity with overridable filter fields."""
    fields = dict(
        title="Supply of laptops",
        organization="Punjab Information Technology Board",
        source_url="https://example.gov.pk/tenders/123",
        source_name="Filter Source",
        deadline=datetime(2099, 1, 1, 12, 0, tzinfo=timezone.utc),
        location="Lahore",
        category="Health",
        province="Punjab",
        external_id="123",
    )
    fields.update(overrides)
    return NormalizedOpportunity(**fields)


@pytest.fixture()
def storage(tmp_path):
    st = Storage(tmp_path / "filters.db")
    yield st
    st.close()


@pytest.fixture()
def source_id(storage) -> int:
    return storage.get_or_create_source("Filter Source", "filter")


@pytest.fixture()
def three_rows(storage, source_id) -> None:
    """Punjab/Health/Lahore, Sindh/Education/Karachi, Punjab/Road works."""
    storage.upsert_opportunity(
        _opp(
            category="Health",
            province="Punjab",
            sector="IT & Telecom",
            department="Information Technology",
            organization="Punjab Information Technology Board",
            external_id="101",
        ),
        source_id,
    )
    storage.upsert_opportunity(
        _opp(
            category="Education",
            province="Sindh",
            sector="Water & Sanitation",
            department="Water & Sanitation",
            organization="Karachi Water and Sewerage Board",
            external_id="102",
        ),
        source_id,
    )
    storage.upsert_opportunity(
        _opp(
            category=None,
            province="Punjab",
            sector="Construction & Works",
            department="Works & Services",
            organization="Executive Engineer Highway Division",
            description="Rehabilitation of the highway and drainage network",
            external_id="103",
        ),
        source_id,
    )


class TestStorageFilters:
    def test_category_exact_case_insensitive(
        self, storage, source_id, three_rows
    ) -> None:
        rows = storage.list_opportunities(category="health")
        assert [row["external_id"] for row in rows] == ["101"]
        assert storage.count_opportunities(category="HEALTH") == 1

    def test_category_without_value_matches_nothing(
        self, storage, source_id, three_rows
    ) -> None:
        # category IS NULL rows are excluded by the exact-match filter.
        assert storage.count_opportunities(category="roads") == 0

    def test_province_exact_case_insensitive(
        self, storage, source_id, three_rows
    ) -> None:
        rows = storage.list_opportunities(province="punjab")
        assert {row["external_id"] for row in rows} == {"101", "103"}
        assert storage.count_opportunities(province="Sindh") == 1

    def test_sector_exact_case_insensitive(
        self, storage, source_id, three_rows
    ) -> None:
        rows = storage.list_opportunities(sector="it & telecom")
        assert [row["external_id"] for row in rows] == ["101"]
        assert storage.count_opportunities(sector="IT & TELECOM") == 1

    def test_department_exact_case_insensitive(
        self, storage, source_id, three_rows
    ) -> None:
        rows = storage.list_opportunities(department="information technology")
        assert [row["external_id"] for row in rows] == ["101"]
        assert storage.count_opportunities(department="Works & Services") == 1

    def test_location_filter_reads_only_the_stored_location(
        self, storage, source_id, three_rows
    ) -> None:
        # Every row is stored in Lahore, so a city filter must not leak rows
        # that merely mention the typed text in their title or description.
        assert {
            row["external_id"]
            for row in storage.list_opportunities(location="Lahore")
        } == {"101", "102", "103"}
        assert storage.list_opportunities(location="information technology") == []
        assert storage.list_opportunities(location="highway") == []
        assert storage.list_opportunities(location="laptops") == []
        assert storage.list_opportunities(location="no-such-token") == []

    def test_location_filter_falls_back_to_text_without_a_stored_location(
        self, storage, source_id
    ) -> None:
        # Portals without a location column still match on their text, so
        # their tenders stay reachable through the city filter.
        storage.upsert_opportunity(
            _opp(
                external_id="201",
                location="",
                title="Supply of laptops for the Lahore office",
            ),
            source_id,
        )
        storage.upsert_opportunity(
            _opp(
                external_id="202",
                location="Islamabad",
                title="Maintenance of the Lahore office",
            ),
            source_id,
        )
        assert [
            row["external_id"]
            for row in storage.list_opportunities(location="Lahore")
        ] == ["201"]
        assert storage.count_opportunities(location="Lahore") == 1

    def test_organization_substring_case_insensitive(
        self, storage, source_id, three_rows
    ) -> None:
        rows = storage.list_opportunities(organization="water")
        assert [row["external_id"] for row in rows] == ["102"]
        assert storage.count_opportunities(
            organization="information technology"
        ) == 1

    def test_filters_combine_with_and(
        self, storage, source_id, three_rows
    ) -> None:
        rows = storage.list_opportunities(
            province="punjab", category="health", organization="information technology"
        )
        assert [row["external_id"] for row in rows] == ["101"]

    def test_no_filters_return_everything(
        self, storage, source_id, three_rows
    ) -> None:
        assert storage.count_opportunities() == 3

    def test_distinct_categories_facet(
        self, storage, source_id, three_rows
    ) -> None:
        assert storage.list_distinct_categories() == ["education", "health"]

    def test_distinct_provinces_facet(
        self, storage, source_id, three_rows
    ) -> None:
        assert storage.list_distinct_provinces() == ["punjab", "sindh"]

    def test_distinct_sector_and_department_facets(
        self, storage, source_id, three_rows
    ) -> None:
        assert storage.list_distinct_sectors() == [
            "construction & works",
            "it & telecom",
            "water & sanitation",
        ]
        assert storage.list_distinct_departments() == [
            "information technology",
            "water & sanitation",
            "works & services",
        ]

    def test_facets_ignore_null_and_empty(
        self, storage, source_id
    ) -> None:
        storage.upsert_opportunity(_opp(category=None, province=None), source_id)
        storage.upsert_opportunity(
            _opp(category="", province="", external_id="104"), source_id
        )
        assert storage.list_distinct_categories() == []
        assert storage.list_distinct_provinces() == []


class TestApiFilterEndpoints:
    """FastAPI surface: same filters via GET params and POST body."""

    @pytest.fixture()
    def client(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        import api

        db_path = tmp_path / "api.db"
        storage = Storage(db_path)
        source_id = storage.get_or_create_source("Filter Source", "filter")
        storage.upsert_opportunity(
            _opp(
                category="Health",
                province="Punjab",
                sector="IT & Telecom",
                department="Information Technology",
                organization="Punjab Information Technology Board",
                external_id="201",
            ),
            source_id,
        )
        storage.upsert_opportunity(
            _opp(
                category="Education",
                province="Sindh",
                sector="Water & Sanitation",
                department="Water & Sanitation",
                organization="Karachi Water and Sewerage Board",
                external_id="202",
            ),
            source_id,
        )
        storage.close()
        monkeypatch.setenv("TENDERSCOUT_DB_PATH", str(db_path))
        app = api.create_app(db_path)
        with TestClient(app) as test_client:
            yield test_client

    def test_get_category_and_province(self, client) -> None:
        body = client.get(
            "/opportunities",
            params={"category": "education", "province": "sindh"},
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["202"]
        assert body["total"] == 1

    def test_get_organization_substring(self, client) -> None:
        body = client.get(
            "/opportunities", params={"organization": "technology"}
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["201"]

    def test_post_query_accepts_new_filters(self, client) -> None:
        body = client.post(
            "/opportunities/query",
            json={"province": "Punjab", "category": "Health"},
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["201"]

    def test_get_sector_and_department(self, client) -> None:
        body = client.get(
            "/opportunities",
            params={"sector": "it & telecom", "department": "information technology"},
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["201"]
        assert body["total"] == 1

    def test_post_query_accepts_sector_and_department(self, client) -> None:
        body = client.post(
            "/opportunities/query",
            json={"sector": "Water & Sanitation"},
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["202"]

    def test_categories_facet_endpoint(self, client) -> None:
        assert client.get("/categories").json() == ["education", "health"]

    def test_provinces_facet_endpoint(self, client) -> None:
        assert client.get("/provinces").json() == ["punjab", "sindh"]

    def test_sector_and_department_facet_endpoints(self, client) -> None:
        assert client.get("/sectors").json() == [
            "it & telecom",
            "water & sanitation",
        ]
        assert client.get("/departments").json() == [
            "information technology",
            "water & sanitation",
        ]

    def test_include_all_facets_complete_the_dropdowns(self, client) -> None:
        provinces = client.get("/provinces?include_all=true").json()
        assert provinces[:3] == ["Punjab", "Sindh", "Khyber Pakhtunkhwa"]
        assert "Azad Jammu & Kashmir" in provinces

        cities = client.get("/locations?include_all=true").json()
        assert "Karachi" in cities
        assert "Lahore" in cities
        assert len(cities) > 300
        # Stored free text is folded onto the canonical name, not repeated.
        assert cities.count("Lahore") == 1

    def test_categories_endpoint_is_listed_in_root(self, client) -> None:
        endpoints = client.get("/").json()["endpoints"]
        assert "categories" in endpoints
        assert "provinces" in endpoints


def test_source_filter_resolves_duplicate_groups(storage: Storage) -> None:
    """A source whose notice another source reported first still lists it.

    POF publishes on the federal portal; POF's own row is never the
    group's representative, so filtering by the POF source must return
    the group's row instead of an empty page.
    """
    first = storage.get_or_create_source("First Source", "first")
    second = storage.get_or_create_source("Second Source", "second")
    older = storage.upsert_opportunity(_opp(external_id="101"), first)
    newer = storage.upsert_opportunity(_opp(external_id="202"), second)
    assert older and newer

    rows = storage.list_opportunities(primary_only=False)
    by_external = {row["external_id"]: row["id"] for row in rows}
    storage.update_duplicate_state(
        by_external["202"],
        duplicate_group_id="group-1",
        is_primary=False,
        source_count=2,
    )
    storage.update_duplicate_state(
        by_external["101"],
        duplicate_group_id="group-1",
        is_primary=True,
        source_count=2,
    )

    # Unfiltered view still shows the notice once.
    assert storage.count_opportunities() == 1
    # The second reporter now resolves to the group's single row.
    assert storage.count_opportunities(source_id=second) == 1
    listed = storage.list_opportunities(source_id=second)
    assert [row["external_id"] for row in listed] == ["101"]


def test_source_ids_filter(storage: Storage) -> None:
    """Several sources at once (the Government/Corporate filter)."""
    first = storage.get_or_create_source("First Source", "first")
    second = storage.get_or_create_source("Second Source", "second")
    storage.upsert_opportunity(_opp(external_id="401"), first)
    storage.upsert_opportunity(_opp(external_id="402"), second)

    assert storage.count_opportunities(source_ids=[first]) == 1
    assert [
        row["external_id"]
        for row in storage.list_opportunities(source_ids=[first])
    ] == ["401"]
    assert {
        row["external_id"]
        for row in storage.list_opportunities(source_ids=[first, second])
    } == {"401", "402"}
    # An empty list means "no source matches", never "ignore the filter".
    assert storage.count_opportunities(source_ids=[]) == 0


class TestApiSourceKindFilter:
    """Government/Corporate families resolved from the source registry."""

    @pytest.fixture()
    def client(self, tmp_path):
        from fastapi.testclient import TestClient

        import api

        db_path = tmp_path / "kinds.db"
        storage = Storage(db_path)
        government = storage.get_or_create_source("PPRA EPMS", "PPRAEpmsAdapter")
        corporate = storage.get_or_create_source("PIA Tenders", "PiaAdapter")
        storage.upsert_opportunity(_opp(external_id="301"), government)
        storage.upsert_opportunity(_opp(external_id="302"), corporate)
        storage.close()
        app = api.create_app(db_path)
        with TestClient(app) as test_client:
            yield test_client

    def test_government_family(self, client) -> None:
        body = client.get(
            "/opportunities", params={"source_kind": "government"}
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["301"]
        assert body["total"] == 1

    def test_corporate_family(self, client) -> None:
        body = client.get(
            "/opportunities", params={"source_kind": "corporate"}
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["302"]

    def test_both_families_return_every_row(self, client) -> None:
        body = client.get(
            "/opportunities",
            params=[("source_kind", "government"), ("source_kind", "corporate")],
        ).json()
        assert {row["external_id"] for row in body["opportunities"]} == {
            "301",
            "302",
        }

    def test_unknown_family_is_rejected(self, client) -> None:
        response = client.get(
            "/opportunities", params={"source_kind": "military"}
        )
        assert response.status_code == 422

    def test_post_body_accepts_source_kind(self, client) -> None:
        body = client.post(
            "/opportunities/query", json={"source_kind": ["corporate"]}
        ).json()
        assert [row["external_id"] for row in body["opportunities"]] == ["302"]

    def test_sources_expose_their_kind(self, client) -> None:
        kinds = {
            row["name"]: row["source_kind"]
            for row in client.get("/sources").json()
        }
        assert kinds["PPRA EPMS"] == "government"
        assert kinds["PIA Tenders"] == "corporate"

    def test_repeated_source_id_picks_several(self, client) -> None:
        ids = [row["id"] for row in client.get("/sources").json()]
        single = client.get(
            "/opportunities", params={"source_id": ids[0]}
        ).json()
        assert single["total"] == 1
        both = client.get(
            "/opportunities",
            params=[("source_id", ids[0]), ("source_id", ids[1])],
        ).json()
        assert {row["external_id"] for row in both["opportunities"]} == {
            "301",
            "302",
        }

    def test_source_id_intersects_with_kind(self, client) -> None:
        corporate = next(
            row
            for row in client.get("/sources").json()
            if row["source_kind"] == "corporate"
        )
        body = client.get(
            "/opportunities",
            params={"source_id": corporate["id"], "source_kind": "government"},
        ).json()
        assert body["total"] == 0

    def test_locations_follow_the_province(self, client) -> None:
        sindh = client.get(
            "/locations", params={"include_all": "true", "province": "Sindh"}
        ).json()
        punjab = client.get(
            "/locations", params={"include_all": "true", "province": "Punjab"}
        ).json()
        assert "Karachi" in sindh
        assert "Lahore" not in sindh
        assert "Lahore" in punjab
        assert "Karachi" not in punjab
        # Province aliases resolve (portals write "KPK").
        kpk = client.get(
            "/locations", params={"include_all": "true", "province": "KPK"}
        ).json()
        assert "Peshawar" in kpk

    def test_unknown_province_offers_no_cities(self, client) -> None:
        assert (
            client.get(
                "/locations", params={"include_all": "true", "province": "Atlantis"}
            ).json()
            == []
        )
