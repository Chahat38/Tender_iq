"""Show document coverage for every source in the local database.

Usage::

    python scripts/report_documents.py
    python scripts/report_documents.py --db var/tenderscout.db

This answers "why does this tender have no PDF?": it separates tenders
with no document link (the portal published none) from links that were
found but never downloaded, and from downloads that failed.

The command is read-only.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from collections import Counter
from pathlib import Path

DEFAULT_DB = "var/tenderscout.db"

QUERY = """
SELECT
    s.name AS source,
    COUNT(DISTINCT o.id) AS tenders,
    COUNT(DISTINCT d.opportunity_id) AS with_links,
    COUNT(d.id) AS links,
    SUM(CASE WHEN d.storage_path IS NOT NULL THEN 1 ELSE 0 END) AS stored,
    SUM(CASE WHEN d.id IS NOT NULL AND d.fetched_at IS NOT NULL
        AND d.storage_path IS NULL THEN 1 ELSE 0 END) AS failed,
    SUM(CASE WHEN d.id IS NOT NULL AND d.fetched_at IS NULL
        AND d.storage_path IS NULL THEN 1 ELSE 0 END) AS pending
FROM opportunities o
JOIN sources s ON s.id = o.source_id
LEFT JOIN opportunity_documents d ON d.opportunity_id = o.id
GROUP BY s.id
ORDER BY tenders DESC
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument(
        "--docs-dir",
        default=os.environ.get("TENDERSCOUT_DOCUMENTS_DIR")
        or "var/documents",
        help="where stored documents live",
    )
    args = parser.parse_args(argv)
    path = Path(args.db)
    if not path.exists():
        print(f"Database not found: {path}")
        return 2
    documents_root = Path(args.docs_dir)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(QUERY).fetchall()
        stored_paths = conn.execute(
            "SELECT s.name AS source, d.storage_path "
            "FROM opportunity_documents d "
            "JOIN opportunities o ON o.id = d.opportunity_id "
            "JOIN sources s ON s.id = o.source_id "
            "WHERE d.storage_path IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()
    missing: Counter[str] = Counter()
    for row in stored_paths:
        if not (documents_root / row["storage_path"]).is_file():
            missing[row["source"]] += 1

    header = (
        f"{'source':<30}{'tenders':>9}{'have PDF link':>15}"
        f"{'links':>7}{'stored':>8}{'missing':>9}"
        f"{'failed':>8}{'pending':>9}"
    )
    print(header)
    print("-" * len(header))
    totals = [0, 0, 0, 0, 0, 0, 0]
    for row in rows:
        values = [
            row["tenders"] or 0,
            row["with_links"] or 0,
            row["links"] or 0,
            row["stored"] or 0,
            missing[row["source"]],
            row["failed"] or 0,
            row["pending"] or 0,
        ]
        totals = [a + b for a, b in zip(totals, values, strict=True)]
        print(
            f"{row['source']:<30}{values[0]:>9}{values[1]:>15}"
            f"{values[2]:>7}{values[3]:>8}{values[4]:>9}"
            f"{values[5]:>8}{values[6]:>9}"
        )
    print("-" * len(header))
    print(
        f"{'TOTAL':<30}{totals[0]:>9}{totals[1]:>15}"
        f"{totals[2]:>7}{totals[3]:>8}{totals[4]:>9}"
        f"{totals[5]:>8}{totals[6]:>9}"
    )
    print()
    print("A tender with no link means the portal published no document.")
    print("Pending links: run --documents to download them.")
    print("Failed links: the host refused or timed out; --retry-failed retries.")
    print("Missing: the database has a storage path, but the file is gone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
