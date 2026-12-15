#!/usr/bin/env python3
"""Resumable full EPADS on-demand sweep.

Drives the existing Analyze API for every EPADS tender in a local or
staging SQLite copy. The original database is only read to build the
inventory. Each tender gets a persistent record, an explicit final
status and verification checks:

* source page and document fetch/extraction/chunk counts (staging DB);
* stored analysis, status and documents (Analyze API);
* RAG retrieval and citations (Chat API);
* missing-answer behaviour (Chat API);
* cache revisit with no new model call or chunk replacement.

Checkpoint after every tender in a JSONL file next to the inventory, so
the run can stop at any time and continue with ``--resume``. No API key
is printed or written to the inventory or report.

Example:
    python collector/scripts/epads_full_test.py --workers 2 \
        --db var/epads-full.db --inventory var/epads-test-inventory.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[2]
COLLECTOR = ROOT / "collector"

ABSENT_QUESTION = (
    "What is the orbital inclination of the secret lunar spacecraft "
    "prototype ZX-9941?"
)

NOT_FOUND = "Not found in accessible source documents."

FULLY_TESTED = "fully_tested"
SOURCE_PAGE_FAILED = "source_page_failed"
NO_DOCUMENTS = "no_documents_available"
EXTRACTION_FAILED = "document_extraction_failed"
EMBEDDING_FAILED = "embedding_failed"
GEMINI_FAILED = "gemini_analysis_failed"
CHAT_FAILED = "chat_rag_verification_failed"
MANUAL_REVIEW = "requires_manual_review"
PENDING = "pending"
IN_PROGRESS = "in_progress"

FINAL_STATUSES = (
    FULLY_TESTED,
    SOURCE_PAGE_FAILED,
    NO_DOCUMENTS,
    EXTRACTION_FAILED,
    EMBEDDING_FAILED,
    GEMINI_FAILED,
    CHAT_FAILED,
    MANUAL_REVIEW,
)

TRANSIENT_RE = re.compile(
    r"timeout|timed out|connection|reset|temporar|HTTP 5\d\d|HTTP 429|"
    r"unavailable|RemoteDisconnected|ChunkedEncoding|Read timed out",
    re.I,
)

STOPWORDS = frozenset(
    "the a an and or of to in for on at by with from this that is are was "
    "were be been being as it its".split()
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db_conn(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# HTTP client for the local Analyze API
# ---------------------------------------------------------------------------


class ApiError(RuntimeError):
    pass


class ApiHttpError(ApiError):
    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class Api:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        import requests

        self._session = requests.Session()
        self._session.trust_env = False

    def _call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        try:
            response = self._session.request(
                method, self.base + path, json=payload, timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001 - transport failure is reported
            raise ApiError(f"{type(exc).__name__}: {exc}") from exc
        try:
            body = response.json()
        except ValueError:
            body = {"detail": response.text[:300]}
        if response.status_code >= 400:
            detail = body.get("detail") if isinstance(body, dict) else str(body)
            raise ApiHttpError(response.status_code, detail)
        return body if isinstance(body, dict) else {"value": body}

    def health(self) -> dict[str, Any]:
        return self._call("GET", "/health", timeout=5)

    def start_analysis(self, opportunity_id: int) -> dict[str, Any]:
        return self._call(
            "POST",
            f"/opportunities/{opportunity_id}/analysis",
            {"force": False},
        )

    def run_status(self, opportunity_id: int) -> dict[str, Any]:
        return self._call(
            "GET", f"/opportunities/{opportunity_id}/analysis/run", timeout=60
        )

    def documents(self, opportunity_id: int) -> dict[str, Any]:
        return self._call("GET", f"/opportunities/{opportunity_id}/documents")

    def chat(self, opportunity_id: int, question: str) -> dict[str, Any]:
        return self._call(
            "POST",
            f"/opportunities/{opportunity_id}/chat",
            {"question": question},
            timeout=240,
        )


def wait_for_api(api: Api, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            health = api.health()
            if health.get("status") == "ok":
                return
        except Exception as exc:  # noqa: BLE001 - retry until the deadline
            last_error = exc
        time.sleep(1.0)
    raise RuntimeError(f"API did not become healthy: {last_error}")


# ---------------------------------------------------------------------------
# Inventory and database reads
# ---------------------------------------------------------------------------


def read_epads(source_db: Path) -> list[dict[str, Any]]:
    with db_conn(source_db) as conn:
        rows = conn.execute(
            "SELECT id, external_id, source_url, title FROM opportunities "
            "WHERE source_name = 'EPADS' ORDER BY id"
        ).fetchall()
    return [dict(row) for row in rows]


def prepare_staging_db(source_db: Path, staging_db: Path) -> None:
    if not staging_db.exists():
        staging_db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_db, staging_db)
    conn = sqlite3.connect(str(staging_db), timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.commit()
    finally:
        conn.close()


class Inventory:
    """Persistent inventory with an append-only per-tender checkpoint."""

    def __init__(
        self,
        path: Path,
        tenders: dict[str, dict[str, Any]],
        meta: dict[str, Any],
    ) -> None:
        self.path = path
        self.checkpoint = path.with_suffix(".jsonl")
        self.tenders = tenders
        self.meta = meta
        self._lock = threading.Lock()
        self._since_snapshot = 0

    @classmethod
    def load(
        cls,
        path: Path,
        epads: list[dict[str, Any]],
        source_db: Path,
        staging_db: Path,
    ) -> "Inventory":
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                raw = {}
            tenders = raw.get("tenders") if isinstance(raw, dict) else {}
            meta = {
                key: value
                for key, value in (raw.items() if isinstance(raw, dict) else [])
                if key != "tenders"
            }
        else:
            tenders, meta = {}, {}
        if not isinstance(tenders, dict):
            tenders = {}
        meta.update(
            {
                "inventory": str(path),
                "source_db": str(source_db),
                "staging_db": str(staging_db),
                "total_epads": len(epads),
                "updated_at": now_iso(),
            }
        )
        for row in epads:
            key = str(row["id"])
            entry = tenders.get(key)
            if not isinstance(entry, dict):
                entry = {
                    "id": int(row["id"]),
                    "status": PENDING,
                    "attempts": 0,
                }
                tenders[key] = entry
            entry["external_id"] = row.get("external_id")
            entry["source_url"] = row.get("source_url")
            entry["title"] = row.get("title")
            entry.setdefault("status", PENDING)
            entry.setdefault("attempts", 0)

        inventory = cls(path, tenders, meta)
        inventory._replay_checkpoint()
        return inventory

    def _replay_checkpoint(self) -> None:
        if not self.checkpoint.exists():
            return
        for line in self.checkpoint.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and "id" in entry:
                self.tenders[str(entry["id"])] = entry

    def update(self, opportunity_id: int, entry: dict[str, Any]) -> None:
        with self._lock:
            self.tenders[str(opportunity_id)] = entry
            self.checkpoint.parent.mkdir(parents=True, exist_ok=True)
            with self.checkpoint.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                handle.flush()
            self._since_snapshot += 1
            if self._since_snapshot >= 10:
                self._snapshot_locked()

    def _snapshot_locked(self) -> None:
        self.meta["updated_at"] = now_iso()
        payload = {"meta": self.meta, "tenders": self.tenders}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(tmp, self.path)
        self._since_snapshot = 0

    def snapshot(self) -> None:
        with self._lock:
            self._snapshot_locked()


def db_counts(db_path: Path, opportunity_id: int) -> dict[str, Any]:
    with db_conn(db_path) as conn:
        docs = [
            dict(row)
            for row in conn.execute(
                "SELECT url, access_status, access_reason, mime_type, "
                "extraction_status, extraction_method, page_count "
                "FROM opportunity_documents WHERE opportunity_id = ?",
                (opportunity_id,),
            )
        ]
        chunks = [
            dict(row)
            for row in conn.execute(
                "SELECT document_name, page, source_url, text, embedding "
                "FROM tender_document_chunks WHERE opportunity_id = ? "
                "ORDER BY document_id, chunk_index",
                (opportunity_id,),
            )
        ]
        runs = [
            dict(row)
            for row in conn.execute(
                "SELECT task, status, provider, model, tokens "
                "FROM analysis_runs WHERE opportunity_id = ? "
                "AND task IN ('tender_analysis', 'tender_chat')",
                (opportunity_id,),
            )
        ]
    embedded_chars = sum(
        len(str(chunk.get("text") or ""))
        for chunk in chunks
        if chunk.get("embedding") not in (None, "")
    )
    return {
        "documents_discovered": len(docs),
        "documents_downloaded": sum(
            1 for doc in docs if doc.get("access_status") == "ok"
        ),
        "documents_extracted": sum(
            1
            for doc in docs
            if doc.get("extraction_status") == "ok"
            and int(doc.get("page_count") or 0) > 0
        ),
        "documents": docs,
        "pages": sum(int(doc.get("page_count") or 0) for doc in docs),
        "chunks": len(chunks),
        "chunks_embedded": sum(
            1 for chunk in chunks if chunk.get("embedding") not in (None, "", "null")
        ),
        "chunks_with_source_url": sum(
            1 for chunk in chunks if str(chunk.get("source_url") or "").strip()
        ),
        "chunks_valid_page": sum(
            1 for chunk in chunks if int(chunk.get("page") or 0) >= 1
        ),
        "chunks_named": sum(
            1 for chunk in chunks if str(chunk.get("document_name") or "").strip()
        ),
        "embedded_text_chars": embedded_chars,
        "chunk_rows": [
            {
                "document_name": chunk.get("document_name"),
                "page": chunk.get("page"),
                "source_url": chunk.get("source_url"),
                "text": chunk.get("text"),
            }
            for chunk in chunks
        ],
        "runs": runs,
    }


def analysis_snapshot(db_path: Path, opportunity_id: int) -> dict[str, Any]:
    with db_conn(db_path) as conn:
        runs = conn.execute(
            "SELECT COUNT(*) FROM analysis_runs WHERE opportunity_id = ? "
            "AND task = 'tender_analysis'",
            (opportunity_id,),
        ).fetchone()[0]
        chunks = conn.execute(
            "SELECT COUNT(*) FROM tender_document_chunks WHERE opportunity_id = ?",
            (opportunity_id,),
        ).fetchone()[0]
        row = conn.execute(
            "SELECT status, stage, provider, model, updated_at "
            "FROM tender_analyses WHERE opportunity_id = ?",
            (opportunity_id,),
        ).fetchone()
    return {
        "runs": int(runs),
        "chunks": int(chunks),
        "status": row["status"] if row else None,
        "provider": row["provider"] if row else None,
        "model": row["model"] if row else None,
    }


def chat_run_count(db_path: Path, opportunity_id: int) -> int:
    with db_conn(db_path) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM analysis_runs WHERE opportunity_id = ? "
                "AND task = 'tender_chat'",
                (opportunity_id,),
            ).fetchone()[0]
        )


# ---------------------------------------------------------------------------
# Analysis and verification
# ---------------------------------------------------------------------------


def _run_analysis_once(
    api: Api, opportunity_id: int, timeout: float
) -> dict[str, Any]:
    api.start_analysis(opportunity_id)
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        payload = api.run_status(opportunity_id)
        last = payload
        status = payload.get("status")
        running = bool(payload.get("running"))
        if status in ("ready", "failed") and not running:
            return payload
        time.sleep(1.0)
    return {
        "opportunity_id": opportunity_id,
        "status": "timeout",
        "stage": last.get("stage"),
        "error": f"analysis did not finish within {timeout:.0f}s",
        "running": True,
    }


def run_analysis(
    api: Api,
    opportunity_id: int,
    *,
    timeout: float,
    retries: int,
) -> dict[str, Any]:
    """Run Analyze with retries for transient source-page failures."""
    payload: dict[str, Any] = {}
    for attempt in range(retries + 1):
        try:
            payload = _run_analysis_once(api, opportunity_id, timeout)
        except ApiHttpError as exc:
            if exc.status >= 500 or exc.status == 429:
                payload = {
                    "opportunity_id": opportunity_id,
                    "status": "failed",
                    "stage": "api",
                    "error": str(exc),
                }
            else:
                payload = {
                    "opportunity_id": opportunity_id,
                    "status": "failed",
                    "stage": "api",
                    "error": str(exc),
                }
        except ApiError as exc:
            payload = {
                "opportunity_id": opportunity_id,
                "status": "failed",
                "stage": "api",
                "error": str(exc),
            }
        if payload.get("status") == "ready":
            return payload
        error = str(payload.get("error") or "")
        transient = bool(TRANSIENT_RE.search(error)) or payload.get("stage") == "api"
        if not transient or attempt >= retries:
            return payload
        time.sleep(min(30.0, 5.0 * (attempt + 1)))


def _retrieval_question(chunks: list[dict[str, Any]]) -> str | None:
    if not chunks:
        return None

    def score(chunk: dict[str, Any]) -> int:
        words = re.findall(r"[A-Za-z0-9]+", str(chunk.get("text") or ""))
        return len({word.lower() for word in words if len(word) > 3})

    best = max(chunks, key=score)
    words = [
        word
        for word in re.findall(r"[A-Za-z0-9]+", str(best.get("text") or ""))
        if len(word) > 2 and word.lower() not in STOPWORDS
    ][:10]
    if len(words) < 3:
        words = re.findall(r"[A-Za-z0-9]+", str(best.get("text") or ""))[:10]
    if not words:
        return None
    return "What does the document say about " + " ".join(words) + "?"


def verify_chat(
    api: Api,
    db_path: Path,
    opportunity_id: int,
    chunks: list[dict[str, Any]],
    *,
    model_configured: bool,
) -> dict[str, Any]:
    chunk_keys = {
        (
            str(chunk.get("document_name") or ""),
            int(chunk.get("page") or 0),
            str(chunk.get("source_url") or ""),
        )
        for chunk in chunks
        if str(chunk.get("source_url") or "").strip()
    }
    out: dict[str, Any] = {
        "retrieval_question": None,
        "retrieval_ok": None,
        "retrieved_count": 0,
        "retrieval_has_citation_fields": False,
        "answer": None,
        "provider": None,
        "citations_verified": 0,
        "citation_ok": False,
        "citation_document": None,
        "citation_page": None,
        "citation_source_url": None,
        "absent_ok": False,
        "absent_answer": None,
        "absent_no_model_call": False,
        "ok": False,
    }
    question = _retrieval_question(chunks)
    if question is not None:
        out["retrieval_question"] = question
        try:
            result = api.chat(opportunity_id, question)
        except ApiError as exc:
            out["error"] = str(exc)
            result = {}
        retrieved = result.get("retrieved") or []
        out["retrieved_count"] = len(retrieved)
        out["provider"] = result.get("provider")
        out["answer"] = str(result.get("answer") or "")[:300]
        if chunk_keys:
            out["retrieval_ok"] = any(
                isinstance(item, dict)
                and str(item.get("source_url") or "").strip()
                and (
                    str(item.get("document") or ""),
                    int(item.get("page") or 0),
                    str(item.get("source_url") or ""),
                )
                in chunk_keys
                for item in retrieved
            )
        else:
            out["retrieval_ok"] = bool(retrieved)
        out["retrieval_has_citation_fields"] = any(
            isinstance(item, dict)
            and item.get("document")
            and item.get("page") is not None
            and str(item.get("source_url") or "").strip()
            for item in retrieved
        )
        citations = result.get("citations") or []
        verified = [
            citation
            for citation in citations
            if isinstance(citation, dict)
            and citation.get("verified")
            and str(citation.get("source_url") or "").strip()
        ]
        out["citations_verified"] = len(verified)
        for citation in verified:
            key = (
                str(citation.get("document") or ""),
                int(citation.get("page") or 0),
                str(citation.get("source_url") or ""),
            )
            if key in chunk_keys:
                out["citation_ok"] = result.get("answer") != NOT_FOUND
                out["citation_document"] = key[0]
                out["citation_page"] = key[1]
                out["citation_source_url"] = key[2]
                break

    before = chat_run_count(db_path, opportunity_id)
    try:
        absent = api.chat(opportunity_id, ABSENT_QUESTION)
    except ApiError as exc:
        absent = {"answer": None, "citations": [], "error": str(exc)}
    after = chat_run_count(db_path, opportunity_id)
    out["absent_answer"] = str(absent.get("answer") or "")[:200]
    out["absent_ok"] = (
        absent.get("answer") == NOT_FOUND and not (absent.get("citations") or [])
    )
    out["absent_no_model_call"] = after == before

    checks = [out["absent_ok"], out["absent_no_model_call"]]
    if question is not None:
        checks.append(bool(out["retrieval_ok"]))
    if model_configured and question is not None:
        checks.append(bool(out["citation_ok"]))
    out["ok"] = all(checks)
    return out


def verify_cache(
    api: Api,
    db_path: Path,
    opportunity_id: int,
    *,
    timeout: float,
    retries: int,
) -> dict[str, Any]:
    before = analysis_snapshot(db_path, opportunity_id)
    try:
        result = run_analysis(
            api, opportunity_id, timeout=timeout, retries=retries
        )
        error = result.get("error")
    except Exception as exc:  # noqa: BLE001 - reported on the tender
        result = {"status": "error"}
        error = f"{type(exc).__name__}: {exc}"
    after = analysis_snapshot(db_path, opportunity_id)
    ok = (
        result.get("status") == "ready"
        and before["runs"] >= 1
        and after["runs"] == before["runs"]
        and after["chunks"] == before["chunks"]
        and after["status"] == "ready"
    )
    return {
        "ok": ok,
        "status": result.get("status"),
        "error": error,
        "runs_before": before["runs"],
        "runs_after": after["runs"],
        "chunks_before": before["chunks"],
        "chunks_after": after["chunks"],
    }


def _gemini_configured() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY"))


def classify(
    analysis: dict[str, Any],
    counts: dict[str, Any],
    chat: dict[str, Any],
    cache: dict[str, Any],
    *,
    gemini_configured: bool,
) -> tuple[str, str]:
    status = analysis.get("status")
    if status == "timeout":
        return MANUAL_REVIEW, "analysis timed out"
    if status == "failed":
        error = str(analysis.get("error") or "analysis failed")[:400]
        if analysis.get("stage") == "discovering":
            return SOURCE_PAGE_FAILED, error
        return MANUAL_REVIEW, f"{analysis.get('stage')}: {error}"
    if status != "ready":
        return MANUAL_REVIEW, f"unexpected analysis status: {status}"

    if counts["documents_discovered"] == 0:
        if not chat.get("absent_ok", True):
            return CHAT_FAILED, "missing-answer question was not rejected"
        return NO_DOCUMENTS, "source page has no document links"

    if (
        counts["documents_extracted"] == 0
        or counts["chunks"] == 0
    ):
        return (
            EXTRACTION_FAILED,
            "discovered={documents_discovered} downloaded={documents_downloaded} "
            "extracted={documents_extracted} chunks={chunks}".format(**counts),
        )
    if (
        counts["chunks_with_source_url"] < counts["chunks"]
        or counts["chunks_valid_page"] < counts["chunks"]
        or counts["chunks_named"] < counts["chunks"]
    ):
        return (
            EXTRACTION_FAILED,
            "some chunks lack document name, page or source URL",
        )

    if gemini_configured:
        if counts["chunks_embedded"] < counts["chunks"]:
            return (
                EMBEDDING_FAILED,
                f"{counts['chunks'] - counts['chunks_embedded']} of "
                f"{counts['chunks']} chunks lack embeddings",
            )
        if analysis.get("provider") != "gemini":
            return (
                GEMINI_FAILED,
                f"provider={analysis.get('provider')} "
                f"model={analysis.get('model')}",
            )
        if not chat.get("ok"):
            reasons = []
            if not chat.get("absent_ok"):
                reasons.append("missing-answer behavior")
            if not chat.get("absent_no_model_call"):
                reasons.append("missing-answer called the model")
            if chat.get("retrieval_ok") is False:
                reasons.append("retrieval did not return a stored chunk")
            if not chat.get("citation_ok"):
                reasons.append("no verified citation with source URL")
            return CHAT_FAILED, "; ".join(reasons) or "chat verification failed"
        if not cache.get("ok"):
            return MANUAL_REVIEW, "cache revisit check failed"
        return FULLY_TESTED, "all checks passed"

    if not chat.get("absent_ok") or chat.get("retrieval_ok") is False:
        reasons = []
        if not chat.get("absent_ok"):
            reasons.append("missing-answer behavior")
        if chat.get("retrieval_ok") is False:
            reasons.append("retrieval did not return a stored chunk")
        return CHAT_FAILED, "; ".join(reasons)
    if not cache.get("ok"):
        return MANUAL_REVIEW, "cache revisit failed (gemini_not_configured)"
    return (
        MANUAL_REVIEW,
        "gemini_not_configured: source page, documents, chunks, BM25 retrieval, "
        "missing-answer and caching verified; embeddings and real Gemini "
        "analysis/chat not run (no GEMINI_API_KEY)",
    )


def _pct(part: int, total: int) -> float:
    return round(100.0 * part / total, 2) if total else 0.0


def process_one(
    api: Api,
    entry: dict[str, Any],
    *,
    db_path: Path,
    timeout: float,
    retries: int,
    gemini_configured: bool,
    usd_per_mtok: float,
    revisit: bool,
    pacer: "Pacer",
) -> dict[str, Any]:
    opportunity_id = int(entry["id"])
    entry = dict(entry)
    entry["attempts"] = int(entry.get("attempts") or 0) + 1
    entry["status"] = IN_PROGRESS
    entry["started_at"] = now_iso()
    started = time.monotonic()
    pacer.wait()

    try:
        analysis = run_analysis(
            api, opportunity_id, timeout=timeout, retries=retries
        )
        counts = db_counts(db_path, opportunity_id)
        chunk_rows = counts.pop("chunk_rows")
        runs = counts.pop("runs")

        chat: dict[str, Any] = {
            "retrieval_ok": None,
            "absent_ok": False,
            "absent_no_model_call": False,
            "ok": False,
        }
        cache: dict[str, Any] = {"ok": False, "skipped": True}
        if analysis.get("status") == "ready":
            try:
                chat = verify_chat(
                    api,
                    db_path,
                    opportunity_id,
                    chunk_rows,
                    model_configured=gemini_configured,
                )
            except Exception as exc:  # noqa: BLE001 - reported per tender
                chat = {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "absent_ok": False,
                    "retrieval_ok": False,
                }
            if revisit:
                try:
                    cache = verify_cache(
                        api,
                        db_path,
                        opportunity_id,
                        timeout=timeout,
                        retries=retries,
                    )
                except Exception as exc:  # noqa: BLE001 - reported per tender
                    cache = {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
        # Counts may include a fresh run only when Gemini was configured and
        # the revisit was not cached; refresh from the DB for accuracy.
        refreshed = db_counts(db_path, opportunity_id)
        refreshed.pop("chunk_rows", None)
        runs = refreshed.pop("runs")
        counts = refreshed

        analysis_tokens = sum(
            int(run.get("tokens") or 0)
            for run in runs
            if run.get("task") == "tender_analysis"
        )
        chat_tokens = sum(
            int(run.get("tokens") or 0)
            for run in runs
            if run.get("task") == "tender_chat"
        )
        embedding_tokens = int(counts["embedded_text_chars"] // 4)
        total_tokens = analysis_tokens + chat_tokens + embedding_tokens
        cost = round(total_tokens / 1_000_000 * usd_per_mtok, 6)

        final_status, reason = classify(
            analysis,
            counts,
            chat,
            cache,
            gemini_configured=gemini_configured,
        )

        entry.update(
            {
                "status": final_status,
                "reason": reason,
                "finished_at": now_iso(),
                "duration_seconds": round(time.monotonic() - started, 2),
                "error": analysis.get("error"),
                "analysis": {
                    "status": analysis.get("status"),
                    "stage": analysis.get("stage"),
                    "provider": analysis.get("provider"),
                    "model": analysis.get("model"),
                    "documents": analysis.get("documents") or [],
                    "summary": analysis.get("summary"),
                    "notes": analysis.get("notes") or [],
                },
                "counts": {
                    "documents_discovered": counts["documents_discovered"],
                    "documents_downloaded": counts["documents_downloaded"],
                    "documents_extracted": counts["documents_extracted"],
                    "pages": counts["pages"],
                    "chunks": counts["chunks"],
                    "chunks_embedded": counts["chunks_embedded"],
                    "chunks_with_source_url": counts["chunks_with_source_url"],
                    "chunks_valid_page": counts["chunks_valid_page"],
                },
                "documents": [
                    {
                        key: doc.get(key)
                        for key in (
                            "url",
                            "access_status",
                            "extraction_status",
                            "page_count",
                            "mime_type",
                        )
                    }
                    for doc in counts["documents"]
                ],
                "gemini": {
                    "configured": gemini_configured,
                    "provider": analysis.get("provider"),
                    "model": analysis.get("model"),
                    "analysis_ok": (
                        analysis.get("provider") == "gemini"
                        and analysis.get("status") == "ready"
                    ),
                },
                "chat": chat,
                "cache": cache,
                "tokens": {
                    "analysis": analysis_tokens,
                    "chat": chat_tokens,
                    "embedding_estimated": embedding_tokens,
                    "total": total_tokens,
                },
                "estimated_cost_usd": cost,
            }
        )
    except Exception as exc:  # noqa: BLE001 - one tender never stops the sweep
        entry.update(
            {
                "status": MANUAL_REVIEW,
                "reason": f"sweep error: {type(exc).__name__}: {exc}"[:500],
                "finished_at": now_iso(),
                "duration_seconds": round(time.monotonic() - started, 2),
                "error": f"{type(exc).__name__}: {exc}"[:500],
            }
        )
    return entry


class Pacer:
    """Minimum interval between tender starts (used for Gemini RPM limits)."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, min_interval)
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            remaining = self.min_interval - (now - self._last)
            if remaining > 0:
                time.sleep(remaining)
            self._last = time.monotonic()


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def build_report(
    inventory: Inventory,
    *,
    started_at: str,
    finished_at: str,
    gemini_configured: bool,
    usd_per_mtok: float,
) -> dict[str, Any]:
    entries = list(inventory.tenders.values())
    total = len(entries)
    status_counts = {status: 0 for status in (*FINAL_STATUSES, PENDING, IN_PROGRESS)}
    for entry in entries:
        status = str(entry.get("status") or PENDING)
        status_counts[status] = status_counts.get(status, 0) + 1

    processed = total - status_counts[PENDING] - status_counts[IN_PROGRESS]
    remaining = total - processed

    def int_field(entry: dict[str, Any], key: str) -> int:
        return int((entry.get("counts") or {}).get(key) or 0)

    docs_discovered = sum(int_field(e, "documents_discovered") for e in entries)
    docs_downloaded = sum(int_field(e, "documents_downloaded") for e in entries)
    docs_extracted = sum(int_field(e, "documents_extracted") for e in entries)
    pages = sum(int_field(e, "pages") for e in entries)
    chunks = sum(int_field(e, "chunks") for e in entries)
    chunks_embedded = sum(int_field(e, "chunks_embedded") for e in entries)
    chunks_with_url = sum(int_field(e, "chunks_with_source_url") for e in entries)

    source_ready = sum(
        1 for e in entries if (e.get("analysis") or {}).get("status") == "ready"
    )
    source_failed = status_counts.get(SOURCE_PAGE_FAILED, 0)
    gemini_success = sum(
        1
        for e in entries
        if (e.get("analysis") or {}).get("provider") == "gemini"
        and (e.get("analysis") or {}).get("status") == "ready"
    )
    gemini_not_configured = sum(
        1
        for e in entries
        if str(e.get("reason") or "").startswith("gemini_not_configured")
    )
    analysis_tokens = sum(
        int((e.get("tokens") or {}).get("analysis") or 0) for e in entries
    )
    chat_tokens = sum(
        int((e.get("tokens") or {}).get("chat") or 0) for e in entries
    )
    embedding_tokens = sum(
        int((e.get("tokens") or {}).get("embedding_estimated") or 0)
        for e in entries
    )
    total_tokens = analysis_tokens + chat_tokens + embedding_tokens
    estimated_cost = round(total_tokens / 1_000_000 * usd_per_mtok, 6)

    chat_checked = [e for e in entries if isinstance(e.get("chat"), dict)]
    chat_ok = sum(1 for e in chat_checked if (e["chat"] or {}).get("ok"))
    retrieval_ok = sum(
        1 for e in chat_checked if (e["chat"] or {}).get("retrieval_ok") is True
    )
    citation_ok = sum(
        1 for e in chat_checked if (e["chat"] or {}).get("citation_ok")
    )
    absent_ok = sum(
        1 for e in chat_checked if (e["chat"] or {}).get("absent_ok")
    )
    absent_no_model = sum(
        1 for e in chat_checked if (e["chat"] or {}).get("absent_no_model_call")
    )
    cache_checked = [
        e for e in entries if isinstance(e.get("cache"), dict) and not e["cache"].get("skipped")
    ]
    cache_ok = sum(1 for e in cache_checked if (e["cache"] or {}).get("ok"))

    failed_statuses = (
        SOURCE_PAGE_FAILED,
        EXTRACTION_FAILED,
        EMBEDDING_FAILED,
        GEMINI_FAILED,
        CHAT_FAILED,
        MANUAL_REVIEW,
    )
    failed = [
        {
            "id": e.get("id"),
            "external_id": e.get("external_id"),
            "status": e.get("status"),
            "reason": e.get("reason"),
            "source_url": e.get("source_url"),
        }
        for e in entries
        if e.get("status") in failed_statuses
    ]
    no_docs = [
        {
            "id": e.get("id"),
            "external_id": e.get("external_id"),
            "source_url": e.get("source_url"),
            "reason": e.get("reason"),
        }
        for e in entries
        if e.get("status") == NO_DOCUMENTS
    ]
    durations = [
        float(e.get("duration_seconds") or 0)
        for e in entries
        if e.get("finished_at")
    ]

    return {
        "generated_at": now_iso(),
        "started_at": started_at,
        "finished_at": finished_at,
        "total_epads_tenders": total,
        "processed": processed,
        "remaining": remaining,
        "status_counts": status_counts,
        "fully_tested": status_counts.get(FULLY_TESTED, 0),
        "coverage_processed_pct": _pct(processed, total),
        "coverage_fully_tested_pct": _pct(status_counts.get(FULLY_TESTED, 0), total),
        "source_pages": {
            "success": source_ready,
            "failed": source_failed,
        },
        "documents": {
            "discovered": docs_discovered,
            "downloaded": docs_downloaded,
            "extracted": docs_extracted,
            "pages": pages,
        },
        "chunks": {
            "stored": chunks,
            "embedded": chunks_embedded,
            "with_source_url": chunks_with_url,
        },
        "gemini": {
            "configured": gemini_configured,
            "analysis_success": gemini_success,
            "analysis_failed": status_counts.get(GEMINI_FAILED, 0),
            "not_configured_manual_review": gemini_not_configured,
        },
        "chat_rag": {
            "verified_ok": chat_ok,
            "retrieval_ok": retrieval_ok,
            "verified_citation_with_source_url": citation_ok,
            "missing_answer_rejected": absent_ok,
            "missing_answer_no_model_call": absent_no_model,
            "cache_revisit_checked": len(cache_checked),
            "cache_revisit_ok": cache_ok,
        },
        "tokens": {
            "analysis": analysis_tokens,
            "chat": chat_tokens,
            "embedding_estimated": embedding_tokens,
            "total": total_tokens,
        },
        "estimated_cost_usd": estimated_cost,
        "cost_assumption_usd_per_mtok": usd_per_mtok,
        "processing_duration_seconds": round(sum(durations), 2),
        "failed_tenders": failed,
        "no_documents_tenders": no_docs,
        "inventory_path": str(inventory.path),
        "checkpoint_path": str(inventory.checkpoint),
    }


def write_markdown_report(report: dict[str, Any], path: Path) -> None:
    sc = report["status_counts"]

    def reason_counts(status: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in report["failed_tenders"]:
            if item["status"] == status:
                reason = str(item.get("reason") or "")[:160]
                counts[reason] = counts.get(reason, 0) + 1
        return counts

    lines = [
        "# EPADS full on-demand test report",
        "",
        f"Generated: {report['generated_at']}",
        f"Started: {report['started_at']}",
        f"Finished: {report['finished_at']}",
        "",
        "## Coverage",
        "",
        f"- Exact EPADS tenders in database: {report['total_epads_tenders']}",
        f"- Processed: {report['processed']}",
        f"- Remaining: {report['remaining']}",
        f"- Fully tested: {report['fully_tested']}",
        f"- Processed coverage: {report['coverage_processed_pct']}%",
        f"- Fully tested coverage: {report['coverage_fully_tested_pct']}%",
        "",
        "## Final status counts",
        "",
    ]
    for status in (*FINAL_STATUSES, PENDING, IN_PROGRESS):
        lines.append(f"- {status}: {sc.get(status, 0)}")
    lines += [
        "",
        "## Source pages and documents",
        "",
        f"- Source page success: {report['source_pages']['success']}",
        f"- Source page failure: {report['source_pages']['failed']}",
        f"- Documents discovered: {report['documents']['discovered']}",
        f"- Documents downloaded: {report['documents']['downloaded']}",
        f"- Documents extracted: {report['documents']['extracted']}",
        f"- Pages extracted: {report['documents']['pages']}",
        f"- Chunks stored: {report['chunks']['stored']}",
        f"- Chunks embedded: {report['chunks']['embedded']}",
        f"- Chunks with source URL: {report['chunks']['with_source_url']}",
        "",
        "## Gemini and chat/RAG verification",
        "",
        f"- Gemini configured: {report['gemini']['configured']}",
        f"- Gemini analysis success: {report['gemini']['analysis_success']}",
        f"- Gemini analysis failed: {report['gemini']['analysis_failed']}",
        "- Gemini not configured (manual review): "
        f"{report['gemini']['not_configured_manual_review']}",
        f"- Chat/RAG checks OK: {report['chat_rag']['verified_ok']}",
        f"- Retrieval OK: {report['chat_rag']['retrieval_ok']}",
        "- Verified citation with source URL: "
        f"{report['chat_rag']['verified_citation_with_source_url']}",
        "- Missing-answer rejected: "
        f"{report['chat_rag']['missing_answer_rejected']}",
        "- Missing-answer without model call: "
        f"{report['chat_rag']['missing_answer_no_model_call']}",
        "- Cache revisit checked: "
        f"{report['chat_rag']['cache_revisit_checked']}",
        f"- Cache revisit OK: {report['chat_rag']['cache_revisit_ok']}",
        "",
        "## Tokens and cost",
        "",
        f"- Analysis tokens: {report['tokens']['analysis']}",
        f"- Chat tokens: {report['tokens']['chat']}",
        f"- Embedding tokens (estimated): {report['tokens']['embedding_estimated']}",
        f"- Total tokens: {report['tokens']['total']}",
        "- Estimated cost (USD, blended "
        f"${report['cost_assumption_usd_per_mtok']}/million tokens): "
        f"{report['estimated_cost_usd']}",
        f"- Processing duration (sum of tender times): "
        f"{report['processing_duration_seconds']} s",
        "",
        "## Reasons by failed status",
        "",
    ]
    for status in (
        SOURCE_PAGE_FAILED,
        EXTRACTION_FAILED,
        EMBEDDING_FAILED,
        GEMINI_FAILED,
        CHAT_FAILED,
        MANUAL_REVIEW,
    ):
        counts = reason_counts(status)
        if not counts:
            continue
        lines.append(f"### {status}")
        for reason, count in sorted(counts.items(), key=lambda item: -item[1]):
            lines.append(f"- {count} x {reason}")
        lines.append("")
    lines += ["## Failed tenders (id, status, reason)", ""]
    for item in report["failed_tenders"]:
        lines.append(
            f"- {item['id']} ({item.get('external_id')}) "
            f"[{item['status']}]: {item.get('reason')}"
        )
    lines += ["", "## No documents available", ""]
    for item in report["no_documents_tenders"]:
        lines.append(
            f"- {item['id']} ({item.get('external_id')}): {item.get('reason')}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Full EPADS on-demand sweep")
    parser.add_argument(
        "--source-db",
        default=str(COLLECTOR / "tenderscout.db"),
        help="Read-only source database used to build the inventory",
    )
    parser.add_argument(
        "--db",
        default=str(ROOT / "var" / "epads-full.db"),
        help="Local/staging SQLite copy that the API writes to",
    )
    parser.add_argument(
        "--inventory",
        default=str(ROOT / "var" / "epads-test-inventory.json"),
    )
    parser.add_argument(
        "--report",
        default=str(ROOT / "var" / "epads-test-report.json"),
    )
    parser.add_argument("--api-url", default=None)
    parser.add_argument("--api-port", type=int, default=8041)
    parser.add_argument("--api-log", default=str(ROOT / "var" / "epads-full-api.log"))
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=900.0)
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--only", default="", help="Comma-separated opportunity ids")
    parser.add_argument("--resume", action="store_true", default=True)
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument(
        "--retest-status",
        action="append",
        default=[],
        help="Also retest entries with this status on resume",
    )
    parser.add_argument("--no-revisit", action="store_true")
    parser.add_argument(
        "--gemini-min-interval",
        type=float,
        default=None,
        help="Minimum seconds between tender starts when GEMINI_API_KEY is set",
    )
    parser.add_argument(
        "--usd-per-mtok", type=float, default=0.10,
        help="Blended USD per million tokens for the cost estimate",
    )
    args = parser.parse_args(argv)

    source_db = Path(args.source_db).resolve()
    db_path = Path(args.db).resolve()
    if source_db == db_path:
        print(
            "Refusing to run against the source database directly. "
            "Point --db at a local/staging copy.",
            file=sys.stderr,
        )
        return 2

    epads = read_epads(source_db)
    print(f"EPADS tenders in database: {len(epads)}", flush=True)
    prepare_staging_db(source_db, db_path)
    inventory = Inventory.load(
        Path(args.inventory).resolve(), epads, source_db, db_path
    )
    inventory.snapshot()

    gemini_configured = _gemini_configured()
    if args.gemini_min_interval is None:
        args.gemini_min_interval = 20.0 if gemini_configured else 0.0
    pacer = Pacer(args.gemini_min_interval)

    only = {
        int(value.strip())
        for value in args.only.split(",")
        if value.strip().isdigit()
    }
    retest_statuses = set(args.retest_status)
    pending: list[dict[str, Any]] = []
    for entry in inventory.tenders.values():
        if only and int(entry["id"]) not in only:
            continue
        status = entry.get("status") or PENDING
        if args.no_resume:
            pending.append(entry)
            continue
        if status in (PENDING, IN_PROGRESS):
            pending.append(entry)
            continue
        if status in retest_statuses:
            pending.append(entry)
            continue
        if (
            gemini_configured
            and status == MANUAL_REVIEW
            and str(entry.get("reason") or "").startswith("gemini_not_configured")
        ):
            pending.append(entry)
    pending.sort(key=lambda item: int(item["id"]))
    if args.limit and args.limit > 0:
        pending = pending[: args.limit]
    print(
        f"Pending this run: {len(pending)} "
        f"(workers={args.workers}, gemini_configured={gemini_configured}, "
        f"revisit={not args.no_revisit})",
        flush=True,
    )

    api_procs: list[subprocess.Popen[bytes]] = []
    api_log_handles: list[Any] = []
    apis: list[Api] = []
    process_count = max(1, args.workers)
    if args.api_url:
        external_api = Api(args.api_url)
        wait_for_api(external_api)
        apis = [Api(args.api_url) for _ in range(process_count)]
    else:
        env = os.environ.copy()
        env.update(
            {
                "TENDERSCOUT_DB_PATH": str(db_path),
                "TENDERSCOUT_ANALYSIS_ENABLED": "1",
                "TENDERSCOUT_ANALYSIS_ALLOW_UNAUTHENTICATED": "1",
                "TENDERSCOUT_RATE_LIMIT": "0",
                "TENDERSCOUT_ANALYSIS_WORKERS": "1",
            }
        )
        env.setdefault("CONTACT_EMAIL", "tenderscout@example.org")
        Path(args.api_log).parent.mkdir(parents=True, exist_ok=True)
        for index in range(process_count):
            port = args.api_port + index
            handle = open(f"{args.api_log}.{port}", "a", encoding="utf-8")
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(COLLECTOR / "api.py"),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--db",
                    str(db_path),
                ],
                cwd=str(COLLECTOR),
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
            )
            api_procs.append(proc)
            api_log_handles.append(handle)
            apis.append(Api(f"http://127.0.0.1:{port}"))
        for api_client in apis:
            wait_for_api(api_client)

    started_at = now_iso()
    start_clock = time.monotonic()
    interrupted = False
    progress_lock = threading.Lock()
    progress = {"done": 0, "total": len(pending)}
    try:
        next_index = {"value": 0}
        index_lock = threading.Lock()

        def next_entry() -> dict[str, Any] | None:
            with index_lock:
                if next_index["value"] >= len(pending):
                    return None
                entry = pending[next_index["value"]]
                next_index["value"] += 1
                return entry

        def worker(worker_api: Api) -> None:
            while True:
                if interrupted:
                    return
                entry = next_entry()
                if entry is None:
                    return
                result = process_one(
                    worker_api,
                    entry,
                    db_path=db_path,
                    timeout=args.timeout,
                    retries=args.retries,
                    gemini_configured=gemini_configured,
                    usd_per_mtok=args.usd_per_mtok,
                    revisit=not args.no_revisit,
                    pacer=pacer,
                )
                inventory.update(int(result["id"]), result)
                with progress_lock:
                    progress["done"] += 1
                    counts = result.get("counts") or {}
                    print(
                        f"[{progress['done']}/{progress['total']}] "
                        f"id={result['id']} status={result['status']} "
                        f"docs={counts.get('documents_extracted', 0)}/"
                        f"{counts.get('documents_discovered', 0)} "
                        f"chunks={counts.get('chunks', 0)} "
                        f"embedded={counts.get('chunks_embedded', 0)} "
                        f"dur={result.get('duration_seconds', 0)}s "
                        f"reason={str(result.get('reason') or '')[:120]}",
                        flush=True,
                    )

        with ThreadPoolExecutor(max_workers=len(apis)) as pool:
            futures = [pool.submit(worker, api_client) for api_client in apis]
            for future in futures:
                future.result()
    except KeyboardInterrupt:
        interrupted = True
        print("Interrupted; checkpoint saved. Use --resume to continue.", flush=True)
    finally:
        inventory.snapshot()
        finished_at = now_iso()
        for proc in api_procs:
            proc.terminate()
        for proc in api_procs:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        for handle in api_log_handles:
            handle.close()

    report = build_report(
        inventory,
        started_at=started_at,
        finished_at=finished_at,
        gemini_configured=gemini_configured,
        usd_per_mtok=args.usd_per_mtok,
    )
    report["run_wall_seconds"] = round(time.monotonic() - start_clock, 2)
    report["run_processed_this_time"] = progress["done"]
    report_path = Path(args.report).resolve()
    report_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    markdown_path = report_path.with_suffix(".md")
    write_markdown_report(report, markdown_path)
    print(
        json.dumps(
            {
                "total_epads_tenders": report["total_epads_tenders"],
                "processed": report["processed"],
                "remaining": report["remaining"],
                "status_counts": report["status_counts"],
                "fully_tested": report["fully_tested"],
                "coverage_processed_pct": report["coverage_processed_pct"],
                "coverage_fully_tested_pct": report["coverage_fully_tested_pct"],
                "source_pages": report["source_pages"],
                "documents": report["documents"],
                "chunks": report["chunks"],
                "gemini": report["gemini"],
                "chat_rag": report["chat_rag"],
                "tokens": report["tokens"],
                "estimated_cost_usd": report["estimated_cost_usd"],
                "run_wall_seconds": report["run_wall_seconds"],
                "report_json": str(report_path),
                "report_markdown": str(markdown_path),
            },
            indent=2,
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0 if not interrupted else 130


if __name__ == "__main__":
    raise SystemExit(main())
