"""Run the Stage 2 background worker against the lifecycle queue.

Usage (from the repository root)::

    # One batch against SQLite (local development)
    python scripts/run_worker.py --db var/worker.db --once --limit 20

    # Continuous against Supabase/Postgres (long-running process, NOT Vercel)
    DATABASE_URL=postgres://... python scripts/run_worker.py

The worker uses the existing on-demand pipeline for each tender. Document
bodies stay in memory and are never written to ``var/documents``. All
fetches go through PoliteClient (robots.txt, identifying User-Agent,
per-domain delay, exponential backoff). ``CONTACT_EMAIL`` must be set.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "collector"))

from processing_worker import (  # noqa: E402
    DEFAULT_DELAY_SECONDS,
    DEFAULT_MAX_WORKERS,
    DEFAULT_POLL_SECONDS,
    DEFAULT_STALE_SECONDS,
    DomainClients,
    WorkerSettings,
    run_batch,
    run_forever,
)
from storage import open_storage  # noqa: E402

log = logging.getLogger("tenderscout.worker-cli")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=os.environ.get("TENDERSCOUT_DB_PATH", "var/worker.db"),
        help="SQLite path (ignored when DATABASE_URL is set)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="process the current queue once, then exit",
    )
    parser.add_argument("--limit", type=int, default=0, help="max tenders (0 = all)")
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY_SECONDS,
        help=f"seconds between requests per domain (default {DEFAULT_DELAY_SECONDS})",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help=f"concurrent tenders, 8-15 (default {DEFAULT_MAX_WORKERS})",
    )
    parser.add_argument("--source", action="append", help="source name filter (repeatable)")
    parser.add_argument(
        "--stale-seconds",
        type=int,
        default=DEFAULT_STALE_SECONDS,
        help="reclaim a scraping claim older than this",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help="queue poll interval in continuous mode",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if os.environ.get("DATABASE_URL"):
        log.info("using Postgres via DATABASE_URL")
    else:
        log.info("using SQLite at %s", args.db)

    settings = WorkerSettings(
        delay_seconds=max(1.0, args.delay),
        max_workers=max(8, min(15, args.workers)),
        stale_seconds=args.stale_seconds,
        poll_seconds=max(1.0, args.poll),
        max_tenders=max(0, args.limit),
        sources=tuple(args.source or ()),
    )
    clients = DomainClients(settings)

    def factory():
        storage = open_storage(args.db)
        return storage

    if args.once:
        report = run_batch(factory, settings=settings, clients=clients)
        print(report.as_dict())
        if report.errors:
            for error in report.errors[:5]:
                print(f"error: {error}", file=sys.stderr)
        return 1 if report.failed and not report.claimed else 0

    stopping = False

    def handle_stop(signum, frame):  # noqa: ARG001 - signal signature
        nonlocal stopping
        stopping = True
        log.info("shutdown requested; finishing the current batch")

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)
    reports = run_forever(factory, settings=settings, stop=lambda: stopping)
    print(f"stopped after {len(reports)} batches")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
