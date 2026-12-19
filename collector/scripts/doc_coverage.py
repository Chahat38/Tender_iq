"""Report document coverage per source.

For each source in the database, print:
  * total opportunities,
  * opportunities with at least one stored document link,
  * opportunities whose only document links are captcha or login gated.

Usage (from the repository root)::

    python collector/scripts/doc_coverage.py
    python collector/scripts/doc_coverage.py --db collector/tenderscout.db
    python collector/scripts/doc_coverage.py --json

When ``DATABASE_URL`` is set (or ``--dsn`` is passed), Postgres is read
instead of SQLite. The script only reads; it changes nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_COLLECTOR_DIR = Path(__file__).resolve().parents[1]
if str(_COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(_COLLECTOR_DIR))

from storage import Storage  # noqa: E402
from storage_postgres import PostgresStorage  # noqa: E402


def coverage_report(storage: Any) -> list[dict[str, Any]]:
    """Coverage numbers for every source row (backend agnostic)."""
    rows = storage.list_sources()
    report: list[dict[str, Any]] = []
    for source in rows:
        source_id = int(source["id"])
        opportunities = storage.list_opportunities(
            limit=500, offset=0, source_id=source_id, include_duplicates=True
        )
        # list_opportunities caps at 200/500; count through the API total
        # and read per-tender documents from the database directly.
        total_method = getattr(storage, "count_opportunities", None)
        total = (
            int(total_method(source_id=source_id, primary_only=False))
            if callable(total_method)
            else len(opportunities)
        )
        doc_rows = _document_rows(storage, source_id)
        with_docs = len({row["opportunity_id"] for row in doc_rows})
        gated_ids = {
            row["opportunity_id"]
            for row in doc_rows
            if (row.get("access_status") or "") in ("captcha_gated", "login_required")
        }
        with_any = {
            row["opportunity_id"] for row in doc_rows
        }
        gated_only = gated_ids - {
            row["opportunity_id"]
            for row in doc_rows
            if (row.get("access_status") or "") not in ("captcha_gated", "login_required")
        }
        report.append(
            {
                "source_id": source_id,
                "source": source.get("name"),
                "total_tenders": total,
                "with_document_links": with_docs,
                "gated_only": len(gated_only),
                "captcha_or_login_links": len(gated_ids & with_any),
                "coverage_percent": (
                    round(100.0 * with_docs / total, 1) if total else 0.0
                ),
            }
        )
    return report


def _document_rows(storage: Any, source_id: int) -> list[dict[str, Any]]:
    """All document rows for one source (SQLite or Postgres)."""
    if isinstance(storage, Storage):
        rows = storage.conn.execute(
            "SELECT d.opportunity_id, d.access_status "
            "FROM opportunity_documents d "
            "JOIN opportunities o ON o.id = d.opportunity_id "
            "WHERE o.source_id = ?",
            (source_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    with storage.conn.cursor() as cur:
        cur.execute(
            "SELECT d.opportunity_id, d.access_status "
            "FROM opportunity_documents d "
            "JOIN opportunities o ON o.id = d.opportunity_id "
            "WHERE o.source_id = %s",
            (source_id,),
        )
        rows = cur.fetchall()
    return [dict(row) for row in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=None, help="SQLite database path")
    parser.add_argument("--dsn", default=None, help="Postgres DSN (or DATABASE_URL)")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    args = parser.parse_args(argv)

    dsn = args.dsn or os.environ.get("DATABASE_URL")
    if dsn:
        storage: Any = PostgresStorage(dsn)
    else:
        storage = Storage(
            args.db
            or os.environ.get("TENDERSCOUT_DB_PATH")
            or str(_COLLECTOR_DIR / "tenderscout.db")
        )
    try:
        report = coverage_report(storage)
    finally:
        storage.close()
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    header = (
        f"{'source':28} {'total':>7} {'docs':>7} {'docs%':>7} "
        f"{'gated only':>11}"
    )
    print(header)
    print("-" * len(header))
    for row in report:
        print(
            f"{str(row['source'])[:28]:28} {row['total_tenders']:>7} "
            f"{row['with_document_links']:>7} {row['coverage_percent']:>6}% "
            f"{row['gated_only']:>11}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
