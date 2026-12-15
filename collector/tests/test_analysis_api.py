"""Offline tests for the selected-tender analysis API routes."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from models import NormalizedOpportunity

from api import create_app


class FakeJobs:
    def __init__(self) -> None:
        self.started: list[tuple[int, bool]] = []
        self.running = False

    def start(self, opportunity_id: int, *, force: bool = False) -> bool:
        self.started.append((opportunity_id, force))
        self.running = True
        return True

    def is_running(self, opportunity_id: int) -> bool:
        return self.running

    def shutdown(self) -> None:
        pass


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_ENABLED", "1")
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_ALLOW_UNAUTHENTICATED", "1")
    monkeypatch.delenv("TENDERSCOUT_ANALYSIS_TOKEN", raising=False)
    application = create_app(tmp_path / "analysis-api.db")
    application.state.analysis_jobs = FakeJobs()
    with TestClient(application) as client:
        storage = application.state.storage
        source_id = storage.get_or_create_source("EPADS", "EpadsAdapter")
        storage.upsert_opportunity(
            NormalizedOpportunity(
                external_id="233733",
                title="Supply of Laptops",
                source_url="https://epads.gov.pk/opportunities/233733",
                source_name="EPADS",
            ),
            source_id,
        )
        row = storage.conn.execute(
            "SELECT id FROM opportunities WHERE external_id = '233733'"
        ).fetchone()
        yield client, storage, int(row["id"])


def test_the_feature_flag_hides_the_new_routes(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("TENDERSCOUT_ANALYSIS_ENABLED", raising=False)
    app = create_app(tmp_path / "off.db")
    with TestClient(app) as client:
        assert client.get("/opportunities/1/analysis/run").status_code == 404
        assert client.post("/opportunities/1/analysis", json={}).status_code == 404


def test_a_start_queues_one_job_and_the_status_is_not_started(app) -> None:
    client, _storage, opportunity_id = app
    response = client.post(
        f"/opportunities/{opportunity_id}/analysis", json={"force": True}
    )
    assert response.status_code == 202
    assert response.json()["started"] is True
    assert client.app.state.analysis_jobs.started == [(opportunity_id, True)]

    status = client.get(f"/opportunities/{opportunity_id}/analysis/run")
    assert status.status_code == 200
    assert status.json()["status"] == "pending"


def test_the_token_is_required_when_configured(app, monkeypatch) -> None:
    client, _storage, opportunity_id = app
    monkeypatch.setenv("TENDERSCOUT_ANALYSIS_TOKEN", "secret")
    denied = client.get(f"/opportunities/{opportunity_id}/analysis/run")
    assert denied.status_code == 401
    allowed = client.get(
        f"/opportunities/{opportunity_id}/analysis/run",
        headers={"X-Analysis-Token": "secret"},
    )
    assert allowed.status_code == 200


def test_a_stored_result_is_returned_with_fields_and_documents(app) -> None:
    client, storage, opportunity_id = app
    storage.upsert_tender_analysis(
        opportunity_id,
        status="ready",
        stage="done",
        provider="gemini",
        model="gemini-test",
        result=json.dumps(
            {
                "fields": {
                    "summary": {
                        "value": "Supply of laptops.",
                        "evidence_quote": None,
                        "document": None,
                        "page": None,
                        "verified": False,
                        "status": "not_found",
                    }
                }
            }
        ),
        sources=json.dumps(
            {
                "page_url": "https://epads.gov.pk/opportunities/233733",
                "notes": ["read"],
                "documents": [
                    {
                        "url": "https://pa.epads.gov.pk/sbd",
                        "name": "SBD",
                        "label": "Bidding document",
                        "kind": "embedded viewer",
                        "status": "ok",
                        "status_reason": None,
                    }
                ],
            }
        ),
    )
    response = client.get(f"/opportunities/{opportunity_id}/analysis/run")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["summary"] == "Supply of laptops."
    assert body["documents"][0]["label"] == "Bidding document"
    assert body["documents"][0]["status"] == "ok"


def test_chat_passes_the_question_to_the_stored_pages(app, monkeypatch) -> None:
    client, _storage, opportunity_id = app
    seen: list[tuple[int, str, str | None]] = []

    def fake_chat(storage, opportunity_id, question, user_id=None):  # noqa: ANN001
        seen.append((opportunity_id, question, user_id))
        return {"answer": "Two percent.", "citations": [], "retrieved": []}

    monkeypatch.setattr("api.tender_chat_service", fake_chat)
    response = client.post(
        f"/opportunities/{opportunity_id}/chat",
        json={"question": "What is the bid security?", "user_id": "device-a"},
    )
    assert response.status_code == 200
    assert response.json()["answer"] == "Two percent."
    assert seen == [(opportunity_id, "What is the bid security?", "device-a")]


def test_a_fresh_running_claim_from_another_worker_is_not_overwritten(app) -> None:
    client, storage, opportunity_id = app
    storage.upsert_tender_analysis(
        opportunity_id, status="running", stage="discovering"
    )
    response = client.post(
        f"/opportunities/{opportunity_id}/analysis", json={}
    )
    assert response.status_code == 202
    assert response.json()["started"] is False
    assert response.json()["status"] == "running"
    assert client.app.state.analysis_jobs.started == []
    assert storage.get_tender_analysis(opportunity_id)["status"] == "running"
