"""Run listing + detail-page enrichment across every registered source.

The existing collector can enrich details, but only one adapter at a time
(``python collector/main.py --adapter NAME --enrich-details``).  This script
is the reusable "all sources" adapter: it walks
:data:`registry.SOURCE_REGISTRY`, runs each active source through the
same compliance gate and polite client, and fetches the detail page of
every listed tender by default (``enrich_limit=None``).  Sources without
their own detail parser use the shared generic detail reader.

Every per-source run goes through :func:`ops.run_source`, so robots.txt,
the identifying User-Agent, per-domain delays, compliance gating,
fetch logging and source health are unchanged.  A blocked or failing
source is reported and skipped; it never stops the remaining sources.
The source row's ``crawl_frequency`` is refreshed from the registry on
every run.

Typical local use::

    python collector/scripts/detail_crawl_all.py --db var/tenderscout-all-sources.db

Priority-only refresh::

    python collector/scripts/detail_crawl_all.py --db ... --priority-only

No production database is selected implicitly: pass ``--db`` (or set
``TENDERSCOUT_DB_PATH`` deliberately) for every run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_COLLECTOR_ROOT = _SCRIPT_DIR.parent
if str(_COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(_COLLECTOR_ROOT))

from compliance import ComplianceError  # noqa: E402
from main import ADAPTERS  # noqa: E402
from ops import run_source  # noqa: E402
from registry import SOURCE_REGISTRY  # noqa: E402
from storage import open_storage  # noqa: E402
from storage_common import utc_now_iso  # noqa: E402

#: The three sources the operator asked to refresh most often.
PRIORITY_KEYS: tuple[str, ...] = ("world_bank", "epads", "ppra_epms")

#: Detail pages on these portals are slow/flaky enough that an unbounded
#: pass can overrun the 5-hour cadence. Listing data is still stored for
#: every tender; only the optional detail enrichment is capped.
DETAIL_LIMITS: dict[str, int] = {
    "pakrail": 50,
    "pia": 5,
    "gb_ppra": 100,
    "punjab_eproc": 50,
}

#: Only one detail crawl may run at a time. A lock older than this is
#: treated as stale after a crash.
DEFAULT_LOCK_PATH = Path("var/detail-crawl-all.lock")
STALE_LOCK_SECONDS = 6 * 60 * 60


def _acquire_lock(path: Path) -> Path:
    """Create an exclusive lock file, replacing a stale one after a crash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age = time.time() - path.stat().st_mtime
        except FileNotFoundError:
            return _acquire_lock(path)
        if age < STALE_LOCK_SECONDS:
            raise RuntimeError(
                f"another detail crawl is already running (lock: {path})"
            ) from None
        path.unlink()
        return _acquire_lock(path)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    os.close(fd)
    return path


def _release_lock(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def selected_keys(
    *, sources: str | None = None, priority_only: bool = False
) -> list[str]:
    """Return registry keys to crawl, in registry order."""
    if priority_only:
        return [key for key in PRIORITY_KEYS if key in SOURCE_REGISTRY]
    if sources:
        requested = {part.strip() for part in sources.split(",") if part.strip()}
        unknown = sorted(requested - set(SOURCE_REGISTRY))
        if unknown:
            raise ValueError(f"unknown source key(s): {', '.join(unknown)}")
        return [key for key in SOURCE_REGISTRY if key in requested]
    # Refresh the operator's priority portals first within each 5-hour run.
    ordered = [key for key in PRIORITY_KEYS if key in SOURCE_REGISTRY]
    ordered.extend(key for key in SOURCE_REGISTRY if key not in ordered)
    return ordered


def crawl_all(
    db_path: str,
    *,
    sources: str | None = None,
    priority_only: bool = False,
    enrich_limit: int | None = None,
    generic_detail: bool = True,
    offline: bool = False,
) -> dict[str, Any]:
    """Crawl every selected source with full detail-page enrichment.

    Returns a JSON-serialisable report with one entry per source.  The
    ``ok`` entries carry the standard adapter counters (``found``,
    ``created``, ``updated``, ``enriched``, ``detail_failures``, ``failed``).
    ``blocked`` means the compliance gate refused the source; ``error``
    means an unexpected source-level failure.  Both are isolated.
    """
    if enrich_limit is not None and enrich_limit < 0:
        raise ValueError("enrich_limit must be greater than or equal to zero")

    storage = open_storage(db_path)
    report: dict[str, Any] = {
        "started_at": utc_now_iso(),
        "db_path": db_path,
        "enrich_details": True,
        "generic_detail": generic_detail,
        "enrich_limit": enrich_limit,
        "sources": {},
    }
    try:
        for key in selected_keys(sources=sources, priority_only=priority_only):
            spec = SOURCE_REGISTRY[key]
            if not spec.active:
                report["sources"][key] = {
                    "status": "skipped",
                    "reason": "source is inactive in the registry",
                }
                continue
            if spec.requires_authentication:
                report["sources"][key] = {
                    "status": "skipped",
                    "reason": "source requires authentication",
                }
                continue
            adapter_cls = ADAPTERS.get(key)
            if adapter_cls is None:
                report["sources"][key] = {
                    "status": "error",
                    "reason": "no adapter registered for this source key",
                }
                continue

            adapter = adapter_cls(offline=offline)
            applied_limit = DETAIL_LIMITS.get(key, enrich_limit)
            try:
                outcome = run_source(
                    storage,
                    adapter,
                    key,
                    enrich_details=True,
                    enrich_limit=applied_limit,
                    generic_detail=generic_detail,
                    registry_spec=spec,
                )
            except Exception as exc:  # noqa: BLE001 - isolate every source
                status = "blocked" if isinstance(exc, ComplianceError) else "error"
                report["sources"][key] = {
                    "status": status,
                    "reason": str(exc) or repr(exc),
                }
                continue

            result = outcome["result"]
            entry = asdict(result)
            entry["status"] = "ok"
            entry["source_name"] = adapter.source_name
            entry["crawl_frequency"] = spec.crawl_frequency
            entry["enrich_limit_applied"] = applied_limit
            errors = entry.pop("errors", [])
            entry["error_count"] = len(errors)
            if errors:
                entry["sample_errors"] = errors[:5]
            report["sources"][key] = entry
    finally:
        storage.close()

    report["finished_at"] = utc_now_iso()
    return report


def print_report(report: dict[str, Any]) -> None:
    """Print a compact human-readable summary."""
    print(f"Detail crawl: {report['started_at']} -> {report['finished_at']}")
    print(f"Database:     {report['db_path']}")
    print(
        "Options:      enrich_details=True, "
        f"generic_detail={report['generic_detail']}, "
        f"enrich_limit={report['enrich_limit']}"
    )
    totals = {
        key: 0
        for key in (
            "found",
            "created",
            "updated",
            "enriched",
            "detail_failures",
            "failed",
        )
    }
    for key, entry in report["sources"].items():
        status = entry.get("status")
        if status == "ok":
            for name in totals:
                totals[name] += int(entry.get(name) or 0)
            print(
                f"  {key:<20} ok  found={entry['found']:<5} "
                f"enriched={entry.get('enriched', 0):<5} "
                f"detail_failures={entry.get('detail_failures', 0):<4} "
                f"failed={entry['failed']}"
            )
        else:
            reason = str(entry.get("reason") or "")[:120]
            print(f"  {key:<20} {status}  {reason}")
    summary = "  ".join(f"{name}={value}" for name, value in totals.items())
    print(f"Totals:       {summary}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=os.environ.get("TENDERSCOUT_DB_PATH", "var/tenderscout.db"),
        help="SQLite database path (default: $TENDERSCOUT_DB_PATH or var/tenderscout.db)",
    )
    parser.add_argument(
        "--sources",
        default=None,
        help="comma-separated registry keys; default: every active source",
    )
    parser.add_argument(
        "--priority-only",
        action="store_true",
        help="only world_bank, epads and ppra_epms",
    )
    parser.add_argument(
        "--enrich-limit",
        type=int,
        default=None,
        help="cap detail pages per source (default: no cap, fetch every listing)",
    )
    parser.add_argument(
        "--no-generic-detail",
        action="store_true",
        help="disable the generic detail reader for adapters without a parser",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="run against collector/fixtures instead of the network",
    )
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    lock_path = Path(
        os.environ.get("TENDERSCOUT_DETAIL_CRAWL_LOCK", str(DEFAULT_LOCK_PATH))
    )
    try:
        lock = _acquire_lock(lock_path)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        report = crawl_all(
            args.db,
            sources=args.sources,
            priority_only=args.priority_only,
            enrich_limit=args.enrich_limit,
            generic_detail=not args.no_generic_detail,
            offline=args.offline,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        _release_lock(lock)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    failed = sum(
        1
        for entry in report["sources"].values()
        if entry.get("status") in {"error", "blocked"}
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
