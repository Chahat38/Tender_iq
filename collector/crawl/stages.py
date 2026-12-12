"""Production post-collection stages for the opt-in Crawlee scheduler.

The execution order deliberately mirrors ``collector/main.py`` so a
Crawlee run can produce the same state as the sequential collector:

* after **every source**: dedup -> AI -> alerts -> optional prune ->
  search-index warning;
* **once after the queue**: taxonomy backfill -> final prune + index
  rebuild -> optional document download.

Nothing here replaces the sequential implementation. The functions
called are the exact production functions (``dedup.run``,
``ai.run_analysis``, ``alerts.run``, ``storage.prune_expired``,
``taxonomy.backfill`` and ``documents.download_documents``); this module
only sequences them and captures per-stage reports.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ai
from ai import run_analysis
from alerts import run as run_alerts
from dedup import run as run_dedup
from documents import DOCUMENTS_DIR, download_documents, ocr_pdf_page
from search import SearchIndex
from storage import Storage, open_storage
from taxonomy import backfill as backfill_taxonomy

LOGGER = logging.getLogger("tenderscout.crawl.stages")

#: Per-source stages, in the same order as ``main.main`` collection mode.
PER_SOURCE_ORDER = ("dedup", "ai", "alerts", "prune_expired")

#: Post-queue stages, in the same order as the daily workflow.
POST_CRAWL_ORDER = ("backfill_taxonomy", "final_prune", "documents")

class UnsupportedBackendError(RuntimeError):
    """Raised when a SQLite-only stage is requested on another backend."""


@dataclass(frozen=True)
class PostSourceStages:
    """Which stages run after each source's collection."""

    dedup: bool = False
    ai: bool = False
    alerts: bool = False
    prune_expired: bool = False

    def any_enabled(self) -> bool:
        return any(
            (
                self.dedup,
                self.ai,
                self.alerts,
                self.prune_expired,
            )
        )


@dataclass(frozen=True)
class PostCrawlStages:
    """Which stages run once after every queued source has finished."""

    backfill_taxonomy: bool = False
    final_prune: bool = False
    documents: bool = False
    docs_limit: int = 0
    docs_dir: str | None = None
    docs_source: str | None = None
    docs_retry_failed: bool = False
    docs_ocr: bool = False

    def __post_init__(self) -> None:
        if self.docs_limit < 0:
            raise ValueError("docs_limit must be greater than or equal to zero")

    def any_enabled(self) -> bool:
        return any((self.backfill_taxonomy, self.final_prune, self.documents))


def _llm_enabled() -> bool:
    """Whether the AI stage would call an external LLM right now."""
    return ai.llm_settings() is not None


def build_manifest(
    post_source: PostSourceStages | None,
    post_crawl: PostCrawlStages | None,
    *,
    llm_enabled: bool | None = None,
    enrich_details: bool = False,
    enrich_limit: int | None = None,
    generic_detail: bool = False,
    offline: bool = False,
) -> list[dict[str, Any]]:
    """Return the exact, ordered stage plan that will execute.

    Disabled stages are included so logs show the complete production
    lifecycle and which parts were intentionally left off. The collection
    entry also records enrichment settings, because they change the
    resulting database state as much as the post-collection stages do.
    """
    source = post_source or PostSourceStages()
    crawl = post_crawl or PostCrawlStages()
    if llm_enabled is None:
        llm_enabled = _llm_enabled()

    if enrich_details:
        enrich = (
            "enrich_details on"
            + (
                f" (limit={enrich_limit})"
                if enrich_limit is not None
                else " (adapter default)"
            )
        )
    else:
        enrich = "enrich_details off"
    if generic_detail:
        enrich += "; generic_detail on (adapters without a detail parser)"
    collect_detail = (
        "compliance gate + adapter + fetch log; "
        f"{enrich}; mode={'offline' if offline else 'online'}"
    )

    manifest: list[dict[str, Any]] = [
        {
            "order": 1,
            "scope": "per_source",
            "stage": "collect",
            "enabled": True,
            "detail": collect_detail,
        },
        {
            "order": 2,
            "scope": "per_source",
            "stage": "dedup",
            "enabled": source.dedup,
            "detail": "dedup.run",
        },
        {
            "order": 3,
            "scope": "per_source",
            "stage": "ai",
            "enabled": source.ai,
            "detail": (
                "run_analysis (llm enabled)"
                if llm_enabled
                else "run_analysis (deterministic)"
            ),
        },
        {
            "order": 4,
            "scope": "per_source",
            "stage": "alerts",
            "enabled": source.alerts,
            "detail": "alerts.run",
        },
        {
            "order": 5,
            "scope": "per_source",
            "stage": "prune_expired",
            "enabled": source.prune_expired,
            "detail": "prune_expired + FTS rebuild when rows removed",
        },
        {
            "order": 6,
            "scope": "after_queue",
            "stage": "backfill_taxonomy",
            "enabled": crawl.backfill_taxonomy,
            "detail": "taxonomy.backfill",
        },
        {
            "order": 7,
            "scope": "after_queue",
            "stage": "final_prune",
            "enabled": crawl.final_prune,
            "detail": "prune_expired + unconditional FTS rebuild",
        },
        {
            "order": 8,
            "scope": "after_queue",
            "stage": "documents",
            "enabled": crawl.documents,
            "detail": (
                f"download_documents (limit={crawl.docs_limit})"
                if crawl.documents
                else "download_documents"
            ),
        },
    ]
    return manifest


def _index_sync_warning(storage: Any) -> str | None:
    """Mirror ``main._warn_if_index_out_of_sync`` without printing.

    Returns the message (without the ``warning: `` prefix) so the CLI can
    print it exactly once, or ``None`` when the index is in sync.
    """
    if not isinstance(storage, Storage):
        return None
    try:
        indexed = SearchIndex(storage).indexed_doc_count()
        stored = storage.count_opportunities()
    except (RuntimeError, sqlite3.DatabaseError) as exc:
        return (
            f"could not check the search index ({exc}); "
            "full-text search may be unavailable."
        )
    except Exception as exc:  # noqa: BLE001 - advisory check must never fail a run
        LOGGER.warning("could not check the search index", exc_info=True)
        return f"could not check the search index ({exc}); check it manually."
    if indexed != stored:
        return (
            f"search index covers {indexed} of {stored} stored "
            "opportunity(s); run: python collector/main.py --rebuild-index"
        )
    return None


def _prune_expired(storage: Any) -> dict[str, Any]:
    """Prune expired rows and rebuild the SQLite index only when needed."""
    if not isinstance(storage, Storage):
        raise UnsupportedBackendError(
            "per-source prune_expired requires the SQLite backend "
            "(unset DATABASE_URL; Postgres has no prune_expired support)"
        )
    removed = storage.prune_expired()
    indexed: int | None = None
    index_error: str | None = None
    if removed:
        try:
            indexed = SearchIndex(storage).rebuild()
        except (RuntimeError, sqlite3.DatabaseError) as exc:
            # ``main.py`` treats an index rebuild problem as a warning:
            # the prune itself succeeded and must not be rolled back.
            index_error = str(exc)
            LOGGER.warning("could not rebuild the search index (%s)", exc)
    return {"removed": removed, "indexed": indexed, "index_error": index_error}


def _run_source_stage(storage: Any, stage: str) -> dict[str, Any]:
    if stage == "dedup":
        return run_dedup(storage)
    if stage == "ai":
        return run_analysis(storage)
    if stage == "alerts":
        return run_alerts(storage)
    if stage == "prune_expired":
        return _prune_expired(storage)
    raise ValueError(f"unknown per-source stage {stage!r}")


def run_post_source(
    storage: Any, stages: PostSourceStages
) -> dict[str, Any]:
    """Run the enabled per-source stages on one open storage connection.

    On the first failure the remaining stages are marked ``skipped``,
    matching a sequential process crash: ``main.py`` never reaches the
    later stages for that source, and the workflow continues with the
    next adapter.
    """
    reports: list[dict[str, Any]] = []
    ok = True
    for stage in PER_SOURCE_ORDER:
        enabled = bool(getattr(stages, stage))
        if not enabled:
            reports.append({"stage": stage, "status": "off"})
            continue
        if not ok:
            reports.append(
                {
                    "stage": stage,
                    "status": "skipped",
                    "reason": "an earlier stage failed",
                }
            )
            continue
        try:
            report = _run_source_stage(storage, stage)
        except Exception as exc:  # noqa: BLE001 - report, then stop this source
            ok = False
            error = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("per-source stage %s failed", stage)
            reports.append(
                {"stage": stage, "status": "error", "error": error}
            )
        else:
            reports.append({"stage": stage, "status": "ok", "report": report})

    warning = None
    if ok:
        try:
            warning = _index_sync_warning(storage)
        except Exception as exc:  # noqa: BLE001 - advisory check must not abort
            LOGGER.warning("could not check the search index", exc_info=True)
            warning = f"could not check the search index ({exc}); check it manually."
    return {"ok": ok, "stages": reports, "index_warning": warning}


def _run_post_crawl_stage(
    storage: Any, stages: PostCrawlStages, stage: str
) -> dict[str, Any]:
    if stage == "backfill_taxonomy":
        return {"updated": backfill_taxonomy(storage)}
    if stage == "final_prune":
        if not isinstance(storage, Storage):
            raise UnsupportedBackendError(
                "final prune requires the SQLite backend "
                "(unset DATABASE_URL; Postgres has no prune_expired support)"
            )
        removed = storage.prune_expired()
        indexed = 0
        try:
            indexed = SearchIndex(storage).rebuild()
        except (RuntimeError, sqlite3.DatabaseError) as exc:
            LOGGER.warning("could not rebuild the search index (%s)", exc)
        return {"removed": removed, "indexed": indexed}
    if stage == "documents":
        ocr = ocr_pdf_page if stages.docs_ocr else None
        configured_dir = stages.docs_dir or os.environ.get(
            "TENDERSCOUT_DOCUMENTS_DIR"
        )
        documents_dir = (
            Path(configured_dir) if configured_dir else DOCUMENTS_DIR
        )
        return download_documents(
            storage,
            documents_dir=documents_dir,
            limit=stages.docs_limit,
            retry_failed=stages.docs_retry_failed,
            ocr=ocr,
            source_name=stages.docs_source,
        )
    raise ValueError(f"unknown post-crawl stage {stage!r}")


def run_post_crawl(
    db_path: str, stages: PostCrawlStages
) -> dict[str, Any]:
    """Run the post-queue stages once, in production-workflow order.

    Failure semantics mirror ``collect.yml``:

    * taxonomy backfill and document fetch are best-effort
      (``|| true`` in the workflow), so their errors are reported and
      mark the run ``degraded`` but do not block later stages or fail the
      run;
    * final prune is a blocking step: if it fails, documents are skipped
      and the run reports failure.
    """
    if not stages.any_enabled():
        return {"ok": True, "degraded": False, "stages": []}

    try:
        storage = open_storage(db_path)
    except Exception as exc:  # noqa: BLE001 - report instead of crashing
        error = f"{type(exc).__name__}: {exc}"
        LOGGER.exception("post-crawl storage could not be opened")
        return {
            "ok": False,
            "degraded": False,
            "stages": [
                {
                    "stage": "open_storage",
                    "status": "error",
                    "blocking": True,
                    "error": error,
                }
            ],
        }

    reports: list[dict[str, Any]] = []
    blocking_failed = False
    degraded = False
    try:
        for stage in POST_CRAWL_ORDER:
            enabled = bool(getattr(stages, stage))
            if not enabled:
                reports.append({"stage": stage, "status": "off"})
                continue
            if blocking_failed:
                reports.append(
                    {
                        "stage": stage,
                        "status": "skipped",
                        "reason": "final prune failed",
                    }
                )
                continue
            try:
                report = _run_post_crawl_stage(storage, stages, stage)
            except Exception as exc:  # noqa: BLE001 - report per stage
                error = f"{type(exc).__name__}: {exc}"
                blocking = stage == "final_prune"
                LOGGER.exception("post-crawl stage %s failed", stage)
                reports.append(
                    {
                        "stage": stage,
                        "status": "error",
                        "blocking": blocking,
                        "error": error,
                    }
                )
                if blocking:
                    blocking_failed = True
                else:
                    degraded = True
            else:
                reports.append({"stage": stage, "status": "ok", "report": report})
    finally:
        storage.close()

    return {
        "ok": not blocking_failed,
        "degraded": degraded,
        "stages": reports,
    }
