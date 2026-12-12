"""Export user industry corrections as labelled data for classifier tuning.

Usage::

    python scripts/export_sector_corrections.py --out corrections.csv
    python scripts/export_sector_corrections.py --db var/tenderscout.db \
        --out corrections.csv

Writes one row per correction with ``opportunity_id``, ``user_id``,
``old_sector``, ``new_sector`` and ``created_at``. The CSV header is
always written, even when there are no corrections yet. No tender text is
copied, so the file is safe to share.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "collector"))

from storage import Storage  # noqa: E402

FIELDS = (
    "opportunity_id",
    "user_id",
    "old_sector",
    "new_sector",
    "created_at",
)


def export_corrections(storage: Storage, out_path: str | Path) -> int:
    """Write every correction to ``out_path``; return the row count."""
    rows = storage.list_sector_corrections(limit=1_000_000)
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field) for field in FIELDS})
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="var/tenderscout.db")
    parser.add_argument("--out", default="sector-corrections.csv")
    args = parser.parse_args(argv)
    storage = Storage(args.db)
    try:
        count = export_corrections(storage, args.out)
    finally:
        storage.close()
    print(f"Exported {count} correction(s) to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
