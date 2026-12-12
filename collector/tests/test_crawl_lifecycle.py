"""Regression tests for the reviewed Crawlee lifecycle fixes.

These are deliberately focused on the failure modes found in review:
process isolation, environment defaults, SQLite-only stages, exit codes,
tolerated post-crawl errors, argument validation and summary
preservation. No test touches the network or a production database.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from adapters.base import RunResult
from adapters.ppra_epms import PPRAEpmsAdapter
from crawl import stages, worker
from crawl.runner import crawl
from crawl.stages import (
    PostCrawlStages,
    PostSourceStages,
    build_manifest,
    run_post_crawl,
    run_post_source,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = REPO_ROOT / "scripts" / "crawl_with_crawlee.py"


class FakeStorage:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class DryRunAdapter:
    source_name = "Dry Run"
    base_url = "https://dry.example/tenders"

    def __init__(self, offline: bool = False) -> None:
        self.offline = offline


class SummaryAdapter(DryRunAdapter):
    pass


class BrokenPPRAAdapter(PPRAEpmsAdapter):
    """Module-level adapter whose failure happens inside the child."""

    def run(self, *args, **kwargs):  # pragma: no cover - executed in child
        raise RuntimeError("adapter exploded")


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("crawl_with_crawlee_cli", CLI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "DATABASE_URL",
        "TENDERSCOUT_DB_PATH",
        "TENDERSCOUT_DOCUMENTS_DIR",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
    ):
        env.pop(name, None)
    return env


def _run_cli(*args: str, env: dict[str, str] | None = None):
    return subprocess.run(
        [sys.executable, str(CLI_PATH), *args],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env or _clean_env(),
        timeout=120,
    )


def test_default_db_path_honours_environment(cli, monkeypatch) -> None:
    import main

    monkeypatch.setenv("TENDERSCOUT_DB_PATH", "collector/custom.db")
    assert cli._default_db_path() == "collector/custom.db"
    monkeypatch.delenv("TENDERSCOUT_DB_PATH")
    # F5: the fallback must be the same file the sequential collector uses.
    assert cli._default_db_path() == "collector/tenderscout.db"
    assert cli._default_db_path() == main.parse_args([]).db


def test_documents_dir_honours_environment(monkeypatch, tmp_path) -> None:
    storage = FakeStorage()
    captured: dict[str, object] = {}
    monkeypatch.setattr(stages, "open_storage", lambda db_path: storage)
    monkeypatch.setattr(
        stages,
        "download_documents",
        lambda target, **kwargs: captured.update(kwargs) or {"downloaded": 1},
    )
    documents_dir = tmp_path / "environment-documents"
    monkeypatch.setenv("TENDERSCOUT_DOCUMENTS_DIR", str(documents_dir))

    post = run_post_crawl("unused.db", PostCrawlStages(documents=True))

    assert post["ok"] is True
    assert captured["documents_dir"] == documents_dir
    assert storage.closed is True


def test_postgres_final_prune_is_rejected_clearly(monkeypatch) -> None:
    storage = FakeStorage()
    monkeypatch.setattr(stages, "open_storage", lambda db_path: storage)

    post = run_post_crawl(
        "unused.db",
        PostCrawlStages(final_prune=True, documents=True),
    )

    by_stage = {stage["stage"]: stage for stage in post["stages"]}
    assert post["ok"] is False
    assert post["degraded"] is False
    assert by_stage["final_prune"]["status"] == "error"
    assert by_stage["documents"]["status"] == "skipped"
    assert "SQLite backend" in by_stage["final_prune"]["error"]
    assert by_stage["final_prune"]["blocking"] is True
    assert storage.closed is True


def test_postgres_per_source_prune_is_rejected_clearly() -> None:
    post = run_post_source(FakeStorage(), PostSourceStages(prune_expired=True))

    by_stage = {stage["stage"]: stage for stage in post["stages"]}
    assert post["ok"] is False
    assert by_stage["prune_expired"]["status"] == "error"
    assert "SQLite backend" in by_stage["prune_expired"]["error"]


def test_tolerated_post_crawl_failure_is_reported_as_degraded(
    monkeypatch,
) -> None:
    storage = FakeStorage()
    documents: list[bool] = []
    monkeypatch.setattr(stages, "open_storage", lambda db_path: storage)
    monkeypatch.setattr(
        stages,
        "backfill_taxonomy",
        lambda target: (_ for _ in ()).throw(RuntimeError("taxonomy exploded")),
    )
    monkeypatch.setattr(
        stages,
        "download_documents",
        lambda target, **kwargs: documents.append(True) or {"downloaded": 0},
    )

    post = run_post_crawl(
        "unused.db",
        PostCrawlStages(backfill_taxonomy=True, documents=True),
    )

    assert post["ok"] is True
    assert post["degraded"] is True
    assert [stage["status"] for stage in post["stages"]] == [
        "error",
        "off",
        "ok",
    ]
    assert post["stages"][0]["blocking"] is False
    assert documents == [True]
    assert storage.closed is True


def test_exit_code_counts_crawlee_request_failures(cli) -> None:
    report = {
        "summaries": [{"status": "ok"}],
        "statistics": SimpleNamespace(requests_failed=1),
        "requests": 1,
    }
    assert cli._exit_code(report) == 1

    report["statistics"] = SimpleNamespace(requests_failed=0)
    assert cli._exit_code(report) == 0


def test_exit_code_refusal_precedes_request_failure(cli) -> None:
    report = {
        "summaries": [{"status": "refused"}],
        "statistics": SimpleNamespace(requests_failed=1),
        "requests": 1,
    }
    assert cli._exit_code(report) == 3


def test_exit_code_degraded_post_crawl_still_succeeds(cli) -> None:
    report = {
        "summaries": [{"status": "ok"}],
        "statistics": SimpleNamespace(requests_failed=0),
        "requests": 1,
        "post_crawl": {"ok": True, "degraded": True},
    }
    assert cli._exit_code(report) == 0

    report["post_crawl"] = {"ok": False, "degraded": False}
    assert cli._exit_code(report) == 1


def test_cli_rejects_sqlite_only_stage_with_database_url() -> None:
    env = _clean_env()
    env["DATABASE_URL"] = "postgresql://user:pass@localhost/tenderscout"
    result = _run_cli("--dry-run", "--final-prune", env=env)

    assert result.returncode == 2
    assert "SQLite backend" in result.stderr


def test_cli_rejects_nonpositive_timeout(tmp_path) -> None:
    result = _run_cli(
        "--dry-run",
        "--adapter",
        "ppra_epms",
        "--db",
        str(tmp_path / "unused.db"),
        "--handler-timeout-minutes",
        "0",
    )

    assert result.returncode == 2
    assert "must be greater than zero" in result.stderr


def test_cli_rejects_negative_documents_limit(tmp_path) -> None:
    result = _run_cli(
        "--dry-run",
        "--adapter",
        "ppra_epms",
        "--db",
        str(tmp_path / "unused.db"),
        "--docs-limit",
        "-1",
    )

    assert result.returncode == 2
    assert "must be greater than or equal to zero" in result.stderr


def test_api_validates_timeout_and_documents_limit() -> None:
    with pytest.raises(ValueError, match="docs_limit"):
        PostCrawlStages(docs_limit=-1)

    with pytest.raises(ValueError, match="handler_timeout"):
        asyncio.run(
            crawl(
                ["dry"],
                adapters={"dry": DryRunAdapter},
                db_path="unused.db",
                handler_timeout=timedelta(0),
                dry_run=True,
            )
        )


def test_cli_uses_tenderscout_db_path_environment(tmp_path) -> None:
    db_path = tmp_path / "environment.db"
    env = _clean_env()
    env["TENDERSCOUT_DB_PATH"] = str(db_path)

    result = _run_cli(
        "--offline",
        "--adapter",
        "ppra_epms",
        "--storage-dir",
        str(tmp_path / "crawlee"),
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert db_path.exists()


def test_post_source_exception_preserves_collection_summary(
    monkeypatch,
) -> None:
    storage = FakeStorage()

    def fake_run_source(storage, adapter, key, **kwargs):
        return {
            "result": RunResult(found=5, created=2, updated=1, failed=1),
            "ops": {"alert": None},
        }

    monkeypatch.setattr(worker, "open_storage", lambda db_path: storage)
    monkeypatch.setattr(worker, "run_source", fake_run_source)
    # The stage runner is imported lazily inside the worker (F4), so the
    # patch must target its defining module.
    monkeypatch.setattr(
        stages,
        "run_post_source",
        lambda target, post_stages: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    summary = worker.run_one_source(
        "fake",
        adapters={"fake": SummaryAdapter},
        db_path="unused.db",
        offline=True,
        enrich_details=False,
        enrich_limit=None,
        post_source=PostSourceStages(dedup=True),
    )

    assert summary["status"] == "post_failed"
    assert summary["found"] == 5
    assert summary["created"] == 2
    assert summary["updated"] == 1
    assert summary["failed"] == 1
    assert summary["unchanged"] == 1
    assert summary["post"]["ok"] is False
    assert summary["post"]["stages"][0]["stage"] == "post_source"
    assert any("post_source failed" in error for error in summary["errors"])
    assert storage.closed is True


def test_worker_exception_is_reported_without_hanging(tmp_path) -> None:
    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": BrokenPPRAAdapter},
            db_path=str(tmp_path / "unused.db"),
            storage_dir=str(tmp_path / "crawlee"),
            handler_timeout=timedelta(seconds=30),
        )
    )

    summary = report["summaries"][0]
    assert summary["status"] == "error"
    assert "adapter exploded" in summary["errors"][0]
    assert report["statistics"].requests_failed == 1


def test_manifest_reports_collection_enrichment_settings() -> None:
    manifest = build_manifest(
        None,
        None,
        llm_enabled=False,
        enrich_details=True,
        enrich_limit=25,
        offline=True,
    )
    assert "enrich_details on (limit=25)" in manifest[0]["detail"]
    assert "mode=offline" in manifest[0]["detail"]
