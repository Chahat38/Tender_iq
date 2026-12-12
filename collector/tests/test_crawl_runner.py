"""Offline tests for the optional Crawlee scheduler.

No test here touches the network: requests are constructed only, one
run uses the PPRA listing fixtures, and the compliance gate is expected
to refuse an unregistered adapter before its ``run`` method is called.
"""

from __future__ import annotations

import asyncio

import pytest
from adapters.base import RunResult
from adapters.ppra_epms import PPRAEpmsAdapter
from crawl import worker
from crawl.runner import LABEL_PREFIX, build_requests, crawl, source_key_from_request
from crawlee import Request
from storage import Storage


class FakeAdapter:
    source_name = "Fake Source"
    base_url = "https://fake.example/tenders"

    def __init__(self, offline: bool = False) -> None:
        self.offline = offline
        self.calls = 0

    def run(self, *args, **kwargs):  # pragma: no cover - gate must stop this
        self.calls += 1
        raise AssertionError("compliance gate should stop this adapter")


class OtherAdapter(FakeAdapter):
    source_name = "Other Source"
    base_url = "https://other.example/tenders"


class NoUrlAdapter(FakeAdapter):
    base_url = ""


ADAPTERS = {"fake": FakeAdapter, "other": OtherAdapter}


def test_build_requests_uses_base_url_and_source_label() -> None:
    requests = build_requests(["fake"], ADAPTERS)

    assert len(requests) == 1
    request = requests[0]
    assert request.url == "https://fake.example/tenders"
    assert request.label == f"{LABEL_PREFIX}fake"
    assert request.unique_key == f"{LABEL_PREFIX}fake"
    assert source_key_from_request(request) == "fake"


def test_build_requests_deduplicates_repeated_keys() -> None:
    requests = build_requests(["fake", "fake", "other"], ADAPTERS)

    assert [source_key_from_request(request) for request in requests] == [
        "fake",
        "other",
    ]


def test_build_requests_rejects_unknown_adapter() -> None:
    with pytest.raises(ValueError, match="unknown adapter key"):
        build_requests(["missing"], ADAPTERS)


def test_build_requests_rejects_adapter_without_base_url() -> None:
    with pytest.raises(ValueError, match="base_url"):
        build_requests(["nou"], {"nou": NoUrlAdapter})


def test_source_key_from_request_refuses_unlabelled_request() -> None:
    request = Request.from_url("https://example.test/", unique_key="unrelated")

    with pytest.raises(ValueError, match="refusing to guess"):
        source_key_from_request(request)


def test_run_one_source_closes_storage_and_summarizes(monkeypatch) -> None:
    opened: list[str] = []
    closed: list[bool] = []
    captured: dict[str, object] = {}

    class FakeStorage:
        def close(self) -> None:
            closed.append(True)

    def fake_open_storage(db_path: str) -> FakeStorage:
        opened.append(db_path)
        return FakeStorage()

    def fake_run_source(storage, adapter, key, **kwargs):
        captured.update(
            {
                "storage": storage,
                "adapter": adapter,
                "key": key,
                "kwargs": kwargs,
            }
        )
        return {
            "result": RunResult(found=3, created=1, updated=1, failed=1),
            "ops": {"alert": None},
        }

    monkeypatch.setattr(worker, "open_storage", fake_open_storage)
    monkeypatch.setattr(worker, "run_source", fake_run_source)

    summary = worker.run_one_source(
        "fake",
        adapters=ADAPTERS,
        db_path="scratch.db",
        offline=True,
        enrich_details=True,
        enrich_limit=7,
    )

    assert opened == ["scratch.db"]
    assert closed == [True]
    assert captured["key"] == "fake"
    assert captured["kwargs"] == {"enrich_details": True, "enrich_limit": 7}
    assert isinstance(captured["adapter"], FakeAdapter)
    assert captured["adapter"].offline is True
    assert summary == {
        "adapter": "fake",
        "source": "Fake Source",
        "status": "partial",
        "found": 3,
        "created": 1,
        "updated": 1,
        "unchanged": 0,
        "failed": 1,
        "enriched": 0,
        "detail_failures": 0,
        "errors": [],
        "alert": False,
    }


def test_dry_run_plans_without_a_crawler() -> None:
    report = asyncio.run(
        crawl(["fake", "other"], adapters=ADAPTERS, db_path="unused.db", dry_run=True)
    )

    assert report["requests"] == 2
    assert report["summaries"] == []
    assert [item["adapter"] for item in report["planned"]] == ["fake", "other"]


def test_offline_crawlee_run_collects_ppra_fixtures(tmp_path) -> None:
    db_path = str(tmp_path / "crawl.db")
    report = asyncio.run(
        crawl(
            ["ppra_epms"],
            adapters={"ppra_epms": PPRAEpmsAdapter},
            db_path=db_path,
            offline=True,
            storage_dir=str(tmp_path / "crawlee"),
        )
    )

    assert report["requests"] == 1
    assert len(report["summaries"]) == 1
    summary = report["summaries"][0]
    assert summary["adapter"] == "ppra_epms"
    assert summary["status"] == "ok"
    assert summary["found"] > 0
    assert (
        summary["created"] + summary["updated"] + summary["unchanged"]
        == summary["found"]
    )

    storage = Storage(db_path)
    try:
        assert storage.count_opportunities() > 0
    finally:
        storage.close()


def test_compliance_refusal_is_isolated_in_the_queue(tmp_path) -> None:
    """An unregistered adapter is refused without stopping the run."""
    report = asyncio.run(
        crawl(
            ["fake"],
            adapters=ADAPTERS,
            db_path=str(tmp_path / "refused.db"),
            storage_dir=str(tmp_path / "crawlee"),
        )
    )

    summary = report["summaries"][0]
    assert summary["status"] == "refused"
    assert "REFUSING TO CRAWL" in summary["errors"][0]
    assert getattr(report["statistics"], "requests_failed", 0) == 0
