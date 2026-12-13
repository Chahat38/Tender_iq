"""Point rows at their tender page when ``source_url`` is a document file.

Two adapters used to store the notice PDF itself as ``source_url`` (AJ&K
PPRA always, NDMA for every card). The collector now stores the listing
page there and keeps the PDF in ``opportunity_documents``, but
``upsert_opportunity`` never overwrites an existing ``source_url``, so rows
collected before the fix keep the old value.

This command repairs those rows. It changes one column and touches nothing
else. Dry-run is the default; pass ``--apply`` to write.

Usage::

    python scripts/repair_source_urls.py --db var/tenderscout.db
    python scripts/repair_source_urls.py --db var/tenderscout.db --apply
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "collector"))

from adapters.ajk_ppra import (  # noqa: E402
    BASE_URL as AJK_BASE,
    LISTING_PATH as AJK_PATH,
    SOURCE_NAME as AJK_NAME,
)
from adapters.detail_generic import looks_like_document  # noqa: E402
from adapters.ndma import (  # noqa: E402
    BASE_URL as NDMA_BASE,
    LISTING_PATH as NDMA_PATH,
    SOURCE_NAME as NDMA_NAME,
)

#: source name -> the page a user should open for that source's tenders.
PAGE_BY_SOURCE = {
    AJK_NAME: f"{AJK_BASE}{AJK_PATH}",
    NDMA_NAME: f"{NDMA_BASE}{NDMA_PATH}",
}


def find_rows(conn: sqlite3.Connection) -> list[tuple[int, str, str, str]]:
    """Return ``(id, source_name, old_url, new_url)`` for rows to repair."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT o.id, s.name AS source_name, o.source_url "
        "FROM opportunities o JOIN sources s ON s.id = o.source_id "
        "WHERE o.source_url IS NOT NULL AND o.source_url != ''"
    ).fetchall()
    planned = []
    for row in rows:
        page = PAGE_BY_SOURCE.get(str(row["source_name"]))
        old_url = str(row["source_url"])
        if page is None or not looks_like_document(old_url):
            continue
        if old_url == page:
            continue
        planned.append((int(row["id"]), str(row["source_name"]), old_url, page))
    return planned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="var/tenderscout.db")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the changes (default: print them only)",
    )
    args = parser.parse_args(argv)

    conn = sqlite3.connect(args.db)
    try:
        planned = find_rows(conn)
        for opportunity_id, source_name, old_url, new_url in planned:
            print(f"{source_name}: opportunity {opportunity_id}\n  from {old_url}\n  to   {new_url}")
        if not planned:
            print("Nothing to repair: no source_url points at a document.")
            return 0
        if not args.apply:
            print(f"\nDry run: {len(planned)} row(s) would change. Pass --apply to write.")
            return 0
        conn.executemany(
            "UPDATE opportunities SET source_url = ? WHERE id = ?",
            [(new_url, opportunity_id) for opportunity_id, _, _, new_url in planned],
        )
        conn.commit()
        print(f"\nUpdated {len(planned)} row(s).")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
