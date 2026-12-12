"""Crawl detail pages for every source that supports them.

Usage::

    python scripts/crawl_details.py --enrich-limit 300
    python scripts/crawl_details.py --adapter ppra_epms --download
    python scripts/crawl_details.py --adapter pakrail --adapter epads

Only adapters with a detail-page parser are crawled. The script prints
one line per source: listing-only sources are named and skipped, so a
silent miss cannot look like success. With ``--download`` the queued
documents of each crawled source are fetched too.

This command writes to the local database and downloads files. Run it
when the source sites answer.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "collector"))

from documents import download_documents  # noqa: E402
from main import ADAPTERS  # noqa: E402
from storage import Storage  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="var/tenderscout.db")
    parser.add_argument(
        "--adapter",
        action="append",
        choices=sorted(ADAPTERS),
        help="crawl only this adapter (repeatable); default: all",
    )
    parser.add_argument(
        "--enrich-limit",
        type=int,
        default=300,
        help="detail pages per source (0 = every listing)",
    )
    parser.add_argument(
        "--generic-detail",
        action="store_true",
        help="also crawl listing-only adapters, reading each listing's own "
        "URL for a description and document links (opt-in)",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="also download queued documents for each crawled source",
    )
    parser.add_argument(
        "--docs-limit",
        type=int,
        default=0,
        help="documents to download per source (0 = all queued)",
    )
    args = parser.parse_args(argv)

    keys = args.adapter or sorted(ADAPTERS)
    storage = Storage(args.db)
    crawled = 0
    try:
        for key in keys:
            adapter = ADAPTERS[key](offline=False)
            generic = args.generic_detail and not adapter.supports_detail_enrichment()
            if not adapter.supports_detail_enrichment() and not generic:
                print(
                    f"{adapter.source_name}: listing only, detail skipped "
                    "(pass --generic-detail to read each listing's URL)"
                )
                continue
            print(f"{adapter.source_name}: crawling detail pages...", flush=True)
            limit = args.enrich_limit or None
            options = {"generic_detail": True} if generic else {}
            result = adapter.run(
                storage,
                enrich_details=True,
                enrich_limit=limit,
                **options,
            )
            crawled += 1
            print(
                f"  found {result.found}, created {result.created}, "
                f"updated {result.updated}, enriched {result.enriched}, "
                f"detail failures {result.detail_failures}, "
                f"failed {result.failed}"
            )
            for error in result.errors[:3]:
                print(f"  error: {error}")
            if args.download:
                report = download_documents(
                    storage,
                    limit=args.docs_limit,
                    source_name=adapter.source_name,
                )
                print(
                    f"  documents: downloaded {report['downloaded']}, "
                    f"extracted {report['extracted']}, "
                    f"failed {report['failed']}"
                )
    finally:
        storage.close()
    if crawled == 0:
        print("No selected source supports detail crawling.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
