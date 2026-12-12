"""Regression tests for operator cancellation (Ctrl+C) of a crawl.

The stop event is the parent-side interrupt. On a real signal the CLI sets
it from ``signal.set_wakeup_fd``, because Crawlee replaces the Python
SIGINT handler and never cancels the running source.

Every test is offline and uses temporary databases only.
"""

from __future__ import annotations

import asyncio
import importlib.util
import multiprocessing
import signal
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from adapters.ppra_epms import PPRAEpmsAdapter
from crawl import runner
from crawl.runner import crawl
from crawl.stages import PostCrawlStages

REPO_ROOT = Path(__file__).resolve().parents[2]


class SlowWorkerAdapter(PPRAEpmsAdapter):
    """Module-level adapter that sleeps past any sane deadline."""

    def run(self, *args, **kwargs):  # pragma: no cover - runs in a child
        time.sleep(30)


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location(
        "crawl_with_crawlee_cancel_cli",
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


def _options(tmp_path: Path) -> dict[str, object]:
    return {
        "adapters": {"ppra_epms": SlowWorkerAdapter},
        "db_path": str(tmp_path / "unused.db"),
        "offline": False,
        "enrich_details": False,
        "enrich_limit": None,
        "post_source": None,
    }


def _set_after(seconds: float, event: threading.Event) -> threading.Timer:
    timer = threading.Timer(seconds, event.set)
    timer.daemon = True
    timer.start()
    return timer


def _live_workers() -> list[str]:
    return [
        child.name
        for child in multiprocessing.active_children()
        if child.name.startswith("tenderscout-source-")
    ]


def _live_readers() -> list[str]:
    return [
        thread.name
        for thread in threading.enumerate()
        if thread.name == "tenderscout-pipe-reader" and thread.is_alive()
    ]


# --------------------------------------------------------------------------
# Prompt cancellation and cleanup
# --------------------------------------------------------------------------


def test_stop_terminates_the_worker_promptly(tmp_path) -> None:
    """A 30 s source stopped after ~0.3 s ends in under 5 s."""
    stop = threading.Event()
    timer = _set_after(0.3, stop)
    started = time.monotonic()
    try:
        envelope = runner._run_source_process(
            "ppra_epms",
            timedelta(seconds=30),
            _options(tmp_path),
            stop,
        )
    finally:
        timer.cancel()
        stop.set()
    elapsed = time.monotonic() - started

    assert envelope["kind"] == "cancelled"
    assert "cancelled by operator" in envelope["error"]
    assert elapsed < 5, f"cancellation took {elapsed:.1f}s"


def test_stop_leaves_no_worker_or_reader_behind(tmp_path) -> None:
    stop = threading.Event()
    stop.set()  # interrupt before any source work

    envelope = runner._run_source_process(
        "ppra_epms", timedelta(seconds=30), _options(tmp_path), stop
    )

    assert envelope["kind"] == "cancelled"
    assert envelope["exitcode"] is not None, "the worker was not reaped"
    assert _live_workers() == []
    assert _live_readers() == []


# --------------------------------------------------------------------------
# Post-crawl prevention, deadline fallback, repeated stop
# --------------------------------------------------------------------------


def test_interrupt_skips_every_post_crawl_stage(tmp_path, monkeypatch) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(
        runner,
        "run_post_crawl",
        lambda db_path, stages: calls.append(True) or {"ok": True, "stages": []},
    )
    stop = threading.Event()
    timer = _set_after(0.3, stop)
    started = time.monotonic()
    try:
        report = asyncio.run(
            crawl(
                ["ppra_epms"],
                adapters={"ppra_epms": SlowWorkerAdapter},
                db_path=str(tmp_path / "unused.db"),
                storage_dir=str(tmp_path / "crawlee"),
                handler_timeout=timedelta(seconds=30),
                post_crawl=PostCrawlStages(
                    backfill_taxonomy=True, final_prune=True, documents=True
                ),
                stop=stop,
            )
        )
    finally:
        timer.cancel()
        stop.set()
    elapsed = time.monotonic() - started

    assert elapsed < 10, f"interrupt took {elapsed:.1f}s"
    assert report["interrupted"] is True
    assert report["post_crawl"] is None
    assert calls == [], "post-crawl stages ran after an interrupt"
    summary = report["summaries"][0]
    assert summary["adapter"] == "ppra_epms"
    assert summary["status"] == "cancelled"
    assert _live_workers() == []
    assert _live_readers() == []


def test_deadline_still_works_without_a_stop_event(tmp_path) -> None:
    started = time.monotonic()
    envelope = runner._run_source_process(
        "ppra_epms", timedelta(seconds=0.3), _options(tmp_path), None
    )
    elapsed = time.monotonic() - started

    assert envelope["kind"] == "timeout"
    assert "worker process terminated" in envelope["error"]
    assert elapsed < 10
    assert _live_workers() == []
    assert _live_readers() == []


def test_repeated_stop_is_idempotent(tmp_path) -> None:
    stop = threading.Event()
    stop.set()
    stop.set()
    stop.set()

    first = runner._run_source_process(
        "ppra_epms", timedelta(seconds=30), _options(tmp_path), stop
    )
    second = runner._run_source_process(
        "ppra_epms", timedelta(seconds=30), _options(tmp_path), stop
    )

    assert first["kind"] == "cancelled"
    assert second["kind"] == "cancelled"
    assert _live_workers() == []
    assert _live_readers() == []


# --------------------------------------------------------------------------
# Normal completion is unchanged
# --------------------------------------------------------------------------


def test_normal_completion_still_runs_post_crawl(tmp_path, monkeypatch) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(
        runner,
        "run_post_crawl",
        lambda db_path, stages: calls.append(True) or {"ok": True, "stages": []},
    )
    stop = threading.Event()

    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": PPRAEpmsAdapter},
            db_path=str(tmp_path / "crawl.db"),
            offline=True,
            storage_dir=str(tmp_path / "crawlee"),
            post_crawl=PostCrawlStages(backfill_taxonomy=True),
            stop=stop,
        )
    )

    assert report["interrupted"] is False
    assert calls == [True], "post-crawl did not run after a clean crawl"
    assert report["summaries"][0]["status"] == "ok"


# --------------------------------------------------------------------------
# CLI: exit code 130 and wakeup fd handling
# --------------------------------------------------------------------------


def test_cli_returns_130_when_the_crawl_is_interrupted(cli, monkeypatch, tmp_path) -> None:
    async def fake_crawl(*args, **kwargs):  # noqa: ANN002 - CLI call shape
        assert kwargs.get("stop") is not None
        return {
            "requests": 1,
            "summaries": [{"adapter": "ppra_epms", "status": "cancelled"}],
            "statistics": None,
            "unfinished": [],
            "post_crawl": None,
            "interrupted": True,
        }

    monkeypatch.setattr(cli, "crawl", fake_crawl)
    code = cli.main(
        [
            "--offline",
            "--adapter",
            "ppra_epms",
            "--db",
            str(tmp_path / "unused.db"),
        ]
    )

    assert code == 130


def test_cli_returns_130_on_keyboard_interrupt(cli, monkeypatch, tmp_path) -> None:
    async def fake_crawl(*args, **kwargs):  # noqa: ANN002 - CLI call shape
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "crawl", fake_crawl)
    code = cli.main(
        [
            "--offline",
            "--adapter",
            "ppra_epms",
            "--db",
            str(tmp_path / "unused.db"),
        ]
    )

    assert code == 130


def test_cli_stops_on_a_real_sigint(cli, monkeypatch, tmp_path, capsys) -> None:
    """End-to-end: a real SIGINT during a source returns 130 and stops."""
    monkeypatch.setitem(cli.ADAPTERS, "ppra_epms", SlowWorkerAdapter)
    timer = threading.Timer(1.0, lambda: signal.raise_signal(signal.SIGINT))
    timer.daemon = True
    started = time.monotonic()
    timer.start()
    try:
        code = cli.main(
            [
                "--adapter",
                "ppra_epms",
                "--db",
                str(tmp_path / "unused.db"),
                "--storage-dir",
                str(tmp_path / "crawlee"),
                "--handler-timeout-minutes",
                "1",
            ]
        )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    output = capsys.readouterr().out

    assert code == 130
    assert "interrupted" in output
    assert elapsed < 30, f"Ctrl+C took {elapsed:.1f}s"
    assert _live_workers() == []
    assert _live_readers() == []


def test_sigint_sets_the_stop_event_and_restores_the_handler(cli) -> None:
    """A real SIGINT reaches the stop event; the handler is restored."""
    previous = signal.getsignal(signal.SIGINT)
    stop = threading.Event()

    with cli._sigint_watcher(stop):
        assert stop.is_set() is False
        threading.Timer(0.2, lambda: signal.raise_signal(signal.SIGINT)).start()
        deadline = time.monotonic() + 5
        while not stop.is_set() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert stop.is_set(), "the watcher did not see SIGINT"

    assert signal.getsignal(signal.SIGINT) is previous


def test_sigint_handler_is_restored_after_an_exceptional_exit(cli) -> None:
    previous = signal.getsignal(signal.SIGINT)

    with pytest.raises(RuntimeError, match="boom"):
        with cli._sigint_watcher(threading.Event()):
            raise RuntimeError("boom")

    assert signal.getsignal(signal.SIGINT) is previous


def test_second_sigint_forces_an_interrupt(cli) -> None:
    """The first press stops the crawl; the second one raises."""
    stop = threading.Event()

    with pytest.raises(KeyboardInterrupt):
        with cli._sigint_watcher(stop):
            signal.raise_signal(signal.SIGINT)
            assert stop.is_set() is True
            signal.raise_signal(signal.SIGINT)

    assert stop.is_set() is True


def test_cli_second_ctrl_c_returns_130_without_a_traceback(
    cli, monkeypatch, tmp_path, capsys
) -> None:
    """End-to-end second Ctrl+C: the CLI prints the stop line and exits 130.

    The crawl double waits for the stop event, then pretends cleanup is
    still running, so the second press always lands inside ``main``.
    """

    async def slow_crawl(*args, **kwargs):  # noqa: ANN002 - CLI call shape
        stop = kwargs["stop"]
        while not stop.is_set():
            await asyncio.sleep(0.02)
        await asyncio.sleep(1.2)  # cleanup still in progress
        return {
            "requests": 1,
            "summaries": [{"adapter": "ppra_epms", "status": "cancelled"}],
            "statistics": None,
            "unfinished": [],
            "post_crawl": None,
            "interrupted": True,
        }

    monkeypatch.setattr(cli, "crawl", slow_crawl)
    threading.Timer(0.3, lambda: signal.raise_signal(signal.SIGINT)).start()
    threading.Timer(0.6, lambda: signal.raise_signal(signal.SIGINT)).start()
    started = time.monotonic()
    code = cli.main(
        [
            "--offline",
            "--adapter",
            "ppra_epms",
            "--db",
            str(tmp_path / "unused.db"),
        ]
    )
    elapsed = time.monotonic() - started
    output = capsys.readouterr().out

    assert code == 130
    assert "interrupted" in output
    assert "Traceback" not in output
    assert elapsed < 10, f"second Ctrl+C took {elapsed:.1f}s"
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
