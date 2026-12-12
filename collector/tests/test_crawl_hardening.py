"""Regression tests for the Crawlee hardening review (findings F1-F9).

Every test is offline. Real child processes are used only to prove the
deadline, the process scope and the exit-code paths; they run sleep or
``os._exit`` stubs, never an adapter fetch.
"""

from __future__ import annotations

import asyncio
import atexit
import importlib.util
import multiprocessing
import multiprocessing.connection
import os
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from adapters.base import RunResult
from adapters.ppra_epms import PPRAEpmsAdapter
from crawl import runner, worker
from crawl.runner import UnsupportedBackendError, crawl
from crawl.stages import PostSourceStages

REPO_ROOT = Path(__file__).resolve().parents[2]
COLLECTOR_DIR = REPO_ROOT / "collector"


class FakeAdapter:
    source_name = "Fake Source"
    base_url = "https://fake.example/tenders"

    def __init__(self, offline: bool = False) -> None:
        self.offline = offline

    def run(self, *args, **kwargs):  # pragma: no cover - gate must stop this
        raise AssertionError("compliance gate should stop this adapter")


class ExitCodeAdapter(PPRAEpmsAdapter):
    """Module-level adapter that dies without sending a result."""

    EXIT_CODE = 7

    def run(self, *args, **kwargs):  # pragma: no cover - runs in a child
        os._exit(self.EXIT_CODE)


class BrokenAdapter(PPRAEpmsAdapter):
    """Module-level adapter that raises inside the child process."""

    def run(self, *args, **kwargs):  # pragma: no cover - runs in a child
        raise RuntimeError("adapter exploded")


class SlowAdapter(PPRAEpmsAdapter):
    """Module-level adapter that never finishes before the timeout."""

    def run(self, *args, **kwargs):  # pragma: no cover - runs in a child
        time.sleep(30)


def _die_during_shutdown() -> None:
    """Run at interpreter exit, after the child sent its result."""
    os._exit(9)


class AbnormalExitAdapter(PPRAEpmsAdapter):
    """Sends a valid summary, then dies during interpreter shutdown (N2)."""

    def run(self, *args, **kwargs):  # pragma: no cover - runs in a child
        atexit.register(_die_during_shutdown)
        return RunResult(found=1, created=1)


class _StalledConnection:
    """A pipe whose ``recv`` never completes (a partial pickle).

    Windows multiprocessing pipes are message-oriented, so a truncated
    frame cannot be delivered through the public API there. This stand-in
    models the same blocking read deterministically on every platform, and
    keeps the regression independent of pickle framing.
    """

    def __init__(self) -> None:
        self.entered = threading.Event()

    def recv(self):
        self.entered.set()
        time.sleep(30)


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location(
        "crawl_with_crawlee_hardening_cli",
        REPO_ROOT / "scripts" / "crawl_with_crawlee.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch):
    for name in (
        "DATABASE_URL",
        "TENDERSCOUT_DB_PATH",
        "TENDERSCOUT_DOCUMENTS_DIR",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)


# --------------------------------------------------------------------------
# F1 - the pipe read is bounded by the deadline, even with partial data
# --------------------------------------------------------------------------


def test_partial_pipe_message_does_not_block_past_deadline() -> None:
    connection = _StalledConnection()
    started = time.monotonic()

    with pytest.raises(runner._PipeReceiveTimeout) as caught:
        runner._receive_message(connection, time.monotonic() + 0.3)

    elapsed = time.monotonic() - started
    reader = caught.value.reader
    assert elapsed < 5, "a stalled recv blocked the parent past the deadline"
    assert connection.entered.is_set()
    # The reader is abandoned, not awaited: the caller terminates the
    # child (closing the write end) and joins only for a bounded grace.
    assert reader.daemon is True
    assert reader.is_alive()


def test_timeout_cleanup_releases_reader_and_closes_pipe(
    monkeypatch, tmp_path
) -> None:
    """A timed-out source returns, releases the reader and closes the pipe."""
    closed: list[bool] = []
    readers: list[object] = []
    original = runner._receive_message

    def capture(connection, deadline, stop=None):
        try:
            return original(connection, deadline, stop)
        except runner._PipeReceiveTimeout as exc:
            readers.append(exc.reader)
            raise

    monkeypatch.setattr(runner, "_receive_message", capture)
    base = multiprocessing.connection._ConnectionBase
    real_close = base.close

    def record_close(self) -> None:
        closed.append(True)
        real_close(self)

    monkeypatch.setattr(base, "close", record_close)

    started = time.monotonic()
    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": SlowAdapter},
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=0.3),
        )
    )
    elapsed = time.monotonic() - started

    assert report["summaries"][0]["status"] == "timeout"
    assert elapsed < 30
    assert closed, "the parent pipe was never closed"
    assert len(readers) == 1
    assert not readers[0].is_alive(), "the abandoned pipe reader was not released"

    alive = [
        child
        for child in multiprocessing.active_children()
        if child.name.startswith("tenderscout-source-")
    ]
    assert alive == []


def test_crashed_child_is_reaped_and_pipe_closed(monkeypatch, tmp_path) -> None:
    """A child that dies without a result still closes the parent pipe."""
    closed: list[bool] = []
    base = multiprocessing.connection._ConnectionBase
    real_close = base.close

    def record_close(self) -> None:
        closed.append(True)
        real_close(self)

    monkeypatch.setattr(base, "close", record_close)

    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": ExitCodeAdapter},
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=30),
        )
    )

    assert report["summaries"][0]["status"] == "error"
    assert closed, "the parent pipe was never closed"
    alive = [
        child
        for child in multiprocessing.active_children()
        if child.name.startswith("tenderscout-source-")
    ]
    assert alive == []


# --------------------------------------------------------------------------
# F2 - cleanup is scoped to the worker process tree
# --------------------------------------------------------------------------


class _FakeProcess:
    def __init__(self, pid: int = 4321) -> None:
        self.pid = pid
        self.terminated = False
        self.killed = False
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self) -> None:
        self.terminated = True
        self.alive = False

    def kill(self) -> None:
        self.killed = True
        self.alive = False

    def join(self, timeout=None) -> None:  # noqa: ANN001 - multiprocessing API
        return None


def test_windows_taskkill_targets_only_the_worker_tree(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):  # noqa: ANN001 - subprocess API
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    process = _FakeProcess()

    runner._terminate_windows_tree(process)

    assert calls == [["taskkill", "/PID", "4321", "/T", "/F"]]
    # No image name, no wildcard, no other PID: only this worker's tree.
    assert all("chrome" not in part.lower() for part in calls[0])
    assert calls[0].count("/T") == 1


def test_windows_taskkill_failure_falls_back_to_the_single_process(
    monkeypatch,
) -> None:
    def boom(*args, **kwargs):  # noqa: ANN002 - subprocess API
        raise OSError("taskkill missing")

    monkeypatch.setattr(runner.subprocess, "run", boom)
    process = _FakeProcess()

    runner._terminate_windows_tree(process)

    assert process.terminated is True


def test_posix_termination_signals_the_worker_group_only(monkeypatch) -> None:
    signals: list[tuple[int, int]] = []
    fake_signal = SimpleNamespace(SIGTERM=15, SIGKILL=9)
    monkeypatch.setattr(runner, "signal", fake_signal)
    monkeypatch.setattr(runner, "_has_own_process_group", lambda pid: True)
    monkeypatch.setattr(
        runner, "_signal_group", lambda pid, sig: signals.append((pid, sig))
    )
    process = _FakeProcess(pid=99)

    runner._terminate_posix_group(process)

    assert signals == [(99, fake_signal.SIGTERM), (99, fake_signal.SIGKILL)]
    assert process.terminated is False


def test_posix_termination_without_own_group_never_signals_a_group(
    monkeypatch,
) -> None:
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        runner, "signal", SimpleNamespace(SIGTERM=15, SIGKILL=9)
    )
    monkeypatch.setattr(runner, "_has_own_process_group", lambda pid: False)
    monkeypatch.setattr(
        runner, "_signal_group", lambda pid, sig: signals.append((pid, sig))
    )
    process = _FakeProcess(pid=100)

    runner._terminate_posix_group(process)

    assert signals == []
    assert process.terminated is True


def test_worker_becomes_session_leader_on_posix(monkeypatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(worker.os, "name", "posix")
    monkeypatch.setattr(
        worker.os, "setsid", lambda: called.append(True), raising=False
    )

    worker._become_session_leader()

    assert called == [True]


def test_worker_does_not_setsid_on_windows(monkeypatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(worker.os, "name", "nt")
    monkeypatch.setattr(
        worker.os, "setsid", lambda: called.append(True), raising=False
    )

    worker._become_session_leader()

    assert called == []


def test_terminate_ignores_a_process_that_never_started(monkeypatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(
        runner, "_terminate_windows_tree", lambda process: called.append(True)
    )
    monkeypatch.setattr(
        runner, "_terminate_posix_group", lambda process: called.append(True)
    )
    process = _FakeProcess()
    process.pid = None

    runner._terminate(process)

    assert called == []


# --------------------------------------------------------------------------
# F3 - child exit codes and tracebacks survive the process boundary
# --------------------------------------------------------------------------


def test_child_traceback_is_preserved(tmp_path) -> None:
    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": BrokenAdapter},
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=30),
        )
    )

    summary = report["summaries"][0]
    assert summary["status"] == "error"
    assert "adapter exploded" in summary["errors"][0]
    assert "Traceback (most recent call last)" in summary["traceback"]
    assert "adapter exploded" in summary["traceback"]


def test_child_exit_code_is_preserved(tmp_path) -> None:
    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": ExitCodeAdapter},
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=30),
        )
    )

    summary = report["summaries"][0]
    assert summary["status"] == "error"
    assert summary["exitcode"] == ExitCodeAdapter.EXIT_CODE
    assert "exited with code 7" in summary["errors"][0]


# --------------------------------------------------------------------------
# F4 - the child imports stay light
# --------------------------------------------------------------------------


def test_worker_import_stays_light() -> None:
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(COLLECTOR_DIR)!r})\n"
        "import crawl.worker\n"
        "print('crawlee' in sys.modules)\n"
        "print('crawl.stages' in sys.modules)\n"
        "print('adapters.pia' in sys.modules)\n"
        "print('adapters.ppra_epms' in sys.modules)\n"
    )
    env = os.environ.copy()
    for name in ("DATABASE_URL", "TENDERSCOUT_DB_PATH", "OPENAI_API_KEY"):
        env.pop(name, None)

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["False"] * 4


# --------------------------------------------------------------------------
# F5 - the default database path matches the sequential collector
# --------------------------------------------------------------------------


def test_cli_default_db_matches_sequential_collector(cli) -> None:
    import main

    assert cli._default_db_path() == main.parse_args([]).db
    assert cli._default_db_path() == "collector/tenderscout.db"


def test_cli_default_db_honours_the_same_environment_variable(
    cli, monkeypatch
) -> None:
    import main

    monkeypatch.setenv("TENDERSCOUT_DB_PATH", "collector/shared.db")

    assert cli._default_db_path() == main.parse_args([]).db


# --------------------------------------------------------------------------
# F6 - unsupported backends fail before any collection
# --------------------------------------------------------------------------


def test_programmatic_crawl_rejects_postgres_prune_before_collection(
    monkeypatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/db")
    created: list[bool] = []

    def factory(*args, **kwargs):  # noqa: ANN002 - crawler factory API
        created.append(True)
        raise AssertionError("the crawler must not be created")

    with pytest.raises(UnsupportedBackendError, match="SQLite backend"):
        asyncio.run(
            crawl(
                ["fake"],
                adapters={"fake": FakeAdapter},
                db_path="unused.db",
                post_source=PostSourceStages(prune_expired=True),
                crawler_factory=factory,
            )
        )

    assert created == []


# --------------------------------------------------------------------------
# F7 - public runner APIs validate enrich_limit
# --------------------------------------------------------------------------


def test_run_one_source_rejects_negative_enrich_limit(monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(
        worker, "open_storage", lambda db_path: opened.append(db_path)
    )

    with pytest.raises(ValueError, match="enrich_limit"):
        worker.run_one_source(
            "fake",
            adapters={"fake": FakeAdapter},
            db_path="unused.db",
            offline=True,
            enrich_details=True,
            enrich_limit=-1,
        )

    assert opened == [], "storage was opened before validating the input"


def test_public_crawl_rejects_negative_enrich_limit() -> None:
    with pytest.raises(ValueError, match="enrich_limit"):
        asyncio.run(
            crawl(
                ["fake"],
                adapters={"fake": FakeAdapter},
                db_path="unused.db",
                enrich_limit=-1,
                dry_run=True,
            )
        )


# --------------------------------------------------------------------------
# F9 - defined behaviour for an empty request queue
# --------------------------------------------------------------------------


class _EmptyQueueCrawler:
    """Crawlee stand-in that reports a finished but empty queue."""

    async def run(self, requests, **kwargs):  # noqa: ANN001 - Crawlee API
        return SimpleNamespace(requests_finished=0, requests_failed=0)


def test_crawl_rejects_empty_adapter_selection() -> None:
    with pytest.raises(ValueError, match="no adapter keys selected"):
        asyncio.run(
            crawl(
                [],
                adapters={"fake": FakeAdapter},
                db_path="unused.db",
                dry_run=True,
            )
        )


def test_empty_queue_is_reported_as_unfinished(cli) -> None:
    report = asyncio.run(
        crawl(
            ["fake"],
            adapters={"fake": FakeAdapter},
            db_path="unused.db",
            storage_dir="unused-storage",
            crawler_factory=lambda *args, **kwargs: _EmptyQueueCrawler(),
        )
    )

    assert report["requests"] == 1
    assert report["summaries"] == []
    assert report["unfinished"] == ["fake"]
    assert cli._exit_code(report) == 1


def test_exit_code_fails_when_a_planned_source_is_unfinished(cli) -> None:
    report = {
        "summaries": [{"adapter": "other", "status": "ok"}],
        "statistics": SimpleNamespace(requests_failed=0),
        "requests": 1,
        "unfinished": ["fake"],
    }

    assert cli._exit_code(report) == 1


# --------------------------------------------------------------------------
# N1 - a compliance refusal outranks an unfinished source
# --------------------------------------------------------------------------


def test_exit_code_refusal_outranks_unfinished(cli) -> None:
    """Refusal + unfinished sources must be 3, not 1 (N1).

    Both failures are present; the policy stop has precedence so CI logs
    and callers can tell a refusal from an ordinary failure.
    """
    report = {
        "summaries": [{"adapter": "ppra_epms", "status": "refused"}],
        "statistics": SimpleNamespace(requests_failed=0),
        "requests": 2,
        "unfinished": ["pia"],
    }

    assert cli._exit_code(report) == 3


# --------------------------------------------------------------------------
# N2 - abnormal exit after a successful message
# --------------------------------------------------------------------------


def test_abnormal_exit_after_result_is_reported(tmp_path, cli) -> None:
    """A worker that dies after sending keeps its counts but is flagged."""
    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": AbnormalExitAdapter},
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=30),
        )
    )

    summary = report["summaries"][0]
    # The committed result is preserved ...
    assert summary["status"] == "ok"
    assert summary["found"] == 1
    assert summary["created"] == 1
    # ... and the abnormal shutdown is exposed, not hidden.
    assert summary["exitcode"] == 9
    assert summary["shutdown"] == "abnormal"
    assert any("exit code 9" in warning for warning in summary["warnings"])
    assert cli._exit_code(report) == 1


def test_exit_code_fails_on_abnormal_shutdown(cli) -> None:
    report = {
        "summaries": [
            {
                "adapter": "ppra_epms",
                "status": "ok",
                "found": 1,
                "shutdown": "abnormal",
                "exitcode": 9,
            }
        ],
        "statistics": SimpleNamespace(requests_failed=0),
        "requests": 1,
        "unfinished": [],
    }

    assert cli._source_failed(report["summaries"][0]) is True
    assert cli._exit_code(report) == 1


# --------------------------------------------------------------------------
# N4 - the crawler waits longer than the worker cleanup
# --------------------------------------------------------------------------


def test_cleanup_margin_exceeds_worker_cleanup() -> None:
    assert runner.HANDLER_TIMEOUT_GRACE > runner.WORKER_CLEANUP_MARGIN
    # The worst case after the deadline is one pipe grace plus three
    # terminate/kill waits; the crawler must wait longer than that.
    worst_case = timedelta(
        seconds=runner.PIPE_READ_GRACE
        + 3 * runner.TERMINATE_GRACE.total_seconds()
    )
    assert runner.WORKER_CLEANUP_MARGIN == worst_case
    assert runner.HANDLER_TIMEOUT_GRACE >= worst_case + timedelta(seconds=1)

    timeout = timedelta(seconds=60)
    handler_timeout = runner._handler_timeout_for(timeout)
    assert handler_timeout == timeout + runner.HANDLER_TIMEOUT_GRACE
    assert handler_timeout > timeout + runner.WORKER_CLEANUP_MARGIN


def test_handler_timeout_guard_rejects_a_short_grace(monkeypatch) -> None:
    monkeypatch.setattr(runner, "HANDLER_TIMEOUT_GRACE", timedelta(seconds=1))
    monkeypatch.setattr(runner, "WORKER_CLEANUP_MARGIN", timedelta(seconds=10))

    with pytest.raises(ValueError, match="HANDLER_TIMEOUT_GRACE"):
        runner._handler_timeout_for(timedelta(seconds=60))


# --------------------------------------------------------------------------
# N7 - a report that proves nothing is a failure, not a success
# --------------------------------------------------------------------------


def test_exit_code_rejects_empty_or_inconsistent_report(cli) -> None:
    statistics = SimpleNamespace(requests_failed=0)

    # An entirely empty report: nothing was planned or collected.
    assert cli._exit_code({}) == 1
    # No planned source.
    assert cli._exit_code({"summaries": [], "statistics": statistics}) == 1
    assert cli._exit_code({"summaries": [], "statistics": statistics, "requests": 0}) == 1
    # Sources were planned, none ran, and the runner did not mark them.
    assert cli._exit_code({"summaries": [], "statistics": statistics, "requests": 2}) == 1
    # The reachable "finished but empty queue" report still fails with 1,
    # and a complete report still succeeds.
    assert (
        cli._exit_code(
            {
                "summaries": [],
                "statistics": statistics,
                "requests": 2,
                "unfinished": ["a", "b"],
            }
        )
        == 1
    )
    assert (
        cli._exit_code(
            {
                "summaries": [{"adapter": "a", "status": "ok"}],
                "statistics": statistics,
                "requests": 1,
                "unfinished": [],
            }
        )
        == 0
    )
