"""Tests for the unified filter engine and the subject classifier."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from filters import parse_exclude
from models import NormalizedOpportunity
from search import SearchIndex
from taxonomy import classify_sector

NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# A4: IT & Telecom included / excluded table (60 titles, half IT)
# ---------------------------------------------------------------------------

IT_TITLES = [
    "Supply of laptop computers for district offices",
    "Procurement of servers and storage arrays",
    "Installation of network switches and routers",
    "Enterprise resource planning software licences",
    "Development of a web portal for complaints",
    "Mobile app development for citizen services",
    "CCTV and access control system for the campus",
    "Fibre optic cable laying between offices",
    "Cloud hosting and managed database services",
    "Cybersecurity audit and penetration testing",
    "Supply of desktop workstations and monitors",
    "Annual maintenance of printers and scanners",
    "Data centre cooling and rack infrastructure",
    "Video conferencing equipment and installation",
    "SMS gateway and bulk messaging platform",
    "Website redesign and content management system",
    "IT consultancy for digital transformation",
    "Supply of uninterruptible power supply for the server room",
    "Biometric attendance system with software",
    "Geographic information system and dashboards",
    "Provision of broadband internet service",
    "Supply of satellite communication terminals",
    "Network firewall and intrusion prevention",
    "Digitisation of land records and data entry",
    "Helpdesk and IT support services",
    "Supply of tablets for field health workers",
    "Software development for hospital records",
    "Telecom exchange equipment upgrade",
    "Procurement of computer hardware for schools",
    "Electronic security system for the airport",
]

NOT_IT_TITLES = [
    "Supply of vehicle tyres for the transport pool",
    "Repair and maintenance of buses",
    "Construction of a boundary wall",
    "Civil works for the new office building",
    "Road rehabilitation in the district",
    "Network of roads in the industrial area",
    "Supply of office furniture and chairs",
    "Procurement of stationery and printing paper",
    "Printer toner cartridges supply",
    "Computer stationery and continuous paper",
    "Supply of diesel generators",
    "Electrical works and street lights",
    "Solar power plant installation",
    "Supply of medicines for hospitals",
    "Laboratory equipment for the diagnostic centre",
    "Advocacy and communication campaign",
    "Media buying and advertisement campaign",
    "Irrigation canal lining",
    "Water supply scheme for the village",
    "Sewerage and drainage improvement",
    "Supply of school textbooks",
    "Fertilizer and seed procurement",
    "Uniform cloth for police constables",
    "Catering services for the training centre",
    "Rental of office accommodation",
    "Insurance services for the fleet",
    "Mining lease survey and geological study",
    "Hardware material for general maintenance",
    "Supply of ambulances",
    "Wheat procurement for the food department",
]


class TestItClassification:
    @pytest.mark.parametrize("title", IT_TITLES)
    def test_it_titles_are_it(self, title: str) -> None:
        assert classify_sector(title=title).label == "IT & Telecom"

    @pytest.mark.parametrize("title", NOT_IT_TITLES)
    def test_non_it_titles_are_not_it(self, title: str) -> None:
        assert classify_sector(title=title).label != "IT & Telecom"

    def test_buyer_is_not_an_input(self) -> None:
        # The signature has no buyer parameter at all; a telecom company's
        # vehicle repair must be Transport, not IT.
        result = classify_sector(
            title="Repair of company vehicles",
            description="Telecom company fleet servicing.",
        )
        assert result.label == "Transport & Vehicles"

    def test_it_equipment_bought_by_health_is_it(self) -> None:
        result = classify_sector(
            title="Supply of computers and servers",
            description="For the provincial health department hospital programme.",
        )
        assert result.label == "IT & Telecom"

    def test_unknown_subject_is_other(self) -> None:
        assert classify_sector(title="Miscellaneous works").label == "Other"
        assert classify_sector(title="").label == "Other"


# ---------------------------------------------------------------------------
# A3: exclude words + A7: counts agree
# ---------------------------------------------------------------------------


@pytest.fixture()
def storage(tmp_path):
    from storage import Storage

    st = Storage(tmp_path / "filters.db")
    yield st
    st.close()


@pytest.fixture()
def index(storage):
    return SearchIndex(storage)


@pytest.fixture()
def source_id(storage) -> int:
    return storage.get_or_create_source("Example Source", "example")


def add(storage, source_id, external_id: str, **overrides) -> int:
    fields = dict(
        title=f"Tender {external_id}",
        organization="Example Buyer",
        description="General procurement.",
        source_url=f"https://example.gov.pk/{external_id}",
        source_name="Example Source",
        deadline=NOW + timedelta(days=20),
        location="Lahore",
        category="Goods",
        external_id=external_id,
    )
    fields.update(overrides)
    storage.upsert_opportunity(NormalizedOpportunity(**fields), source_id)
    return storage.conn.execute(
        "SELECT id FROM opportunities WHERE external_id = ?", (external_id,)
    ).fetchone()["id"]


class TestExclude:
    def test_parse_exclude_cleans_and_caps(self) -> None:
        assert parse_exclude(" tyres , , Furniture ") == ["tyres", "Furniture"]
        assert parse_exclude("Tyres,tyres,TYRES") == ["Tyres"]
        assert len(parse_exclude(",".join(f"w{i}" for i in range(20)))) == 10
        assert parse_exclude(None) == []

    def test_exclude_drops_matching_tender(self, storage, index, source_id) -> None:
        add(storage, source_id, "1", title="Supply of tyres")
        add(storage, source_id, "2", title="Supply of chairs")
        clause, params = storage.opportunity_filter_clause(
            source_id=None,
            deadline_before=None,
            deadline_after=None,
            exclude="tyres",
        )
        rows = storage.conn.execute(
            f"SELECT external_id FROM opportunities{clause}", params
        ).fetchall()
        assert [row["external_id"] for row in rows] == ["2"]
        assert storage.count_opportunities(exclude="tyres") == 1
        assert len(storage.list_opportunities(exclude="tyres")) == 1

    def test_exclude_never_reads_the_buyer(self, storage, source_id) -> None:
        # Buyer is named "Tyres and Tubes Ltd" but the tender is furniture.
        add(
            storage,
            source_id,
            "1",
            title="Supply of office chairs",
            organization="Tyres and Tubes Ltd",
        )
        assert storage.count_opportunities(exclude="tyres") == 1

    def test_exclude_matches_whole_words(self, storage, source_id) -> None:
        add(storage, source_id, "1", title="Supply of tyres")
        add(storage, source_id, "2", title="Attire for the band")
        # "attire" contains "tire" but not "tyre", and "tyre" is not a
        # whole word inside it, so only the tyre tender drops out.
        assert storage.count_opportunities(exclude="tyre") == 1
        assert storage.count_opportunities(exclude="attire") == 1

    def test_count_equals_pages_with_exclude(self, storage, source_id) -> None:
        for i in range(7):
            add(
                storage,
                source_id,
                str(i),
                title="Tyre supply" if i % 2 else "Furniture supply",
            )
        total = storage.count_opportunities(exclude="furniture")
        pages = []
        for offset in range(0, 10, 3):
            pages.extend(
                storage.list_opportunities(
                    limit=3, offset=offset, exclude="furniture"
                )
            )
        assert total == 3
        assert total == len(pages)


# ---------------------------------------------------------------------------
# A2: keyword scope and reference ranking
# ---------------------------------------------------------------------------


class TestKeywordScope:
    def test_reference_number_is_searchable(self, storage, index, source_id) -> None:
        add(storage, source_id, "1", reference_number="SSGC/LP/EPADS2/PT/2210385")
        hits = index.search("2210385")
        assert [hit.external_id for hit in hits] == ["1"]

    def test_exact_reference_ranks_first(self, storage, index, source_id) -> None:
        add(
            storage,
            source_id,
            "1",
            title="Supply of medical equipment",
            description="Reference SSGC 12345 appears in passing.",
            reference_number="OTHER/999",
        )
        add(
            storage,
            source_id,
            "2",
            title="Supply of medical equipment",
            reference_number="SSGC 12345",
        )
        hits = index.search("SSGC 12345")
        assert hits[0].external_id == "2"

    def test_organization_keyword_matches(self, storage, index, source_id) -> None:
        add(storage, source_id, "1", organization="Punjab Information Technology Board")
        hits = index.search("Punjab")
        assert [hit.external_id for hit in hits] == ["1"]


class TestStatusAndBuyer:
    def test_status_open_and_closed(self, storage, source_id) -> None:
        add(storage, source_id, "1", deadline=NOW + timedelta(days=10))
        add(storage, source_id, "2", deadline=NOW - timedelta(days=1))
        assert storage.count_opportunities(status="open") == 1
        # Old ?status=closed links stay safe: expired rows are never shown.
        assert storage.count_opportunities(status="closed") == 0
        assert storage.count_opportunities(status="closing") == 0

    def test_default_sort_is_closing_first(self, storage, source_id) -> None:
        add(storage, source_id, "1", deadline=NOW + timedelta(days=30))
        add(storage, source_id, "2", deadline=NOW + timedelta(days=2))
        rows = storage.list_opportunities(sort="closing")
        assert [row["external_id"] for row in rows] == ["2", "1"]

    def test_buyer_filter(self, storage, source_id) -> None:
        add(storage, source_id, "1", organization="Pakistan Telecommunication Company")
        add(storage, source_id, "2", organization="Karachi Port Trust")
        assert storage.count_opportunities(buyer="telecommunication") == 1


class TestReclassify:
    def test_reclassify_writes_sector_and_source(self, storage, source_id) -> None:
        from taxonomy import reclassify

        add(storage, source_id, "1", title="Supply of laptops and servers")
        stats = reclassify(storage)
        row = storage.conn.execute(
            "SELECT sector, sector_source FROM opportunities WHERE external_id = '1'"
        ).fetchone()
        assert row["sector"] == "IT & Telecom"
        assert row["sector_source"] == "rule"
        assert stats["updated"] == 1

    def test_reclassify_keeps_user_correction(self, storage, source_id) -> None:
        from taxonomy import reclassify

        add(storage, source_id, "1", title="Supply of laptops")
        storage.set_taxonomy(
            1, {"sector": "Health & Medical", "sector_source": "user"}
        )
        stats = reclassify(storage)
        row = storage.conn.execute(
            "SELECT sector, sector_source FROM opportunities WHERE id = 1"
        ).fetchone()
        assert row["sector"] == "Health & Medical"
        assert row["sector_source"] == "user"
        assert stats["user_kept"] == 1


class TestSectorCorrection:
    def test_correction_overrides_and_is_recorded(self, storage, source_id) -> None:
        add(storage, source_id, "1", title="Supply of laptops")
        result = storage.add_sector_correction(
            1, user_id="u1", new_sector="Health & Medical"
        )
        assert result is not None
        assert result["sector_source"] == "user"
        row = storage.conn.execute(
            "SELECT sector, sector_source FROM opportunities WHERE id = 1"
        ).fetchone()
        assert row["sector"] == "Health & Medical"
        assert row["sector_source"] == "user"
        corrections = storage.list_sector_corrections()
        assert corrections[0]["new_sector"] == "Health & Medical"
        assert corrections[0]["user_id"] == "u1"

    def test_export_writes_header_and_rows(self, storage, source_id, tmp_path) -> None:
        import csv
        import sys
        from pathlib import Path

        scripts = Path(__file__).resolve().parents[2] / "scripts"
        sys.path.insert(0, str(scripts))
        from export_sector_corrections import export_corrections

        add(storage, source_id, "1", title="Supply of laptops")
        storage.add_sector_correction(
            1, user_id="u1", new_sector="Health & Medical"
        )
        out = tmp_path / "corrections.csv"
        assert export_corrections(storage, out) == 1
        with out.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert rows[0]["new_sector"] == "Health & Medical"
        assert rows[0]["user_id"] == "u1"

    def test_export_with_no_rows_still_writes_header(
        self, storage, tmp_path
    ) -> None:
        import sys
        from pathlib import Path

        scripts = Path(__file__).resolve().parents[2] / "scripts"
        sys.path.insert(0, str(scripts))
        from export_sector_corrections import export_corrections

        out = tmp_path / "empty.csv"
        assert export_corrections(storage, out) == 0
        assert out.read_text(encoding="utf-8").startswith("opportunity_id")

    def test_unknown_opportunity_returns_none(self, storage) -> None:
        assert (
            storage.add_sector_correction(
                999, user_id="u1", new_sector="Other"
            )
            is None
        )


class TestNotificationFilters:
    def test_new_tenders_accept_the_shared_filter_clause(
        self, storage, source_id
    ) -> None:
        add(
            storage,
            source_id,
            "1",
            title="Supply of laptops",
            published_at=NOW - timedelta(days=1),
        )
        add(
            storage,
            source_id,
            "2",
            title="Supply of tyres",
            published_at=NOW - timedelta(days=1),
        )
        clause, params = storage.opportunity_filter_clause(
            source_id=None,
            deadline_before=None,
            deadline_after=None,
            exclude="tyres",
            primary_only=False,
        )
        rows = storage.list_new_tenders(
            7, filter_clause=clause, filter_params=params
        )
        assert [row["external_id"] for row in rows] == ["1"]
