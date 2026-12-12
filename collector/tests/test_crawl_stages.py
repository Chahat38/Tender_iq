"""Offline tests for the opt-in Crawlee production-lifecycle stages.

No test here touches the network. The parity tests build a disposable
SQLite database from the PPRA fixtures, copy it byte-for-byte, and then
compare the sequential ``main.main`` path with the Crawlee path. The
external LLM is explicitly disabled (no ``OPENAI_API_KEY`` and
``ai.llm_settings`` forced to ``None``).
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ai
import main
import pytest
from adapters.base import RunResult
from adapters.ppra_epms import PPRAEpmsAdapter
from crawl import stages
from crawl.runner import crawl
from crawl.stages import (
    PostCrawlStages,
    PostSourceStages,
    build_manifest,
    run_post_crawl,
    run_post_source,
)
from search import SearchIndex
from storage import Storage, open_storage

REPO_ROOT = Path(__file__).resolve().parents[2]


class SlowPPRAAdapter(PPRAEpmsAdapter):
    """Module-level adapter so the isolated child process can import it."""

    def run(self, *args, **kwargs):  # pragma: no cover - killed by timeout
        time.sleep(30)
        return RunResult()


@pytest.fixture(autouse=True)
def _offline_environment(monkeypatch):
    """Guarantee isolated SQLite and no external AI provider."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("TENDERSCOUT_DB_PATH", raising=False)
    monkeypatch.delenv("TENDERSCOUT_DOCUMENTS_DIR", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)


class FakeStorage:
    """Minimal storage for stage-ordering tests."""

    def __init__(self) -> None:
        self.closed = False
        self.pruned = 0

    def prune_expired(self) -> int:
        self.pruned += 1
        return 0

    def count_opportunities(self) -> int:
        return 0

    def close(self) -> None:
        self.closed = True


class FakeIndex:
    def __init__(self, storage) -> None:
        self.storage = storage

    def rebuild(self) -> int:
        return 3


def test_post_source_runs_stages_in_order_on_one_connection(monkeypatch) -> None:
    storage = FakeStorage()
    calls: list[tuple[str, object]] = []

    monkeypatch.setattr(
        stages,
        "run_dedup",
        lambda target: calls.append(("dedup", target)) or {"merged": 1},
    )
    monkeypatch.setattr(
        stages,
        "run_analysis",
        lambda target: calls.append(("ai", target)) or {"analyzed": 2},
    )
    monkeypatch.setattr(
        stages,
        "run_alerts",
        lambda target: calls.append(("alerts", target)) or {"total": 0},
    )
    monkeypatch.setattr(
        stages,
        "_prune_expired",
        lambda target: calls.append(("prune_expired", target))
        or {"removed": 0, "indexed": None, "index_error": None},
    )

    post = run_post_source(
        storage,
        PostSourceStages(
            dedup=True, ai=True, alerts=True, prune_expired=True
        ),
    )

    assert [name for name, _ in calls] == [
        "dedup",
        "ai",
        "alerts",
        "prune_expired",
    ]
    assert all(target is storage for _, target in calls)
    assert post["ok"] is True
    assert [stage["status"] for stage in post["stages"]] == ["ok"] * 4


def test_post_source_failure_stops_remaining_stages(monkeypatch) -> None:
    storage = FakeStorage()
    alerts_called: list[bool] = []

    monkeypatch.setattr(stages, "run_dedup", lambda target: {})
    monkeypatch.setattr(
        stages,
        "run_analysis",
        lambda target: (_ for _ in ()).throw(RuntimeError("ai exploded")),
    )
    monkeypatch.setattr(
        stages, "run_alerts", lambda target: alerts_called.append(True) or {}
    )
    monkeypatch.setattr(
        stages, "_prune_expired", lambda target: alerts_called.append(True) or {}
    )

    post = run_post_source(
        storage,
        PostSourceStages(
            dedup=True, ai=True, alerts=True, prune_expired=True
        ),
    )

    assert post["ok"] is False
    assert [stage["status"] for stage in post["stages"]] == [
        "ok",
        "error",
        "skipped",
        "skipped",
    ]
    assert post["stages"][1]["error"] == "RuntimeError: ai exploded"
    assert alerts_called == []


def test_manifest_lists_exact_production_order_and_state() -> None:
    manifest = build_manifest(
        PostSourceStages(
            dedup=True, ai=True, alerts=True, prune_expired=True
        ),
        PostCrawlStages(
            backfill_taxonomy=True, final_prune=True, documents=True
        ),
        llm_enabled=False,
    )

    assert [item["stage"] for item in manifest] == [
        "collect",
        "dedup",
        "ai",
        "alerts",
        "prune_expired",
        "backfill_taxonomy",
        "final_prune",
        "documents",
    ]
    assert all(item["enabled"] for item in manifest)
    assert "deterministic" in manifest[2]["detail"]
    assert "enrich_details off" in manifest[0]["detail"]

    enriched = build_manifest(
        None,
        None,
        llm_enabled=False,
        enrich_details=True,
        enrich_limit=25,
        offline=True,
    )
    assert "enrich_details on (limit=25)" in enriched[0]["detail"]
    assert "mode=offline" in enriched[0]["detail"]

    empty = build_manifest(None, None, llm_enabled=True)
    assert [item["enabled"] for item in empty] == [
        True,
        False,
        False,
        False,
        False,
        False,
        False,
        False,
    ]


def test_post_crawl_runs_once_in_workflow_order(monkeypatch) -> None:
    storage = FakeStorage()
    calls: list[object] = []

    monkeypatch.setattr(stages, "Storage", FakeStorage)
    monkeypatch.setattr(stages, "SearchIndex", FakeIndex)
    monkeypatch.setattr(stages, "open_storage", lambda db_path: storage)
    monkeypatch.setattr(
        stages,
        "backfill_taxonomy",
        lambda target: calls.append("taxonomy") or 4,
    )
    monkeypatch.setattr(
        stages,
        "download_documents",
        lambda target, **kwargs: calls.append(("documents", kwargs))
        or {"downloaded": 1},
    )

    post = run_post_crawl(
        "unused.db",
        PostCrawlStages(
            backfill_taxonomy=True,
            final_prune=True,
            documents=True,
            docs_limit=5,
        ),
    )

    assert calls[0] == "taxonomy"
    assert isinstance(calls[1], tuple)
    assert calls[1][0] == "documents"
    assert calls[1][1]["limit"] == 5
    assert post["ok"] is True
    assert storage.closed is True
    assert [stage["status"] for stage in post["stages"]] == ["ok"] * 3


def test_post_crawl_final_prune_failure_skips_documents(monkeypatch) -> None:
    storage = FakeStorage()
    documents_called: list[bool] = []

    def fail_prune() -> int:
        raise RuntimeError("prune exploded")

    storage.prune_expired = fail_prune  # type: ignore[method-assign]

    monkeypatch.setattr(stages, "Storage", FakeStorage)
    monkeypatch.setattr(stages, "SearchIndex", FakeIndex)
    monkeypatch.setattr(stages, "open_storage", lambda db_path: storage)
    monkeypatch.setattr(stages, "backfill_taxonomy", lambda target: 0)
    monkeypatch.setattr(
        stages,
        "download_documents",
        lambda target, **kwargs: documents_called.append(True) or {},
    )

    post = run_post_crawl(
        "unused.db",
        PostCrawlStages(
            backfill_taxonomy=True, final_prune=True, documents=True
        ),
    )

    assert documents_called == []
    assert post["ok"] is False
    assert [stage["status"] for stage in post["stages"]] == [
        "ok",
        "error",
        "skipped",
    ]
    assert post["stages"][1]["blocking"] is True
    assert storage.closed is True


def test_crawl_rejects_resume_with_post_processing() -> None:
    class FakeAdapter:
        base_url = "https://fake.example/tenders"

    with pytest.raises(ValueError, match="resume_queue"):
        asyncio.run(
            crawl(
                ["fake"],
                adapters={"fake": FakeAdapter},
                db_path="unused.db",
                resume_queue=True,
                post_source=PostSourceStages(dedup=True),
                dry_run=True,
            )
        )


def test_worker_timeout_terminates_the_process(tmp_path) -> None:
    started = time.monotonic()
    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": SlowPPRAAdapter},
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=0.05),
        )
    )
    elapsed = time.monotonic() - started

    summary = report["summaries"][0]
    assert summary["status"] == "timeout"
    assert "worker process terminated" in summary["errors"][0]
    # A terminated child cannot hang the CLI at interpreter shutdown.
    assert elapsed < 20
    alive = [
        child
        for child in multiprocessing.active_children()
        if child.name.startswith("tenderscout-source-")
    ]
    assert alive == []


def test_timed_out_sources_do_not_block_later_sources(tmp_path) -> None:
    report = asyncio.run(
        crawl(
            ["ppra_epms", "kppra_active_tenders"],
            adapters={
                "ppra_epms": SlowPPRAAdapter,
                "kppra_active_tenders": SlowPPRAAdapter,
            },
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=0.05),
        )
    )

    # Regression for the old H1 race: its done-callback mutated a shared
    # ``pending_workers`` set from the worker thread while the event loop
    # iterated it. Each source now owns a process, so this second source
    # still runs instead of being blocked or aborting the run.
    assert [summary["status"] for summary in report["summaries"]] == [
        "timeout",
        "timeout",
    ]


def _insert_parity_rows(db_path: Path) -> None:
    """Add one live, one expired and one alert-worthy synthetic tender."""
    now = datetime.now(timezone.utc)
    future = (now + timedelta(days=2)).isoformat()
    past = (now - timedelta(days=1)).isoformat()
    fixed = "2026-01-01T00:00:00+00:00"

    storage = Storage(str(db_path))
    try:
        row = storage.conn.execute(
            "SELECT id FROM sources WHERE name = 'PPRA EPMS'"
        ).fetchone()
        assert row is not None
        source_id = int(row[0])

        def insert_opportunity(
            external_id: str,
            title: str,
            reference: str,
            deadline: str,
            content_hash: str,
        ) -> int:
            cursor = storage.conn.execute(
                "INSERT INTO opportunities ("
                "source_id, external_id, reference_number, title, "
                "organization, description, source_url, source_name, "
                "published_at, deadline, location, province, category, "
                "sector, department, procurement_type, content_hash, "
                "is_primary, first_seen_at, last_seen_at, last_verified_at, "
                "source_count"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    source_id,
                    external_id,
                    reference,
                    title,
                    "Parity Organization",
                    "Synthetic parity row",
                    f"https://example.test/{external_id}",
                    "PPRA EPMS",
                    fixed,
                    deadline,
                    "Islamabad",
                    "Federal",
                    "Goods",
                    "Information Technology",
                    "Parity Department",
                    "Tender",
                    content_hash,
                    1,
                    fixed,
                    fixed,
                    fixed,
                    1,
                ),
            )
            return int(cursor.lastrowid)

        live_id = insert_opportunity(
            "PARITY-LIVE-1",
            "Parity Synthetic Solar Tender",
            "PARITY-REF-LIVE-1",
            future,
            "parity-hash-live",
        )
        insert_opportunity(
            "PARITY-EXPIRED-1",
            "Parity Synthetic Expired Tender",
            "PARITY-REF-EXPIRED-1",
            past,
            "parity-hash-expired",
        )

        storage.conn.execute(
            "INSERT INTO profiles "
            "(id, user_id, plan, alert_threshold, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            ("parity-profile", "parity-user", "free", 60, fixed, fixed),
        )
        storage.conn.execute(
            "INSERT INTO opportunity_matches "
            "(id, opportunity_id, user_id, relevance_score, level, reasons, "
            "prompt_version, model, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "parity-match",
                live_id,
                "parity-user",
                99,
                "HIGH",
                "[]",
                "v1",
                "deterministic",
                fixed,
                fixed,
            ),
        )
        storage.conn.commit()
    finally:
        storage.close()


def _make_seed(tmp_path: Path) -> Path:
    seed = tmp_path / "seed.db"
    asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": PPRAEpmsAdapter},
            db_path=str(seed),
            offline=True,
            storage_dir=str(tmp_path / "seed-crawlee"),
        )
    )
    _insert_parity_rows(seed)
    return seed


def _logical_state(db_path: Path) -> dict[str, object]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        opportunities: dict[str, dict[str, object]] = {}
        for row in con.execute(
            "SELECT o.* FROM opportunities o "
            "JOIN sources s ON s.id = o.source_id "
            "WHERE s.name = 'PPRA EPMS'"
        ):
            opportunities[row["external_id"]] = {
                field: row[field]
                for field in (
                    "title",
                    "reference_number",
                    "organization",
                    "deadline",
                    "province",
                    "sector",
                    "category",
                    "department",
                    "procurement_type",
                    "source_url",
                    "is_primary",
                    "source_count",
                )
            }

        groups: dict[str, set[str]] = {}
        for row in con.execute(
            "SELECT external_id, duplicate_group_id FROM opportunities "
            "WHERE duplicate_group_id IS NOT NULL"
        ):
            groups.setdefault(row["duplicate_group_id"], set()).add(
                row["external_id"]
            )

        ai_rows = {
            row["external_id"]: tuple(
                row[field]
                for field in (
                    "category",
                    "subcategory",
                    "keywords",
                    "procurement_type",
                    "requirements",
                    "date_conflicts",
                    "prompt_version",
                )
            )
            for row in con.execute(
                "SELECT o.external_id, a.* FROM opportunity_ai a "
                "JOIN opportunities o ON o.id = a.opportunity_id"
            )
        }

        alerts = {
            (row["external_id"], row["type"], row["user_id"])
            for row in con.execute(
                "SELECT o.external_id, a.type, a.user_id FROM alerts a "
                "JOIN opportunities o ON o.id = a.opportunity_id"
            )
        }

        review_pairs = {
            (row["a"], row["b"], row["status"])
            for row in con.execute(
                "SELECT oa.external_id AS a, ob.external_id AS b, "
                "q.status FROM dedup_review_queue q "
                "JOIN opportunities oa ON oa.id = q.opportunity_id_a "
                "JOIN opportunities ob ON ob.id = q.opportunity_id_b"
            )
        }

        analysis_runs = {
            (
                row["external_id"],
                row["task"],
                row["provider"],
                row["model"],
                row["status"],
            )
            for row in con.execute(
                "SELECT o.external_id, r.task, r.provider, r.model, r.status "
                "FROM analysis_runs r "
                "JOIN opportunities o ON o.id = r.opportunity_id"
            )
        }
    finally:
        con.close()

    storage = open_storage(str(db_path))
    try:
        index_count = SearchIndex(storage).indexed_doc_count()
        opportunity_count = storage.count_opportunities()
    finally:
        storage.close()

    return {
        "opportunities": opportunities,
        "group_memberships": {frozenset(group) for group in groups.values()},
        "ai": ai_rows,
        "alerts": alerts,
        "review_pairs": review_pairs,
        "analysis_runs": analysis_runs,
        "index_count": index_count,
        "opportunity_count": opportunity_count,
    }


def test_offline_parity_matches_sequential_lifecycle(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(ai, "llm_settings", lambda: None)

    seed = _make_seed(tmp_path)
    seq_db = tmp_path / "sequential.db"
    crw_db = tmp_path / "crawlee.db"
    shutil.copyfile(seed, seq_db)
    shutil.copyfile(seed, crw_db)

    assert (
        main.main(
            [
                "--offline",
                "--adapter",
                "ppra_epms",
                "--db",
                str(seq_db),
                "--prune-expired",
            ]
        )
        == 0
    )

    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": PPRAEpmsAdapter},
            db_path=str(crw_db),
            offline=True,
            storage_dir=str(tmp_path / "crawlee-state"),
            post_source=PostSourceStages(
                dedup=True, ai=True, alerts=True, prune_expired=True
            ),
        )
    )

    summary = report["summaries"][0]
    assert summary["status"] == "ok"
    assert summary["post"]["ok"] is True
    assert [stage["status"] for stage in summary["post"]["stages"]] == [
        "ok",
        "ok",
        "ok",
        "ok",
    ]

    assert _logical_state(seq_db) == _logical_state(crw_db)


def test_post_crawl_matches_sequential_standalone_stages(tmp_path) -> None:
    seed = _make_seed(tmp_path)
    seq_db = tmp_path / "sequential.db"
    crw_db = tmp_path / "crawlee.db"
    shutil.copyfile(seed, seq_db)
    shutil.copyfile(seed, crw_db)

    assert main.main(["--backfill-taxonomy", "--db", str(seq_db)]) == 0
    assert main.main(["--prune-only", "--db", str(seq_db)]) == 0

    post = run_post_crawl(
        str(crw_db),
        PostCrawlStages(
            backfill_taxonomy=True, final_prune=True, documents=False
        ),
    )
    assert post["ok"] is True
    assert [stage["status"] for stage in post["stages"]] == [
        "ok",
        "ok",
        "off",
    ]

    assert _logical_state(seq_db) == _logical_state(crw_db)


def test_cli_manifest_and_resume_guard(tmp_path) -> None:
    script = REPO_ROOT / "scripts" / "crawl_with_crawlee.py"
    env = os.environ.copy()
    for name in (
        "DATABASE_URL",
        "TENDERSCOUT_DB_PATH",
        "TENDERSCOUT_DOCUMENTS_DIR",
        "OPENAI_API_KEY",
    ):
        env.pop(name, None)
    base = [
        sys.executable,
        str(script),
        "--dry-run",
        "--adapter",
        "ppra_epms",
        "--db",
        str(tmp_path / "unused.db"),
        "--storage-dir",
        str(tmp_path / "crawlee"),
    ]

    result = subprocess.run(
        [*base, "--production-lifecycle"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "1. [on ] collect" in result.stdout
    assert "enrich_details on (limit=25)" in result.stdout
    assert "2. [on ] dedup" in result.stdout
    assert "3. [on ] ai" in result.stdout
    assert "5. [on ] prune_expired" in result.stdout
    assert "6. [on ] backfill_taxonomy" in result.stdout
    assert "7. [on ] final_prune" in result.stdout
    assert "8. [on ] documents" in result.stdout

    blocked = subprocess.run(
        [*base, "--resume-queue", "--post-processing"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=120,
    )
    assert blocked.returncode == 2
    assert "--resume-queue cannot be combined" in blocked.stderr
