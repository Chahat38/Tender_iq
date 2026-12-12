"""Run source adapters through the optional Crawlee scheduler.

Usage::

    python scripts/crawl_with_crawlee.py --dry-run
    python scripts/crawl_with_crawlee.py --adapter ppra_epms
    python scripts/crawl_with_crawlee.py --offline --adapter ppra_epms
    python scripts/crawl_with_crawlee.py --resume-queue

This is an **opt-in experiment**. The default collector entry point
(``collector/main.py``) and the daily workflow are unchanged. Crawlee
schedules the existing adapters; it never fetches a tender URL itself,
so every request still goes through ``PoliteClient`` (robots.txt,
delay, retries). Concurrency is pinned to 1.

Crawlee's queue and run state live under ``var/crawlee/`` (ignored by
git). By default each run purges that queue so every selected source is
re-checked; pass ``--resume-queue`` to keep unprocessed requests from an
interrupted run.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
import threading
from datetime import timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR.parent / "collector"))

from crawl.runner import (  # noqa: E402
    DEFAULT_HANDLER_TIMEOUT,
    DEFAULT_STORAGE_DIR,
    crawl,
)
from crawl.stages import (  # noqa: E402
    PostCrawlStages,
    PostSourceStages,
    build_manifest,
)
from main import ADAPTERS  # noqa: E402


def _default_db_path() -> str:
    """Match ``collector/main.py``: honour ``TENDERSCOUT_DB_PATH``.

    The literal fallback is the same file the sequential collector uses,
    so a Crawlee run without ``--db`` writes the database the rest of the
    project reads instead of a separate copy.
    """
    return os.environ.get("TENDERSCOUT_DB_PATH") or "collector/tenderscout.db"


#: Exit code for a run stopped by the operator (the shell convention).
_EXIT_INTERRUPTED = 130


@contextlib.contextmanager
def _sigint_watcher(stop: threading.Event):
    """Turn SIGINT into the crawl stop event.

    This only works while the crawl runs in a worker thread. asyncio
    takes over ``signal.set_wakeup_fd`` when its loop owns SIGINT
    (``add_signal_handler`` on POSIX, the proactor loop on Windows), and
    ``BasicCrawler.run`` replaces the Python handler with one that swallows
    the cancel. Both only do that in the **main** thread, so the main
    thread keeps this handler and the crawl thread never competes with it.

    The first Ctrl+C sets ``stop`` and the active source ends through the
    normal termination path. A second Ctrl+C raises ``KeyboardInterrupt``
    so the operator can always force an exit. The previous handler is
    restored on every exit, including exceptions.
    """
    presses = [0]

    def _on_sigint(signum, frame):  # noqa: ANN001 - signal handler
        presses[0] += 1
        stop.set()
        if presses[0] > 1:
            raise KeyboardInterrupt

    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, _on_sigint)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError("must be greater than or equal to zero")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=_default_db_path(),
        help=(
            "SQLite database path "
            "(default: $TENDERSCOUT_DB_PATH or collector/tenderscout.db)"
        ),
    )
    parser.add_argument(
        "--adapter",
        action="append",
        choices=sorted(ADAPTERS),
        help="schedule only this adapter (repeatable); default: all",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="read adapter fixtures instead of the network",
    )
    parser.add_argument(
        "--enrich-details",
        action="store_true",
        help="fetch detail pages inside each adapter run",
    )
    parser.add_argument(
        "--enrich-limit",
        type=_non_negative_int,
        default=None,
        help="detail pages per source (default: adapter limit)",
    )
    parser.add_argument(
        "--generic-detail",
        action="store_true",
        help="for adapters without a detail parser: read each listing's "
        "own URL for a description and document links (opt-in)",
    )
    parser.add_argument(
        "--storage-dir",
        default=DEFAULT_STORAGE_DIR,
        help=f"Crawlee queue/state directory (default: {DEFAULT_STORAGE_DIR})",
    )
    parser.add_argument(
        "--resume-queue",
        action="store_true",
        help=(
            "keep unprocessed requests from a previous interrupted run "
            "(rejected with post-processing stages)"
        ),
    )
    parser.add_argument(
        "--post-processing",
        action="store_true",
        help=(
            "run the production per-source stages after each source: "
            "dedup, AI analysis and alerts"
        ),
    )
    parser.add_argument(
        "--prune-expired",
        action="store_true",
        help="prune expired opportunities after each source",
    )
    parser.add_argument(
        "--backfill-taxonomy",
        action="store_true",
        help="backfill browse taxonomy once after the queue",
    )
    parser.add_argument(
        "--final-prune",
        action="store_true",
        help="final prune + index rebuild once after the queue",
    )
    parser.add_argument(
        "--documents",
        action="store_true",
        help="download queued tender documents once after the queue",
    )
    parser.add_argument(
        "--docs-limit",
        type=_non_negative_int,
        default=None,
        help="maximum documents to fetch (default: 0 = every queued one)",
    )
    parser.add_argument(
        "--docs-dir",
        default=os.environ.get("TENDERSCOUT_DOCUMENTS_DIR"),
        help="where documents live (default: $TENDERSCOUT_DOCUMENTS_DIR or var/documents)",
    )
    parser.add_argument("--docs-source", default=None)
    parser.add_argument(
        "--docs-retry-failed",
        action="store_true",
        help="re-queue documents whose previous fetch failed",
    )
    parser.add_argument(
        "--docs-ocr",
        action="store_true",
        help="OCR pages without a text layer (optional dependencies)",
    )
    parser.add_argument(
        "--production-lifecycle",
        action="store_true",
        help=(
            "run the complete daily-workflow lifecycle: per-source "
            "dedup/AI/alerts/prune, then taxonomy, final prune and "
            "documents (limit 100 unless --docs-limit is given); also "
            "enables detail enrichment with the workflow's limit of 25"
        ),
    )
    parser.add_argument(
        "--handler-timeout-minutes",
        type=_positive_int,
        default=int(DEFAULT_HANDLER_TIMEOUT.total_seconds() // 60),
        help="per-source wall-clock limit (default: 150 minutes)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the planned requests and exit; no crawler, no network",
    )
    args = parser.parse_args(argv)

    full = args.production_lifecycle
    enrich_details = args.enrich_details or full
    enrich_limit = (
        args.enrich_limit
        if args.enrich_limit is not None
        else (25 if full else None)
    )
    post_source = PostSourceStages(
        dedup=full or args.post_processing,
        ai=full or args.post_processing,
        alerts=full or args.post_processing,
        prune_expired=full or args.prune_expired,
    )
    documents = full or args.documents
    docs_limit = (
        args.docs_limit
        if args.docs_limit is not None
        else (100 if documents else 0)
    )
    post_crawl_stages = PostCrawlStages(
        backfill_taxonomy=full or args.backfill_taxonomy,
        final_prune=full or args.final_prune,
        documents=documents,
        docs_limit=docs_limit,
        docs_dir=args.docs_dir,
        docs_source=args.docs_source,
        docs_retry_failed=args.docs_retry_failed,
        docs_ocr=args.docs_ocr,
    )
    if args.resume_queue and (
        post_source.any_enabled() or post_crawl_stages.any_enabled()
    ):
        parser.error(
            "--resume-queue cannot be combined with post-processing stages: "
            "dedup/AI/alerts/prune need a complete, ordered queue"
        )
    if os.environ.get("DATABASE_URL") and (
        post_source.prune_expired or post_crawl_stages.final_prune
    ):
        parser.error(
            "--prune-expired/--final-prune require the SQLite backend, but "
            "DATABASE_URL is set (Postgres has no prune_expired support); "
            "unset DATABASE_URL or omit those stages"
        )

    manifest = build_manifest(
        post_source,
        post_crawl_stages,
        enrich_details=enrich_details,
        enrich_limit=enrich_limit,
        generic_detail=args.generic_detail,
        offline=args.offline,
    )
    _print_manifest(manifest)

    keys = args.adapter or sorted(ADAPTERS)
    stop = threading.Event()
    outcome: dict[str, object] = {}

    def _run_crawl() -> None:
        try:
            outcome["report"] = asyncio.run(
                crawl(
                    keys,
                    adapters=ADAPTERS,
                    db_path=args.db,
                    offline=args.offline,
                    enrich_details=enrich_details,
                    enrich_limit=enrich_limit,
                    generic_detail=args.generic_detail,
                    storage_dir=args.storage_dir,
                    resume_queue=args.resume_queue,
                    handler_timeout=timedelta(minutes=args.handler_timeout_minutes),
                    post_source=post_source,
                    post_crawl=post_crawl_stages,
                    dry_run=args.dry_run,
                    stop=stop,
                )
            )
        except BaseException as exc:  # noqa: BLE001 - re-raised in the main thread
            outcome["error"] = exc

    with _sigint_watcher(stop):
        thread = threading.Thread(
            target=_run_crawl, name="tenderscout-crawl", daemon=True
        )
        thread.start()
        try:
            while thread.is_alive():
                thread.join(0.2)
        except KeyboardInterrupt:
            # Second Ctrl+C: stop waiting and let the worker clean up.
            stop.set()
            print(
                "Crawlee: interrupted (Ctrl+C) - stopping the worker; "
                "post-crawl stages were not run."
            )
            thread.join(10)
            return _EXIT_INTERRUPTED

    error = outcome.get("error")
    if isinstance(error, KeyboardInterrupt):
        print(
            "Crawlee: interrupted (Ctrl+C) - worker stopped; "
            "post-crawl stages were not run."
        )
        return _EXIT_INTERRUPTED
    if isinstance(error, BaseException):
        raise error
    report = outcome["report"]

    if args.dry_run:
        print(f"Planned {report['requests']} request(s):")
        for planned in report.get("planned", []):
            print(
                f"  {planned['adapter']}: {planned['url']} "
                f"(unique_key={planned['unique_key']})"
            )
        return 0

    mode = "offline" if args.offline else "online"
    print(f"Crawlee: {report['requests']} source(s), {mode}, concurrency 1")
    unfinished = report.get("unfinished") or []
    if unfinished:
        print(
            "Crawlee: the queue finished without running "
            f"{len(unfinished)} planned source(s): {', '.join(unfinished)}"
        )
    for summary in report["summaries"]:
        status = summary.get("status")
        if status in _FAILED_STATUSES:
            errors = "; ".join(summary.get("errors", [])[:3])
            print(f"  {summary['adapter']}: {status} - {errors}")
            if summary.get("exitcode") is not None:
                print(f"    worker exit code: {summary['exitcode']}")
            _print_warnings(summary)
            _print_post_stages(summary.get("post"))
            continue
        print(
            f"  {summary['adapter']}: {status}, found {summary['found']}, "
            f"created {summary['created']}, updated {summary['updated']}, "
            f"unchanged {summary['unchanged']}, failed {summary['failed']}"
            + (
                f", enriched {summary['enriched']}, "
                f"detail failures {summary['detail_failures']}"
                if enrich_details
                else ""
            )
        )
        if summary.get("alert"):
            print(f"    operational alert written for {summary['adapter']}")
        _print_warnings(summary)
        _print_post_stages(summary.get("post"))

    post_crawl = report.get("post_crawl")
    if post_crawl:
        _print_post_crawl(post_crawl)

    statistics = report.get("statistics")
    if statistics is not None:
        finished = getattr(statistics, "requests_finished", "?")
        failed = getattr(statistics, "requests_failed", "?")
        print(f"Crawlee statistics: finished {finished}, failed {failed}")

    if report.get("interrupted"):
        print(
            "Crawlee: interrupted - post-crawl stages skipped "
            "(collected data kept, no final prune, no document download; "
            "the queue may be partly processed)."
        )
        return _EXIT_INTERRUPTED
    return _exit_code(report)


_FAILED_STATUSES = {
    "error",
    "refused",
    "timeout",
    "blocked",
    "post_failed",
    "cancelled",
}


def _source_failed(summary: dict[str, object]) -> bool:
    if summary.get("status") in _FAILED_STATUSES:
        return True
    if summary.get("failed", 0):
        return True
    # The worker sent its result and then exited abnormally. The counts
    # stay valid but the run must not be reported as a clean success.
    if summary.get("shutdown") == "abnormal":
        return True
    post = summary.get("post")
    return bool(post and not post.get("ok", True))  # type: ignore[union-attr]


def _statistics_failed(report: dict[str, object]) -> int:
    """Count Crawlee-level request failures, which may have no summary."""
    statistics = report.get("statistics")
    failed = getattr(statistics, "requests_failed", 0)
    if isinstance(failed, (list, tuple, set, frozenset)):
        return len(failed)
    try:
        return int(failed or 0)
    except (TypeError, ValueError):
        return 0


def _exit_code(report: dict[str, object]) -> int:
    """0 success, 1 any failure, 3 compliance refusal (precedence).

    A compliance refusal outranks every other failure, including sources
    the queue never reached: it is a policy stop, not a transient error.
    A planned source that produced no summary (an exhausted queue) counts
    as a failure: the run did not collect what it said it would. A report
    that names no planned source, or plans sources but carries neither a
    summary nor an ``unfinished`` marker, proves nothing and is a failure
    rather than a success.
    """
    summaries = report.get("summaries") or []
    if any(item.get("status") == "refused" for item in summaries):  # type: ignore[union-attr]
        return 3
    planned = report.get("requests")
    if not isinstance(planned, int) or planned <= 0:
        return 1
    if not summaries and "unfinished" not in report:
        return 1
    if report.get("unfinished"):
        return 1
    if _statistics_failed(report):
        return 1
    if any(_source_failed(item) for item in summaries):  # type: ignore[arg-type]
        return 1
    post_crawl = report.get("post_crawl")
    if post_crawl and not post_crawl.get("ok", True):  # type: ignore[union-attr]
        return 1
    return 0


def _print_manifest(manifest: list[dict[str, object]]) -> None:
    """Print the exact ordered stage plan, including disabled stages."""
    print("Crawlee stage manifest (exact execution order):")
    for item in manifest:
        state = "on " if item["enabled"] else "off"
        print(
            f"  {item['order']}. [{state}] {item['stage']} "
            f"({item['scope']}): {item['detail']}"
        )


def _format_report(report: dict[str, object]) -> str:
    parts = [
        f"{key} {value}"
        for key, value in report.items()
        if not isinstance(value, (dict, list)) and value is not None
    ]
    return ", ".join(parts) if parts else "ok"


def _print_warnings(summary: dict[str, object]) -> None:
    for warning in summary.get("warnings", []) or []:  # type: ignore[union-attr]
        print(f"    warning: {warning}")


def _print_post_stages(post: dict[str, object] | None) -> None:
    if not post:
        return
    for stage in post.get("stages", []):  # type: ignore[union-attr]
        status = stage.get("status")
        if status == "ok":
            print(
                f"    {stage['stage']}: {_format_report(stage.get('report') or {})}"
            )
        elif status == "error":
            print(f"    {stage['stage']}: error - {stage.get('error')}")
        elif status == "skipped":
            print(f"    {stage['stage']}: skipped ({stage.get('reason')})")
    warning = post.get("index_warning")
    if warning:
        print(f"    warning: {warning}")


def _print_post_crawl(post: dict[str, object]) -> None:
    if post.get("skipped"):
        print(f"Post-crawl: skipped - {post.get('reason')}")
        return
    if post.get("degraded"):
        print("Post-crawl: DEGRADED (tolerated stage failure; run continues)")
    else:
        print("Post-crawl:")
    for stage in post.get("stages", []):  # type: ignore[union-attr]
        status = stage.get("status")
        if status == "ok":
            print(
                f"  {stage['stage']}: {_format_report(stage.get('report') or {})}"
            )
        elif status == "error":
            suffix = " (blocking)" if stage.get("blocking") else " (tolerated)"
            print(f"  {stage['stage']}: error{suffix} - {stage.get('error')}")
        elif status == "skipped":
            print(f"  {stage['stage']}: skipped ({stage.get('reason')})")


if __name__ == "__main__":
    raise SystemExit(main())
