"""POSIX-only tests for the isolated Crawlee worker lifecycle.

The parent kills a timed-out source with ``killpg`` on the worker's own
process group, so it depends on the worker calling ``setsid``. Windows
uses ``taskkill /PID ... /T`` instead and skips every test here.

These tests start real ``spawn`` children and a real ``sleep`` grandchild,
so they assert the operating system's behaviour, not a mock's. Every test
kills what it started, even when an assertion fails: a leaked ``sleep``
would otherwise outlive the suite.
"""

from __future__ import annotations

import multiprocessing
import os
import pickle
import signal
import struct
import subprocess
import threading
import time
from datetime import timedelta

import pytest
from adapters.ppra_epms import PPRAEpmsAdapter
from crawl import runner, worker

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="POSIX process groups only; Windows uses taskkill /T",
)

#: How long the probe processes stay alive when nobody kills them.
LINGER_SECONDS = 300


def _alive(pid: int) -> bool:
    """Whether ``pid`` still exists (a zombie still counts as existing)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - not expected for own children
        return True
    return True


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    """Poll until ``pid`` is gone, or give up after ``timeout``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


def _spawn(target):
    """Start one probe child in a one-way pipe, like the real runner."""
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(
        target=target,
        args=(child,),
        name="tenderscout-posix-probe",
        daemon=True,
    )
    process.start()
    child.close()
    return process, parent


def _kill(process) -> None:
    """Terminate a probe child for the cleanup path; never raises."""
    if process.is_alive():
        try:
            process.kill()
        except OSError:  # pragma: no cover - already gone
            pass
    try:
        process.join(5)
    except (AssertionError, ValueError):  # pragma: no cover - defensive
        pass


def _session_probe(connection) -> None:
    """Become a session leader, report the ids, then wait to be killed."""
    worker._become_session_leader()
    connection.send(
        {
            "pid": os.getpid(),
            "sid": os.getsid(0),
            "pgid": os.getpgid(0),
        }
    )
    time.sleep(LINGER_SECONDS)


def _tree_probe(connection) -> None:
    """Become a session leader, start a grandchild, report both ids."""
    worker._become_session_leader()
    grandchild = subprocess.Popen(["sleep", str(LINGER_SECONDS)])
    connection.send(
        {
            "pid": os.getpid(),
            "sid": os.getsid(0),
            "pgid": os.getpgid(0),
            "grandchild": grandchild.pid,
        }
    )
    time.sleep(LINGER_SECONDS)


class GrandchildAdapter(PPRAEpmsAdapter):
    """Start a long ``sleep``, publish its pid, then wait to be killed."""

    def run(self, *args, **kwargs):  # pragma: no cover - runs in a child
        grandchild = subprocess.Popen(["sleep", str(LINGER_SECONDS)])
        with open(os.environ["TENDERSCOUT_POSIX_PID_FILE"], "w") as handle:
            handle.write(str(grandchild.pid))
        time.sleep(LINGER_SECONDS)


def _partial_writer(connection) -> None:
    """Send a length header plus a partial pickle body, then stall.

    ``Connection.recv`` reads the 4-byte header, expects the whole body
    and blocks. This is the real POSIX stalled-read case.
    """
    payload = pickle.dumps({"kind": "ok", "summary": {}})
    os.write(connection.fileno(), struct.pack("!i", len(payload)) + payload[:4])
    time.sleep(LINGER_SECONDS)


def test_worker_becomes_a_session_leader() -> None:
    """The worker owns its session and process group (F2)."""
    process, parent = _spawn(_session_probe)
    try:
        assert parent.poll(15), "probe did not report its process ids"
        info = parent.recv()
        assert info["pid"] == process.pid
        assert info["sid"] == info["pid"]
        assert info["pgid"] == info["pid"]
        # The parent must stay outside the worker's session, or killpg
        # would signal the caller's own group.
        assert os.getsid(0) != info["sid"]
    finally:
        _kill(process)
        parent.close()


def test_terminate_kills_the_worker_and_its_grandchild() -> None:
    """Cleanup reaches descendants and only the worker's own group (F2)."""
    process, parent = _spawn(_tree_probe)
    grandchild: int | None = None
    try:
        assert parent.poll(15), "probe did not report its process ids"
        info = parent.recv()
        grandchild = info["grandchild"]
        assert _alive(grandchild), "the probe's grandchild did not start"

        runner._terminate(process)

        assert process.exitcode is not None, "the worker was not reaped"
        assert _wait_dead(info["pid"]), "the worker is still alive"
        assert _wait_dead(grandchild), "the grandchild outlived the worker"
    finally:
        _kill(process)
        if grandchild is not None and _alive(grandchild):
            os.kill(grandchild, signal.SIGKILL)
        parent.close()


def test_cancel_kills_the_worker_grandchild(tmp_path, monkeypatch) -> None:
    """An operator stop still cleans up the whole worker tree (F2)."""
    pid_file = tmp_path / "grandchild.pid"
    monkeypatch.setenv("TENDERSCOUT_POSIX_PID_FILE", str(pid_file))
    stop = threading.Event()
    grandchild: int | None = None
    parent_session = os.getsid(0)

    def _stop_once_the_grandchild_runs() -> None:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.05)
        stop.set()

    thread = threading.Thread(target=_stop_once_the_grandchild_runs, daemon=True)
    thread.start()
    try:
        envelope = runner._run_source_process(
            "ppra_epms",
            timedelta(seconds=30),
            {
                "adapters": {"ppra_epms": GrandchildAdapter},
                "db_path": str(tmp_path / "unused.db"),
                "offline": False,
                "enrich_details": False,
                "enrich_limit": None,
                "post_source": None,
            },
            stop,
        )

        assert envelope["kind"] == "cancelled"
        assert pid_file.exists(), "the adapter never started its grandchild"
        grandchild = int(pid_file.read_text())
        assert _wait_dead(grandchild), "the grandchild outlived the cancelled worker"
        # The parent kept its own session and process group.
        assert os.getsid(0) == parent_session
    finally:
        stop.set()
        thread.join(5)
        if grandchild is not None and _alive(grandchild):
            os.kill(grandchild, signal.SIGKILL)


def test_partial_pickle_message_is_bounded_and_reader_released() -> None:
    """A stalled POSIX pipe respects the deadline and frees the reader (F1)."""
    process, parent = _spawn(_partial_writer)
    reader = None
    try:
        started = time.monotonic()
        with pytest.raises(runner._PipeReceiveTimeout) as caught:
            runner._receive_message(parent, time.monotonic() + 0.5)
        reader = caught.value.reader
        assert time.monotonic() - started < 5
        assert reader.is_alive(), "the reader should hold the blocked recv"
    finally:
        # Killing the writer closes the write end and releases the reader.
        _kill(process)
        if reader is not None:
            reader.join(5)
        parent.close()
    assert reader is not None
    assert not reader.is_alive(), "the abandoned reader was not released"
