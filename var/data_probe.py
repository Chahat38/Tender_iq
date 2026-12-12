"""Probe live-row coverage in a TenderScout SQLite db (throwaway helper)."""

import sqlite3
import sys
from datetime import datetime, timezone

for path in sys.argv[1:]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    live = conn.execute(
        "SELECT COUNT(*) AS n FROM opportunities WHERE is_primary = 1 "
        "AND (deadline IS NULL OR deadline >= ?)",
        (now,),
    ).fetchone()["n"]
    total = conn.execute("SELECT COUNT(*) AS n FROM opportunities").fetchone()["n"]
    print(f"\n== {path}: total={total} live={live} (now={now})")
    for column in (
        "province",
        "location",
        "sector",
        "category",
        "department",
        "procurement_type",
    ):
        rows = conn.execute(
            f"SELECT {column} AS v, COUNT(*) AS n FROM opportunities "
            f"WHERE is_primary = 1 AND (deadline IS NULL OR deadline >= ?) "
            f"AND {column} IS NOT NULL AND {column} <> '' "
            f"GROUP BY lower({column}) ORDER BY n DESC LIMIT 6",
            (now,),
        ).fetchall()
        print(f"  {column}: " + ", ".join(f"{r['v']}({r['n']})" for r in rows))
    conn.close()
