"""In-process runner for on-demand tender analyses.

The API starts one job for one tender and polls its stored status. The
runner is deliberately small: a single worker (one tender at a time),
one future per tender, and a fresh storage handle per run so the job
never shares the API's SQLite connection.

This is the interface Phase C can replace with a real queue: the API
only calls ``start``, ``is_running`` and ``shutdown``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from .errors import AnalysisCancelled
from .pipeline import analyze_opportunity
from .store import save_status

logger = logging.getLogger(__name__)

StorageFactory = Callable[[], Any]
Analyzer = Callable[..., dict[str, Any]]


class AnalysisJobs:
    """One single-worker executor for selected-tender analyses."""

    def __init__(
        self,
        storage_factory: StorageFactory,
        *,
        analyzer: Analyzer = analyze_opportunity,
        max_workers: int = 1,
    ) -> None:
        self._storage_factory = storage_factory
        self._analyzer = analyzer
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="tender-analysis"
        )
        self._lock = threading.Lock()
        self._futures: dict[int, Future[Any]] = {}
        self._cancel_events: dict[int, threading.Event] = {}

    def is_running(self, opportunity_id: int) -> bool:
        """True when a job for this tender is queued or still running."""
        with self._lock:
            future = self._futures.get(opportunity_id)
            return future is not None and not future.done()

    def start(self, opportunity_id: int, *, force: bool = False) -> bool:
        """Queue one run. False means a run is already active for this id."""
        with self._lock:
            future = self._futures.get(opportunity_id)
            if future is not None and not future.done():
                return False
            cancel_event = threading.Event()
            self._cancel_events[opportunity_id] = cancel_event
            self._futures[opportunity_id] = self._executor.submit(
                self._run, opportunity_id, force, cancel_event
            )
        return True

    def cancel(self, opportunity_id: int) -> bool:
        """Request cancellation. Queued work is removed; running work stops at a checkpoint."""
        with self._lock:
            event = self._cancel_events.get(opportunity_id)
            future = self._futures.get(opportunity_id)
            if event is None or future is None or future.done():
                return False
            event.set()
            return bool(future.cancel()) or True

    def _run(
        self,
        opportunity_id: int,
        force: bool,
        cancel_event: threading.Event,
    ) -> None:
        """Run one analysis and never let an exception escape the worker."""
        storage = self._storage_factory()
        try:
            self._analyzer(
                storage,
                opportunity_id,
                force=force,
                cancel_event=cancel_event,
            )
        except AnalysisCancelled:
            save_status(
                storage,
                opportunity_id,
                status="cancelled",
                stage="cancelled",
                error_message="cancelled by user",
            )
        except Exception as exc:  # noqa: BLE001 - report, never crash the worker
            logger.exception("tender analysis failed for %s", opportunity_id)
            try:
                save_status(
                    storage,
                    opportunity_id,
                    status="failed",
                    stage=None,
                    error_message=f"{type(exc).__name__}: {exc}"[:500],
                )
            except Exception:  # noqa: BLE001 - storage failure is logged only
                logger.exception("could not store failure for %s", opportunity_id)
        finally:
            with self._lock:
                self._cancel_events.pop(opportunity_id, None)
            try:
                storage.close()
            except Exception:  # noqa: BLE001 - close is best effort
                logger.warning("could not close analysis storage", exc_info=True)

    def shutdown(self) -> None:
        """Stop the executor without waiting for a running fetch."""
        self._executor.shutdown(wait=False, cancel_futures=True)
