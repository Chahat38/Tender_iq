"""The source_url repair command changes only document-pointing rows."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import repair_source_urls  # noqa: E402
from models import NormalizedOpportunity  # noqa: E402
from storage import Storage  # noqa: E402

AJK_PAGE = "https://www.ajkppra.gov.pk/advertisements.php"
PDF = "https://www.ajkppra.gov.pk/uploadfiles/tenderdocuments/1 - Tender.pdf"


def make_storage(tmp_path) -> Storage:
    return Storage(tmp_path / "repair.db")


def add_ajk_row(storage: Storage, external_id: str, source_url: str) -> None:
    source_id = storage.get_or_create_source("AJK PPRA", "AjkPpraAdapter")
    storage.upsert_opportunity(
        NormalizedOpportunity(
            external_id=external_id,
            title="Tender for electricity work",
            source_url=source_url,
            source_name="AJK PPRA",
            document_urls=[PDF],
        ),
        source_id,
    )


def url_of(storage: Storage, external_id: str) -> str:
    row = storage.conn.execute(
        "SELECT source_url FROM opportunities WHERE external_id = ?", (external_id,)
    ).fetchone()
    return str(row["source_url"])


def test_dry_run_reports_and_changes_nothing(tmp_path, capsys) -> None:
    storage = make_storage(tmp_path)
    try:
        add_ajk_row(storage, "A1", PDF)
        assert repair_source_urls.main(["--db", str(tmp_path / "repair.db")]) == 0
        assert "would change" in capsys.readouterr().out
        assert url_of(storage, "A1") == PDF
    finally:
        storage.close()


def test_apply_points_the_row_at_the_tender_page(tmp_path) -> None:
    storage = make_storage(tmp_path)
    try:
        add_ajk_row(storage, "A1", PDF)
        assert repair_source_urls.main(
            ["--db", str(tmp_path / "repair.db"), "--apply"]
        ) == 0
        assert url_of(storage, "A1") == AJK_PAGE
        # The document row and the rest of the record are untouched.
        documents = storage.get_documents(
            int(storage.conn.execute("SELECT id FROM opportunities").fetchone()["id"])
        )
        assert [row["url"] for row in documents] == [PDF]
    finally:
        storage.close()


def test_a_page_url_is_left_alone(tmp_path) -> None:
    storage = make_storage(tmp_path)
    try:
        add_ajk_row(storage, "A2", AJK_PAGE)
        conn = sqlite3.connect(tmp_path / "repair.db")
        try:
            assert repair_source_urls.find_rows(conn) == []
        finally:
            conn.close()
    finally:
        storage.close()
