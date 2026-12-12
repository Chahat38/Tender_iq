"""Run existing source adapters through a Crawlee request queue.

Crawlee is deliberately used as a **task scheduler only** here:

* every network request still goes through the adapter's
  :class:`http_client.PoliteClient`, so robots.txt, the per-request
  delay, and the retry policy are unchanged;
* Crawlee performs no HTTP itself (``respect_robots_txt_file=False``
  is safe because Crawlee never fetches), never rotates sessions
  (``use_session_pool=False``) and never tries to bypass a block
  (``retry_on_blocked=False``);
* concurrency is pinned to 1, matching the collector's politeness
  budget;
* adapters are constructed inside an isolated child process and open
  their own ``Storage`` connection, because ``Storage`` defaults to
  ``check_same_thread=True``.
* a source that exceeds its budget is terminated as a process. A thread
  cannot be stopped safely, and a wedged non-daemon worker can keep the
  whole CLI process alive at interpreter shutdown.

The public entry point is :func:`crawl`. Nothing in this module is
imported by production code; :mod:`scripts.crawl_with_crawlee` is the
only caller.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import signal
import subprocess
import threading
import time
from datetime import timedelta
from typing import Any, Awaitable, Callable, Mapping, Sequence

from crawlee import ConcurrencySettings, Request, service_locator
from crawlee.configuration import Configuration
from crawlee.crawlers import BasicCrawler, BasicCrawlingContext
from crawlee.errors import ServiceConflictError
from crawlee.events import EventManager
from crawlee.sessions import SessionPool
from crawlee.storage_clients import FileSystemStorageClient

from crawl.stages import (
    PostCrawlStages,
    PostSourceStages,
    UnsupportedBackendError,
    build_manifest,
    run_post_crawl,
)
from crawl.worker import adapter_import_spec, worker_entry

LOGGER = logging.getLogger("tenderscout.crawl")

#: Where Crawlee keeps its request queue, dataset and run state. Ignored
#: by git (see .gitignore) and never inside the database or a web root.
DEFAULT_STORAGE_DIR = "var/crawlee"

#: Request label/unique-key prefix. The adapter key follows it.
LABEL_PREFIX = "source:"

#: Default per-source timeout; the CI collection job allows 180 minutes.
DEFAULT_HANDLER_TIMEOUT = timedelta(minutes=150)

#: How long to wait for a terminated child process to be reaped before
#: escalating from ``terminate()`` to ``kill()``.
TERMINATE_GRACE = timedelta(seconds=5)

#: How long to wait for a finished child's pipe result before treating
#: the child as crashed, and how long a released pipe reader gets to
#: notice the closed pipe. Both are bounded; neither can block a run.
PIPE_READ_GRACE = 1.0

#: How often the parent re-checks the operator stop event while it waits
#: for a source. Small enough to feel instant, large enough to cost
#: nothing. The source deadline stays the hard fallback.
STOP_POLL_INTERVAL = 0.2

#: Worst-case time the parent spends after the per-source deadline:
#: one pipe-read grace plus a terminate/kill sequence (including the
#: Windows ``taskkill`` timeout). The Crawlee handler timeout must exceed
#: this so Crawlee never cancels a handler that is still cleaning up.
WORKER_CLEANUP_MARGIN = timedelta(
    seconds=PIPE_READ_GRACE + 3 * TERMINATE_GRACE.total_seconds()
)

#: Extra time the crawler gives the handler before its own timeout fires.
#: The handler enforces the per-source budget itself so it can return a
#: structured "timeout" summary instead of Crawlee aborting the request.
#: It is derived from the cleanup budget, so growing the cleanup steps
#: grows the grace instead of silently violating the invariant.
HANDLER_TIMEOUT_GRACE = max(
    timedelta(seconds=30), WORKER_CLEANUP_MARGIN + timedelta(seconds=1)
)

#: One process-wide event manager. Crawlee's SessionPool registers it with
#: the global service locator on construction, which also prevents the
#: "implicitly creating event manager" warning on later runs. Crawlers
#: still receive it explicitly; only sequential runs are supported.
#:
#: Crawlee's global services warn when they are first created without a
#: configuration. This module owns no global crawl state, so setting a
#: default once at import is safe; each crawler below still receives its
#: own configuration, so ``--storage-dir`` is honoured per run.
try:
    service_locator.set_configuration(Configuration(storage_dir=DEFAULT_STORAGE_DIR))
except ServiceConflictError:
    pass  # a host application configured Crawlee first; keep its settings

_EVENT_MANAGER = EventManager()
_SESSION_POOL = SessionPool(event_manager=_EVENT_MANAGER)


def source_key_from_request(request: Request) -> str:
    """Return the adapter key encoded in a request label or unique key.

    Labels are preferred because a caller may override ``unique_key``
    without changing routing. Raises ``ValueError`` for a request this
    runner did not create, so a misrouted request fails loudly instead
    of running an arbitrary adapter.
    """
    for candidate in (request.label, request.unique_key):
        if candidate and candidate.startswith(LABEL_PREFIX):
            key = candidate[len(LABEL_PREFIX) :]
            if key:
                return key
    raise ValueError(
        f"request {request.url!r} has no {LABEL_PREFIX!r} label; "
        "refusing to guess which adapter it belongs to"
    )


def build_requests(
    adapter_keys: Sequence[str], adapters: Mapping[str, Any]
) -> list[Request]:
    """Build one Crawlee request per adapter, in the given order.

    Duplicate keys are collapsed: Crawlee deduplicates by ``unique_key``
    anyway, and a repeated ``--adapter`` flag must not crawl twice.
    """
    requests: list[Request] = []
    seen: set[str] = set()
    for key in adapter_keys:
        if key in seen:
            continue
        try:
            adapter_cls = adapters[key]
        except KeyError:
            raise ValueError(f"unknown adapter key {key!r}") from None
        base_url = getattr(adapter_cls, "base_url", None)
        if not base_url:
            raise ValueError(f"adapter {key!r} does not define a base_url")
        seen.add(key)
        requests.append(
            Request.from_url(
                str(base_url),
                unique_key=f"{LABEL_PREFIX}{key}",
                label=f"{LABEL_PREFIX}{key}",
            )
        )
    return requests


def _run_source_process(
    adapter_key: str,
    timeout: timedelta,
    options: Mapping[str, Any],
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Run one source in a child process and return a result envelope.

    A source that overruns ``timeout`` is terminated (and, if necessary,
    killed) before this function returns, so no worker can outlive the
    request handler or race the post-queue stages. The child owns its
    storage connection and closes it on every normal path; on timeout the
    OS closes it when the process is terminated.

    The result read is bounded by the same deadline as the source. A
    child that writes a partial pickle and then stalls therefore cannot
    block the parent past the deadline: the reader is abandoned, the
    child and its descendants are terminated, and a structured timeout
    envelope is returned.

    ``stop`` lets an operator interrupt a source before its deadline.
    When it is set, the existing :func:`_terminate` path stops the worker
    tree at once, the reader is released and a ``cancelled`` envelope is
    returned. The deadline remains the fallback when nothing sets it.
    """
    adapter_spec = adapter_import_spec(options["adapters"], adapter_key)
    payload = {
        "adapter_key": adapter_key,
        "adapter_spec": adapter_spec,
        "db_path": options["db_path"],
        "offline": options["offline"],
        "enrich_details": options["enrich_details"],
        "enrich_limit": options["enrich_limit"],
        "generic_detail": options.get("generic_detail", False),
        "post_source": options["post_source"],
    }

    context = multiprocessing.get_context("spawn")
    parent_connection, child_connection = context.Pipe(duplex=False)
    process = context.Process(
        target=worker_entry,
        args=(child_connection, payload),
        name=f"tenderscout-source-{adapter_key}",
        daemon=True,
    )
    try:
        process.start()
    except BaseException:
        parent_connection.close()
        child_connection.close()
        raise
    child_connection.close()

    deadline = time.monotonic() + timeout.total_seconds()
    try:
        try:
            message = _receive_message(parent_connection, deadline, stop)
        except _WorkerInterrupted as exc:
            # The operator asked to stop. Use the same termination path as
            # a timeout so the tree is cleaned up and the reader released.
            _terminate(process)
            exc.reader.join(PIPE_READ_GRACE)
            return {
                "kind": "cancelled",
                "error": "cancelled by operator; worker process terminated",
                "exitcode": process.exitcode,
            }
        except _PipeReceiveTimeout as exc:
            # Terminate first: that closes the child's write end, which
            # releases the abandoned reader thread. Join it only for a
            # bounded grace, then let the ``finally`` close the pipe.
            _terminate(process)
            exc.reader.join(PIPE_READ_GRACE)
            return {
                "kind": "timeout",
                "error": (
                    f"per-source timeout after {timeout.total_seconds():.0f}s; "
                    "worker process terminated"
                ),
                "exitcode": process.exitcode,
            }
        except EOFError:
            _reap(process)
            exitcode = process.exitcode
            return {
                "kind": "error",
                "error": (
                    f"worker exited with code {exitcode} "
                    "without returning a result"
                ),
                "exitcode": exitcode,
            }
        except (BrokenPipeError, OSError) as exc:
            _reap(process)
            return {
                "kind": "error",
                "error": f"could not read worker result: {type(exc).__name__}: {exc}",
                "exitcode": process.exitcode,
            }

        if not isinstance(message, dict):
            return {
                "kind": "error",
                "error": f"worker returned an unexpected {type(message).__name__}",
                "exitcode": process.exitcode,
            }

        # The child has sent its summary and is exiting. Give it a short
        # grace to close storage, then make sure it is really gone.
        process.join(PIPE_READ_GRACE)
        if process.is_alive():
            _terminate(process)
        return _with_exit_status(message, process.exitcode)
    finally:
        # Terminate before closing the pipe: killing the child closes its
        # write end, which unblocks any reader thread still waiting on a
        # partial message. ``_terminate`` is a no-op once the child is gone.
        _terminate(process)
        parent_connection.close()
        try:
            process.close()
        except ValueError:  # pragma: no cover - already closed
            pass


def _with_exit_status(
    message: dict[str, Any], exitcode: int | None
) -> dict[str, Any]:
    """Mark an otherwise successful result whose worker died afterwards.

    The summary is still reported: the rows were committed before the
    child sent it. A non-zero exit code is attached as a warning and a
    ``shutdown`` flag so the CLI cannot print a clean success for a
    worker that exited abnormally (``0`` and ``None`` add nothing).
    """
    if exitcode is None or exitcode == 0:
        return message
    summary = message.get("summary")
    if not isinstance(summary, dict):
        return message
    summary["exitcode"] = exitcode
    summary["shutdown"] = "abnormal"
    summary.setdefault("warnings", []).append(
        "worker exited abnormally after sending its result "
        f"(exit code {exitcode})"
    )
    return message


class _PipeReceiveTimeout(Exception):
    """Raised when the worker result does not arrive before the deadline.

    Carries the abandoned reader thread so the caller can terminate the
    child and then join the thread for a bounded grace instead of leaving
    it blocked in ``recv`` for the life of the process.
    """

    def __init__(self, reader: threading.Thread) -> None:
        super().__init__("worker result did not arrive before the deadline")
        self.reader = reader


class _WorkerInterrupted(Exception):
    """Raised when the operator stop event is set before the result."""

    def __init__(self, reader: threading.Thread) -> None:
        super().__init__("operator interrupt before the worker result")
        self.reader = reader


def _receive_message(
    connection: Any,
    deadline: float,
    stop: threading.Event | None = None,
) -> Any:
    """Read one object from ``connection``, bounded by ``deadline``.

    ``Connection.recv`` blocks until a *complete* pickle arrives, so
    calling it directly after ``poll`` still lets a partial write stall
    the parent past the per-source deadline. Read in a daemon thread and
    join it in short slices: that keeps the read bounded, and it lets the
    parent notice ``stop`` (set by a SIGINT watcher) before the deadline.
    A result that already arrived always wins over a late stop.
    """
    result: dict[str, Any] = {}

    def _read() -> None:
        try:
            result["value"] = connection.recv()
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller
            result["error"] = exc

    reader = threading.Thread(
        target=_read,
        name="tenderscout-pipe-reader",
        daemon=True,
    )
    reader.start()
    while True:
        if not reader.is_alive():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        reader.join(min(STOP_POLL_INTERVAL, remaining))
        if stop is not None and stop.is_set() and reader.is_alive():
            break
    if reader.is_alive():
        if stop is not None and stop.is_set():
            raise _WorkerInterrupted(reader)
        raise _PipeReceiveTimeout(reader)
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _reap(process: Any) -> None:
    """Join a child that should already have exited, then ensure it is gone."""
    process.join(PIPE_READ_GRACE)
    if process.is_alive():
        _terminate(process)


def _terminate(process: Any) -> None:
    """Terminate a live child and its descendants, then reap it.

    Scope is always the worker itself and its descendants, never another
    process on the machine:

    * Windows: ``taskkill /PID <worker> /T /F`` walks that one tree, so a
      Chrome fallback started by the adapter cannot outlive the worker;
    * POSIX: the worker makes itself a session leader (see
      ``crawl.worker._become_session_leader``), so only its own process
      group is signalled, never the caller's group.
    """
    if process.pid is None or not process.is_alive():
        return
    if os.name == "nt":
        _terminate_windows_tree(process)
    else:
        _terminate_posix_group(process)


def _terminate_windows_tree(process: Any) -> None:
    """Kill a Windows worker and every process it spawned.

    ``/T`` limits the kill to the worker's own process tree; no other
    process or image name is targeted. If ``taskkill`` is unavailable the
    worker is terminated directly (its children then die with the parent
    on Windows only if they are job members, so ``taskkill`` is tried
    first).
    """
    try:
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=TERMINATE_GRACE.total_seconds(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        process.terminate()
    process.join(TERMINATE_GRACE.total_seconds())
    if process.is_alive():
        process.kill()
        process.join(TERMINATE_GRACE.total_seconds())


def _terminate_posix_group(process: Any) -> None:
    """Signal only the worker's own process group, never the caller's."""
    own_group = _has_own_process_group(process.pid)
    if own_group:
        _signal_group(process.pid, signal.SIGTERM)
    else:
        process.terminate()
    process.join(TERMINATE_GRACE.total_seconds())

    if own_group:
        # Descendants may still be alive even if the leader has exited.
        _signal_group(process.pid, signal.SIGKILL)
    elif process.is_alive():
        process.kill()
    process.join(TERMINATE_GRACE.total_seconds())


def _has_own_process_group(pid: int) -> bool:
    """Whether ``pid`` is a session/process-group leader (POSIX only)."""
    try:
        return os.getsid(pid) == pid
    except (AttributeError, OSError):
        return False


def _signal_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


async def _run_source_with_timeout(
    adapter_key: str,
    timeout: timedelta,
    *,
    stop: threading.Event | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Run one source in an isolated process without blocking the loop."""
    return await asyncio.to_thread(
        _run_source_process, adapter_key, timeout, options, stop
    )


def _handler_timeout_for(timeout: timedelta) -> timedelta:
    """Return the Crawlee handler timeout for one source deadline.

    Invariant: the crawler must wait longer than the worker deadline plus
    the worst-case cleanup, or it cancels the handler while the worker is
    still being terminated and reaped. The check is explicit so a future
    change to the grace or the cleanup steps fails loudly instead of
    shortening the margin.
    """
    cleanup_budget = timeout + WORKER_CLEANUP_MARGIN
    handler_timeout = timeout + HANDLER_TIMEOUT_GRACE
    if handler_timeout <= cleanup_budget:
        raise ValueError(
            "HANDLER_TIMEOUT_GRACE must exceed WORKER_CLEANUP_MARGIN, but "
            f"{HANDLER_TIMEOUT_GRACE} <= {WORKER_CLEANUP_MARGIN}"
        )
    return handler_timeout


def _default_crawler(
    request_handler: Callable[[BasicCrawlingContext], Awaitable[None]],
    *,
    storage_dir: str,
    timeout: timedelta,
    max_requests: int,
) -> BasicCrawler:
    """Create a BasicCrawler that only schedules work.

    ``configure_logging=False`` keeps the host application's logging
    setup intact; ``abort_on_error=False`` means one refused/broken
    source does not stop the rest of the queue.
    """
    configuration = Configuration(storage_dir=storage_dir)
    return BasicCrawler(
        request_handler=request_handler,
        configuration=configuration,
        # Explicit components keep Crawlee from mutating the process-wide
        # service locator (and warning about it) on every run.
        storage_client=FileSystemStorageClient(),
        event_manager=_EVENT_MANAGER,
        session_pool=_SESSION_POOL,
        concurrency_settings=ConcurrencySettings(
            min_concurrency=1,
            max_concurrency=1,
            desired_concurrency=1,
        ),
        max_request_retries=0,
        max_requests_per_crawl=max_requests,
        # The handler enforces ``timeout`` itself and returns a
        # structured timeout summary. Give it the cleanup margin plus
        # slack so Crawlee does not abort the request first.
        request_handler_timeout=_handler_timeout_for(timeout),
        retry_on_blocked=False,
        use_session_pool=False,
        respect_robots_txt_file=False,
        abort_on_error=False,
        configure_logging=False,
    )


def _reject_sqlite_only_stages(
    source_stages: PostSourceStages, crawl_stages: PostCrawlStages
) -> None:
    """Fail before collection when a SQLite-only stage meets Postgres.

    The CLI performs the same check, but programmatic callers go straight
    to :func:`crawl`. Rejecting here means a Postgres run cannot collect
    every source only to fail (or silently skip) the prune stages later.
    """
    if not os.environ.get("DATABASE_URL"):
        return
    if not (source_stages.prune_expired or crawl_stages.final_prune):
        return
    raise UnsupportedBackendError(
        "prune_expired/final_prune require the SQLite backend, but "
        "DATABASE_URL is set (Postgres has no prune_expired support); "
        "unset DATABASE_URL or omit those stages"
    )


async def crawl(
    adapter_keys: Sequence[str],
    *,
    adapters: Mapping[str, Any],
    db_path: str,
    offline: bool = False,
    enrich_details: bool = False,
    enrich_limit: int | None = None,
    generic_detail: bool = False,
    storage_dir: str = DEFAULT_STORAGE_DIR,
    resume_queue: bool = False,
    crawler_factory: Callable[..., BasicCrawler] | None = None,
    handler_timeout: timedelta = DEFAULT_HANDLER_TIMEOUT,
    post_source: PostSourceStages | None = None,
    post_crawl: PostCrawlStages | None = None,
    llm_enabled: bool | None = None,
    dry_run: bool = False,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Schedule every selected adapter once and return a run report.

    ``dry_run`` builds and returns the requests and the exact stage
    manifest without creating a crawler or touching the network.
    ``resume_queue=False`` (the default) purges Crawlee's persisted
    queue so a re-run re-checks every source; pass ``True`` to keep
    unprocessed requests from an interrupted run. Resuming is rejected
    when post-processing is enabled because per-source stage order and
    the final prune must see a complete, ordered queue.

    Each source runs in its own child process. On timeout that process is
    terminated and reaped, so a wedged source cannot outlive the handler
    or keep the CLI alive after the report is printed.

    ``stop`` is the operator interrupt (Ctrl+C) event. When it is set,
    the active source is terminated at once through the same cleanup
    path, the report is marked ``interrupted`` and **every** post-queue
    stage is skipped: no taxonomy backfill, no final prune and no
    document download. Collected data stays committed. The per-source
    deadline keeps working as the fallback when ``stop`` is never set.
    """
    if not adapter_keys:
        # An empty selection is a usage error, not a successful no-op run:
        # otherwise the CLI prints a report that did no work and exits 1
        # with no explanation.
        raise ValueError(
            "no adapter keys selected: pass at least one source key "
            "(nothing was collected)"
        )
    if handler_timeout <= timedelta(0):
        raise ValueError("handler_timeout must be greater than zero")
    if enrich_limit is not None and enrich_limit < 0:
        raise ValueError("enrich_limit must be greater than or equal to zero")
    source_stages = post_source or PostSourceStages()
    crawl_stages = post_crawl or PostCrawlStages()
    if resume_queue and (source_stages.any_enabled() or crawl_stages.any_enabled()):
        raise ValueError(
            "resume_queue cannot be combined with post-processing stages: "
            "dedup/AI/alerts/prune depend on a complete, ordered queue"
        )
    _reject_sqlite_only_stages(source_stages, crawl_stages)

    requests = build_requests(adapter_keys, adapters)
    report: dict[str, Any] = {
        "requests": len(requests),
        "summaries": [],
        "statistics": None,
        "manifest": build_manifest(
            source_stages,
            crawl_stages,
            llm_enabled=llm_enabled,
            enrich_details=enrich_details,
            enrich_limit=enrich_limit,
            generic_detail=generic_detail,
            offline=offline,
        ),
        "post_crawl": None,
        "interrupted": False,
    }
    report["planned"] = [
        {
            "adapter": source_key_from_request(request),
            "url": request.url,
            "unique_key": request.unique_key,
        }
        for request in requests
    ]
    if dry_run:
        return report

    summaries: list[dict[str, Any]] = []
    interrupted = False
    options = {
        "adapters": adapters,
        "db_path": db_path,
        "offline": offline,
        "enrich_details": enrich_details,
        "enrich_limit": enrich_limit,
        "generic_detail": generic_detail,
        "post_source": source_stages if source_stages.any_enabled() else None,
    }

    async def handler(context: BasicCrawlingContext) -> None:
        key = source_key_from_request(context.request)
        context.log.info("TenderScout: running source %s", key)
        try:
            outcome = await _run_source_with_timeout(
                key, handler_timeout, stop=stop, **options
            )
        except Exception as exc:  # noqa: BLE001 - report then let Crawlee fail it
            context.log.exception("TenderScout: source %s failed", key)
            summary = {
                "adapter": key,
                "status": "error",
                "errors": [f"{type(exc).__name__}: {exc}"],
            }
            await context.push_data(summary)
            summaries.append(summary)
            raise

        kind = outcome.get("kind")
        if kind == "cancelled":
            nonlocal interrupted
            interrupted = True
            context.log.warning("TenderScout: source %s cancelled", key)
            summary = {
                "adapter": key,
                "status": "cancelled",
                "errors": [outcome.get("error", "cancelled by operator")],
            }
            if outcome.get("exitcode") is not None:
                summary["exitcode"] = outcome["exitcode"]
        elif kind == "timeout":
            context.log.error("TenderScout: source %s timed out", key)
            summary = {
                "adapter": key,
                "status": "timeout",
                "errors": [outcome.get("error", "per-source timeout")],
            }
            if outcome.get("exitcode") is not None:
                summary["exitcode"] = outcome["exitcode"]
        elif kind == "refused":
            # A policy refusal is terminal, not transient: record it and
            # let the remaining sources run.
            message = outcome.get("error", "compliance refusal")
            context.log.error("TenderScout: compliance refused %s: %s", key, message)
            summary = {
                "adapter": key,
                "status": "refused",
                "errors": [message],
            }
        elif kind == "ok":
            summary = outcome["summary"]
        else:
            error = outcome.get("error", "worker failed")
            traceback_text = outcome.get("traceback")
            exitcode = outcome.get("exitcode")
            context.log.error(
                "TenderScout: source %s failed in its worker (exit code %s): %s",
                key,
                exitcode,
                error,
            )
            if traceback_text:
                # Keep the child's traceback where a human can read it
                # instead of reducing a crash to one line.
                context.log.error(
                    "TenderScout: child traceback for %s:\n%s",
                    key,
                    traceback_text,
                )
            summary = {
                "adapter": key,
                "status": "error",
                "errors": [error],
            }
            if exitcode is not None:
                summary["exitcode"] = exitcode
            if traceback_text:
                summary["traceback"] = traceback_text
            await context.push_data(summary)
            summaries.append(summary)
            raise RuntimeError(error)
        await context.push_data(summary)
        summaries.append(summary)

    build_crawler = crawler_factory or _default_crawler
    crawler = build_crawler(
        handler,
        storage_dir=storage_dir,
        timeout=handler_timeout,
        max_requests=len(requests),
    )
    report["statistics"] = await crawler.run(
        requests, purge_request_queue=not resume_queue
    )
    report["summaries"] = summaries
    # A stop that arrived just after the last source still counts: the
    # operator asked to end the run before post-processing started.
    report["interrupted"] = interrupted or (stop is not None and stop.is_set())

    # A queue can end without running a planned source (an exhausted or
    # purged queue, a request dropped by Crawlee). Report those instead of
    # printing a success line for work that never happened.
    finished_keys = {
        summary.get("adapter") for summary in summaries
    }
    report["unfinished"] = [
        item["adapter"]
        for item in report["planned"]
        if item["adapter"] not in finished_keys
    ]

    if crawl_stages.any_enabled() and not report["interrupted"]:
        # Every source process has either returned or been terminated,
        # so post-queue stages cannot race a live worker. An interrupted
        # run skips them: no backfill, no prune, no document download.
        report["post_crawl"] = await asyncio.to_thread(
            run_post_crawl, db_path, crawl_stages
        )
    return report
