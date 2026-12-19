"""Tests for the all-source detail crawler and the 5-hour registry cadence."""

from __future__ import annotations

import pytest
from adapters.base import RunResult
from compliance import ComplianceError
from registry import SOURCE_REGISTRY

from scripts import detail_crawl_all as dca


class _Storage:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Adapter:
    source_name = "Test Source"

    def __init__(self, *, offline: bool = False) -> None:
        self.offline = offline


def test_registry_uses_five_hour_frequency_for_every_active_source() -> None:
    active = [spec for spec in SOURCE_REGISTRY.values() if spec.active]
    assert active
    assert all(spec.crawl_frequency == "every 5h" for spec in active)


def test_priority_selection_includes_requested_sources() -> None:
    assert dca.selected_keys(priority_only=True) == list(dca.PRIORITY_KEYS)
    assert dca.selected_keys(sources="epads,world_bank") == ["epads", "world_bank"]


def test_default_order_starts_with_priority_sources() -> None:
    keys = dca.selected_keys()
    assert keys[:3] == list(dca.PRIORITY_KEYS)
    assert len(keys) == len(SOURCE_REGISTRY)


def test_crawl_all_enriches_every_listed_tender(monkeypatch) -> None:
    calls = []
    storage = _Storage()

    def fake_run(storage_arg, adapter, key, **kwargs):
        calls.append((key, kwargs))
        return {"result": RunResult(found=7, created=1, enriched=6)}

    monkeypatch.setattr(dca, "ADAPTERS", {key: _Adapter for key in SOURCE_REGISTRY})
    monkeypatch.setattr(dca, "open_storage", lambda _path: storage)
    monkeypatch.setattr(dca, "run_source", fake_run)

    report = dca.crawl_all("local.db", sources="epads,world_bank")

    assert [key for key, _ in calls] == ["epads", "world_bank"]
    for _key, kwargs in calls:
        assert kwargs["enrich_details"] is True
        assert kwargs["generic_detail"] is True
        assert kwargs["enrich_limit"] is None
    assert report["sources"]["epads"]["enriched"] == 6
    assert report["sources"]["world_bank"]["status"] == "ok"
    assert storage.closed is True


def test_slow_source_uses_a_bounded_detail_limit(monkeypatch) -> None:
    calls = []

    def fake_run(storage_arg, adapter, key, **kwargs):
        calls.append(kwargs)
        return {"result": RunResult(found=2, enriched=1)}

    monkeypatch.setattr(dca, "ADAPTERS", {key: _Adapter for key in SOURCE_REGISTRY})
    monkeypatch.setattr(dca, "open_storage", lambda _path: _Storage())
    monkeypatch.setattr(dca, "run_source", fake_run)

    report = dca.crawl_all("local.db", sources="pakrail")

    assert calls[0]["enrich_limit"] == dca.DETAIL_LIMITS["pakrail"]
    assert (
        report["sources"]["pakrail"]["enrich_limit_applied"]
        == dca.DETAIL_LIMITS["pakrail"]
    )


def test_lock_prevents_overlapping_runs(tmp_path) -> None:
    lock_path = tmp_path / "crawl.lock"
    lock = dca._acquire_lock(lock_path)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            dca._acquire_lock(lock_path)
    finally:
        dca._release_lock(lock)
    second = dca._acquire_lock(lock_path)
    dca._release_lock(second)


def test_blocked_source_does_not_stop_other_sources(monkeypatch) -> None:
    storage = _Storage()

    def fake_run(storage_arg, adapter, key, **kwargs):
        if key == "epads":
            raise ComplianceError("robots.txt disallows this source")
        return {"result": RunResult(found=2, enriched=1)}

    monkeypatch.setattr(dca, "ADAPTERS", {key: _Adapter for key in SOURCE_REGISTRY})
    monkeypatch.setattr(dca, "open_storage", lambda _path: storage)
    monkeypatch.setattr(dca, "run_source", fake_run)

    report = dca.crawl_all("local.db", sources="epads,world_bank")

    assert report["sources"]["epads"]["status"] == "blocked"
    assert "robots.txt" in report["sources"]["epads"]["reason"]
    assert report["sources"]["world_bank"]["status"] == "ok"
    assert storage.closed is True
