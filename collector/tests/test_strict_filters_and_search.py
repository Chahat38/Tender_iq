"""Strict search, facets counts, expired-never-shown and property tests."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from models import NormalizedOpportunity
from search import SYNONYMS, SearchIndex
from storage import Storage
from storage_common import NULL_DEADLINE_FILTER

from api import create_app

NOW = datetime.now(timezone.utc)
FUTURE = NOW + timedelta(days=30)
PAST = NOW - timedelta(days=2)


def make(**overrides: Any) -> NormalizedOpportunity:
    values: dict[str, Any] = dict(
        title="Supply of laptops and servers for offices",
        organization="Punjab Information Technology Board",
        description="Procurement of computer hardware and network switches.",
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


class TestStrictSearch:
    def test_and_across_all_words_in_title_org_description_and_documents(
        self, tmp_path
    ) -> None:
        storage = Storage(tmp_path / "strict.db")
        source_id = storage.get_or_create_source("Example", "ExampleAdapter")
        storage.upsert_opportunity(
            make(
                external_id="doc",
                title="Maintenance contract",
                organization="Health Department",
                description="Routine service.",
                document_urls=["https://example.test/docs/boiler.pdf"],
            ),
            source_id,
        )
        storage.conn.execute(
            "UPDATE opportunity_documents SET extracted_text = ?",
            ("Annual boiler inspection and safety certificate",),
        )
        storage.conn.commit()
        storage.upsert_opportunity(
            make(
                external_id="road1",
                title="Road construction in district",
                organization="Works Department",
                description="Asphalt overlay.",
            ),
            source_id,
        )
        storage.upsert_opportunity(
            make(
                external_id="road2",
                title="Construction of bridge",
                organization="Works Department",
                description="Concrete works.",
            ),
            source_id,
        )
        index = SearchIndex(storage)
        # AND: both words must appear in the same tender.
        hits = index.search("road construction")
        assert [hit.external_id for hit in hits] == ["road1"]
        assert index.count("road construction") == 1
        # Documents extracted text is searched too.
        assert [hit.external_id for hit in index.search("boiler inspection")] == ["doc"]
        # Organization text is searched.
        assert [hit.external_id for hit in index.search("health department")] == ["doc"]
        # No fuzzy or related fallback for a zero-result query.
        assert index.search("helicopter submarine") == []
        assert index.count("helicopter submarine") == 0
        assert index.search("road xyzzy") == []
        storage.close()

    def test_synonyms_are_explicit_and_strict(self, tmp_path) -> None:
        storage = Storage(tmp_path / "syn.db")
        source_id = storage.get_or_create_source("Example", "ExampleAdapter")
        storage.upsert_opportunity(
            make(external_id="1", title="Supply of computer notebooks", description=None),
            source_id,
        )
        index = SearchIndex(storage)
        assert "computer" in SYNONYMS["laptop"]
        assert [hit.external_id for hit in index.search("laptop")] == ["1"]
        # No OR fallback across unrelated words.
        assert index.search("laptop helicopter") == []
        storage.close()

    def test_snippet_highlights_matched_stems(self, tmp_path) -> None:
        storage = Storage(tmp_path / "hl.db")
        source_id = storage.get_or_create_source("Example", "ExampleAdapter")
        storage.upsert_opportunity(make(external_id="1"), source_id)
        index = SearchIndex(storage)
        hit = index.search("laptop")[0]
        # "laptop" is an explicit synonym of "computer", so the matched
        # synonym in the snippet is highlighted (no silent fuzzy match).
        assert "[computer]" in hit.snippet
        storage.close()


class TestFacetsCountsAndStrictness:
    def test_facets_carry_counts_and_hide_zero_options(self, tmp_path) -> None:
        storage = Storage(tmp_path / "facets.db")
        source_id = storage.get_or_create_source("Example", "ExampleAdapter")
        storage.upsert_opportunity(
            make(external_id="1", location="Lahore", sector="IT & Telecom"), source_id
        )
        storage.upsert_opportunity(
            make(external_id="2", location="Karachi", sector="IT & Telecom"), source_id
        )
        storage.upsert_opportunity(
            make(external_id="3", location="Lahore", sector="Health & Medical"),
            source_id,
        )
        facets = storage.list_facets(exclude_expired=NOW)
        assert facets["counts"]["locations"]["lahore"] == 2
        assert facets["counts"]["locations"]["karachi"] == 1
        scoped = storage.list_facets(sector="IT & Telecom", exclude_expired=NOW)
        assert scoped["locations"] == ["karachi", "lahore"]
        assert scoped["counts"]["locations"] == {"karachi": 1, "lahore": 1}
        health = storage.list_facets(sector="Health & Medical", exclude_expired=NOW)
        assert health["locations"] == ["lahore"]
        assert "karachi" not in health["locations"]
        storage.close()


class ApiHarness:
    def __init__(self, client: TestClient, storage: Storage) -> None:
        self.client = client
        self.storage = storage

    def add(self, **overrides: Any) -> int:
        source_name = overrides.pop("source_name", "Example")
        source_id = self.storage.get_or_create_source(source_name, "ExampleAdapter")
        self.storage.upsert_opportunity(make(**overrides), source_id)
        row = self.storage.conn.execute(
            "SELECT id FROM opportunities WHERE external_id = ? AND source_id = ?",
            (overrides.get("external_id", "1"), source_id),
        ).fetchone()
        return int(row["id"])


@pytest.fixture()
def harness(tmp_path):
    app = create_app(tmp_path / "api.db")
    with TestClient(app) as client:
        yield ApiHarness(client, app.state.storage)


class TestExpiredNeverReturned:
    def test_every_route_hides_expired_rows(self, harness) -> None:
        harness.add(
            external_id="open",
            title="Open road construction tender",
            deadline=NOW + timedelta(days=3),
            location="Lahore",
        )
        harness.add(
            external_id="expired",
            title="Expired road construction tender",
            deadline=PAST,
            location="Quetta",
        )
        # List, including the deprecated include_expired flag.
        for params in ({}, {"include_expired": "true"}, {"status": "closed"}):
            rows = harness.client.get("/opportunities", params=params).json()
            ids = [row["external_id"] for row in rows["opportunities"]]
            assert ids == ["open"] if params.get("status") != "closed" else ids == []
        # Search.
        body = harness.client.get(
            "/search", params={"q": "road construction"}
        ).json()
        assert [row["external_id"] for row in body["results"]] == ["open"]
        assert body["total"] == 1
        # Facets.
        facets = harness.client.get("/facets").json()
        assert facets["locations"] == ["Lahore"]
        assert "Quetta" not in facets["locations"]
        # Notifications: both new and closing-soon buckets.
        notes = harness.client.get("/notifications", params={"window_days": 7}).json()
        assert [row["external_id"] for row in notes["new_tenders"]] == ["open"]
        assert [
            row["external_id"] for row in notes["closing_soon"]
        ] == ["open"]
        # POST query.
        rows = harness.client.post(
            "/opportunities/query", json={"sector": "IT & Telecom"}
        ).json()["opportunities"]
        assert [row["external_id"] for row in rows] == ["open"]

    def test_facets_api_includes_counts_for_offered_values(self, harness) -> None:
        harness.add(external_id="1", location="Lahore", sector="IT & Telecom")
        harness.add(external_id="2", location="Lahore", sector="Health & Medical")
        body = harness.client.get("/facets").json()
        assert body["counts"]["locations"]["Lahore"] == 2
        scoped = harness.client.get(
            "/facets", params={"sector": "Health & Medical"}
        ).json()
        assert scoped["locations"] == ["Lahore"]
        assert scoped["counts"]["locations"]["Lahore"] == 1
        # A facet ignores its own filter so the current choice stays valid.
        assert scoped["sectors"] == ["health & medical", "it & telecom"]
        assert scoped["counts"]["sectors"]["health & medical"] == 1

    def test_facets_api_matches_search_scope(self, harness) -> None:
        harness.add(
            external_id="1",
            title="Supply of laptops",
            description="Computers for offices.",
            location="Lahore",
        )
        harness.add(
            external_id="2",
            title="Road construction",
            description="Civil works.",
            location="Karachi",
        )
        facets = harness.client.get("/facets", params={"q": "laptop"}).json()
        assert facets["locations"] == ["Lahore"]
        assert facets["counts"]["locations"]["Lahore"] == 1
        assert "Karachi" not in facets["locations"]


class TestStrictFilterProperty:
    def test_random_offered_options_keep_total_positive_and_rows_match(
        self, tmp_path
    ) -> None:
        storage = Storage(tmp_path / "property.db")
        source_id = storage.get_or_create_source("Example", "ExampleAdapter")
        rng = random.Random(42)
        locations = ["Lahore", "Karachi", "Islamabad"]
        sectors = ["IT & Telecom", "Health & Medical", "Construction & Works"]
        categories = ["Equipment & IT Infrastructure", "Software Consultancy"]
        departments = ["Information Technology", "Health", "Education"]
        types = ["goods", "works", "services"]
        counter = 0
        for location in locations:
            for sector in sectors:
                for _ in range(3):
                    counter += 1
                    storage.upsert_opportunity(
                        make(
                            external_id=f"P{counter}",
                            title=f"Tender {counter} construction laptops",
                            location=location,
                            sector=sector,
                            category=rng.choice(categories),
                            department=rng.choice(departments),
                            procurement_type=rng.choice(types),
                            deadline=FUTURE,
                        ),
                        source_id,
                    )

        field_map = {
            "locations": ("location", "Location"),
            "sectors": ("sector", "Sector"),
            "categories": ("category", "Category"),
            "departments": ("department", "Department"),
            "procurement_types": ("procurementType", "Procurement type"),
        }
        for _ in range(25):
            chosen: dict[str, str] = {}
            for _step in range(4):
                facets = storage.list_facets(
                    location=chosen.get("location"),
                    sector=chosen.get("sector"),
                    category=chosen.get("category"),
                    department=chosen.get("department"),
                    procurement_type=chosen.get("procurementType"),
                    exclude_expired=NOW,
                )
                options: list[tuple[str, str]] = []
                for facet_key, (param, _label) in field_map.items():
                    if param in chosen:
                        continue
                    values = facets[facet_key]
                    if values:
                        options.append((param, rng.choice(values)))
                if not options:
                    break
                param, value = rng.choice(options)
                chosen[param] = value
            assert len(chosen) >= 1
            where, params = storage._opportunity_filter_clause(
                source_id=None,
                location=chosen.get("location"),
                sector=chosen.get("sector"),
                category=chosen.get("category"),
                department=chosen.get("department"),
                procurement_type=chosen.get("procurementType"),
                deadline_before=None,
                deadline_after=NULL_DEADLINE_FILTER,
                primary_only=True,
                exclude_expired=NOW,
            )
            total_rows = storage.conn.execute(
                f"SELECT * FROM opportunities o {where} ORDER BY o.id", params
            ).fetchall()
            assert total_rows, f"filter combination returned no rows: {chosen}"
            for row in total_rows:
                if chosen.get("location"):
                    assert chosen["location"].lower() in (row["location"] or "").lower()
                for key, column in (
                    ("sector", "sector"),
                    ("category", "category"),
                    ("department", "department"),
                    ("procurementType", "procurement_type"),
                ):
                    if chosen.get(key):
                        assert (row[column] or "").lower() == chosen[key].lower()
        storage.close()
