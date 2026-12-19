"""Stage 2 background worker: process queued tenders in batches.

The worker never writes document files. For each tender it calls the
existing on-demand pipeline (:func:`analysis.pipeline.analyze_opportunity`),
which keeps each downloaded body in memory, extracts text, stores only
chunks/hashes/text and deletes the body as soon as the function returns.
This module adds the batch machinery around it:

* reads the lifecycle queue created in step 1 (priority first, stale
  claims reclaimable after ``stale_seconds``);
* claims each row atomically before starting work, so several workers
  can run against the same database without double-processing;
* runs up to ``max_workers`` tenders concurrently, with one
  :class:`~http_client.PoliteClient` **per domain** so the configured
  delay is shared by all requests to that portal;
* maps the pipeline report onto ``parsed`` / ``embedded`` / ``failed``
  and writes one per-document status, so a single broken attachment
  leaves the tender usable instead of failing the whole batch.

Robots.txt, the identifying User-Agent and retry/backoff stay inside
PoliteClient; this module does not bypass them. Nothing here is invoked
by the read-only Vercel API - it is a separate long-running process.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable

from analysis.config import AnalysisSettings
from analysis.pipeline import analyze_opportunity
from http_client import PoliteClient

logger = logging.getLogger("tenderscout.processing_worker")

#: Environment knobs (see .env.example). Delays are seconds, not rates.
DEFAULT_DELAY_SECONDS = 2.5
MIN_DELAY_SECONDS = 1.0
DEFAULT_MAX_WORKERS = 8
MIN_MAX_WORKERS = 8
MAX_MAX_WORKERS = 15
DEFAULT_STALE_SECONDS = 900
DEFAULT_POLL_SECONDS = 30.0


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw not in (None, "") else default
    except ValueError:
        return default


@dataclass(frozen=True)
class WorkerSettings:
    """Configuration for one worker process."""

    #: Minimum seconds between two requests to the same domain. Values
    #: below 1.0 are clamped: a faster worker would not be polite.
    delay_seconds: float = DEFAULT_DELAY_SECONDS
    #: Concurrent tenders (8-15). Each domain still serialises requests.
    max_workers: int = DEFAULT_MAX_WORKERS
    #: A ``scraping`` claim older than this may be reclaimed after a crash.
    stale_seconds: int = DEFAULT_STALE_SECONDS
    #: Seconds between queue polls in continuous mode.
    poll_seconds: float = DEFAULT_POLL_SECONDS
    #: Tenders processed per run (0 = drain the queue).
    max_tenders: int = 0
    #: Optional source-name filter.
    sources: tuple[str, ...] = ()
    #: OCR scanned pages (needs the optional Tesseract stack).
    use_ocr: bool = True

    @classmethod
    def from_env(cls) -> "WorkerSettings":
        delay = _env_float("TENDERSCOUT_FETCH_DELAY", DEFAULT_DELAY_SECONDS)
        delay = max(MIN_DELAY_SECONDS, min(30.0, delay))
        workers = _env_int("TENDERSCOUT_WORKERS", DEFAULT_MAX_WORKERS)
        workers = max(MIN_MAX_WORKERS, min(MAX_MAX_WORKERS, workers))
        sources = tuple(
            part.strip()
            for part in os.environ.get("TENDERSCOUT_WORKER_SOURCES", "").split(",")
            if part.strip()
        )
        return cls(
            delay_seconds=delay,
            max_workers=workers,
            stale_seconds=_env_int("TENDERSCOUT_WORKER_STALE_SECONDS", DEFAULT_STALE_SECONDS),
            poll_seconds=max(1.0, _env_float("TENDERSCOUT_WORKER_POLL", DEFAULT_POLL_SECONDS)),
            max_tenders=max(0, _env_int("TENDERSCOUT_WORKER_MAX", 0)),
            sources=sources,
            use_ocr=os.environ.get("TENDERSCOUT_WORKER_OCR", "1").strip().lower()
            not in ("0", "false", "no", "off"),
        )


@dataclass
class WorkerReport:
    """Counts for one worker run (one line of structured logging)."""

    claimed: int = 0
    parsed: int = 0
    embedded: int = 0
    failed: int = 0
    skipped: int = 0
    documents_ok: int = 0
    documents_failed: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        data = {key: value for key, value in vars(self).items() if key != "errors"}
        data["error_count"] = len(self.errors)
        return data


StorageFactory = Callable[[], Any]
Analyzer = Callable[..., dict[str, Any]]
ClientFactory = Callable[[], Any]


class DomainClients:
    """One polite client per domain, created lazily and reused.

    Each client keeps its own delay clock. All requests to a portal go
    through the same instance, so concurrent tenders cannot defeat the
    per-domain delay.
    """

    def __init__(
        self,
        settings: WorkerSettings,
        *,
        client_factory: Callable[[float], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.client_factory = client_factory or (lambda delay: PoliteClient(delay=delay))
        self._clients: dict[str, Any] = {}
        self._lock = threading.Lock()

    def client_for(self, url: str) -> Any:
        from urllib.parse import urlsplit

        host = (urlsplit(url).hostname or "default").lower()
        with self._lock:
            client = self._clients.get(host)
            if client is None:
                client = self.client_factory(self.settings.delay_seconds)
                self._clients[host] = client
            return client


def _terminal_status(result: dict[str, Any]) -> str:
    """Map an analysis report to the step-1 lifecycle vocabulary."""
    if str(result.get("status")) == "failed":
        return "failed"
    documents = result.get("documents") or []
    if any(doc.get("embedded") for doc in documents if isinstance(doc, dict)):
        return "embedded"
    return "parsed"


def process_one(
    storage: Any,
    tender: dict[str, Any],
    *,
    settings: WorkerSettings,
    analyzer: Analyzer = analyze_opportunity,
    client: Any,
    adapter: Any = None,
    stale_before: str | None = None,
) -> str:
    """Claim, analyse and finalise one tender. Never raises.

    Returns one of ``claimed`` (done), ``skipped`` (another worker owns
    it) or ``failed``. All exceptions are stored as a failed lifecycle
    row so the worker survives one bad tender.
    """
    tender_id = int(tender["id"])
    if stale_before is None:
        from datetime import datetime, timedelta, timezone

        stale_before = (
            datetime.now(timezone.utc) - timedelta(seconds=settings.stale_seconds)
        ).isoformat()
    if not storage.claim_tender_processing(tender_id, stale_before=stale_before):
        return "skipped"

    try:
        result = analyzer(
            storage,
            tender_id,
            client=client,
            adapter=adapter,
            settings=AnalysisSettings.from_env(),
            use_ocr=settings.use_ocr,
        )
        status = _terminal_status(result)
        reason = str(result.get("error") or "")[:500] or None if status == "failed" else None
        storage.mark_tender_processing(tender_id, status, failure_reason=reason)

        # One bad attachment is a per-document failure, not a tender failure.
        stored = {str(doc.get("url")): int(doc["id"]) for doc in storage.get_documents(tender_id)}
        for doc in result.get("documents") or []:
            if not isinstance(doc, dict):
                continue
            document_id = stored.get(str(doc.get("url")))
            if document_id is None:
                continue
            doc_ok = str(doc.get("status")) == "ok" and str(
                doc.get("extraction_status", "ok")
            ).startswith("ok")
            storage.mark_document_processing(
                document_id,
                "ok" if doc_ok else "failed",
                reason=str(doc.get("status_reason") or doc.get("extraction_reason") or "")[:500]
                or None,
                extracted_content_hash=doc.get("content_hash"),
            )
        logger.info(
            "tender processed",
            extra={
                "opportunity_id": tender_id,
                "status": status,
                "documents": len(result.get("documents") or []),
            },
        )
        return "failed" if status == "failed" else "claimed"
    except Exception as exc:  # noqa: BLE001 - one tender must not kill the worker
        logger.exception("tender processing crashed", extra={"opportunity_id": tender_id})
        try:
            storage.mark_tender_processing(
                tender_id, "failed", failure_reason=f"{type(exc).__name__}: {exc}"[:500]
            )
        except Exception:  # noqa: BLE001 - storage failure is logged only
            logger.exception("could not store tender failure", extra={"opportunity_id": tender_id})
        return "failed"


def run_batch(
    storage_factory: StorageFactory,
    *,
    settings: WorkerSettings | None = None,
    analyzer: Analyzer = analyze_opportunity,
    clients: DomainClients | None = None,
) -> WorkerReport:
    """Process the current queue once and return counters.

    ``storage_factory`` must return a fresh storage handle per call; that
    keeps SQLite and Postgres connections thread-confined.
    """
    settings = settings or WorkerSettings.from_env()
    clients = clients or DomainClients(settings)
    report = WorkerReport()
    storage = storage_factory()
    try:
        tenders = storage.list_tenders_for_processing(
            settings.max_tenders,
            statuses=("pending", "scraping"),
            source_name=settings.sources[0] if len(settings.sources) == 1 else None,
        )
    finally:
        close = getattr(storage, "close", None)
        if close is not None:
            close()
    if settings.sources:
        tenders = [row for row in tenders if row.get("source_name") in settings.sources]

    def work(tender: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        row_storage = storage_factory()
        try:
            url = str(tender.get("source_url") or "")
            client = clients.client_for(url)
            adapter = None
            from analysis.pipeline import adapter_for

            adapter = adapter_for(tender.get("source_name"))
            from datetime import datetime, timedelta, timezone

            stale_before = (
                datetime.now(timezone.utc) - timedelta(seconds=settings.stale_seconds)
            ).isoformat()
            result = process_one(
                row_storage,
                tender,
                settings=settings,
                analyzer=analyzer,
                client=client,
                adapter=adapter,
                stale_before=stale_before,
            )
            return result, None
        except Exception as exc:  # noqa: BLE001 - defensive factory error
            return "failed", {type(exc).__name__: str(exc)}
        finally:
            close = getattr(row_storage, "close", None)
            if close is not None:
                close()

    with ThreadPoolExecutor(
        max_workers=settings.max_workers, thread_name_prefix="tender-worker"
    ) as executor:
        futures = {executor.submit(work, row): row for row in tenders}
        for future in as_completed(futures):
            outcome, error = future.result()
            if outcome == "skipped":
                report.skipped += 1
            elif outcome == "failed":
                report.failed += 1
                if error:
                    report.errors.append(f"{error}")
            else:
                report.claimed += 1
    logger.info("worker batch finished", extra=report.as_dict())
    return report


def run_forever(
    storage_factory: StorageFactory,
    *,
    settings: WorkerSettings | None = None,
    analyzer: Analyzer = analyze_opportunity,
    sleep: Callable[[float], None] = time.sleep,
    stop: Callable[[], bool] = lambda: False,
) -> list[WorkerReport]:
    """Poll the queue until ``stop()`` returns True; used by the CLI."""
    settings = settings or WorkerSettings.from_env()
    reports: list[WorkerReport] = []
    clients = DomainClients(settings)
    while not stop():
        report = run_batch(storage_factory, settings=settings, analyzer=analyzer, clients=clients)
        reports.append(report)
        if report.claimed == 0 and report.failed == 0:
            sleep(settings.poll_seconds)
    return reports
