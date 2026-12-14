"""HTTP behaviour of the worker routes."""

from __future__ import annotations

import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ultron.server.worker_routes import router
from ultron.workers import FakeWorker, TaskStatus, WorkerManager, WorkerRegistry


@pytest.fixture
def client(store, approvals):
    registry = WorkerRegistry()
    registry.register(FakeWorker())
    manager = WorkerManager(
        store,
        registry,
        auto_recover=False,
        approval_store_factory=lambda: approvals,
        policy_check=lambda _name: True,
    )
    app = FastAPI()
    app.include_router(router)
    app.state.worker_manager = manager
    with TestClient(app, base_url="http://127.0.0.1") as test_client:
        yield test_client
    manager.close(close_store=False)


def _create(client, **overrides):
    body = {
        "title": "API task",
        "description": "Do the thing.",
        "metadata": {"fake": {"summary": "API done."}},
    }
    body.update(overrides)
    return client.post("/v1/ultron/workers/tasks", json=body)


def _task(client, task_id):
    return client.get(f"/v1/ultron/workers/tasks/{task_id}").json()


def test_create_status_result_and_changes(client, wait_for):
    response = _create(client)
    assert response.status_code == 200, response.text
    task_id = response.json()["task"]["id"]

    wait_for(
        lambda: _task(client, task_id).get("status") == TaskStatus.COMPLETED.value
    )
    status = _task(client, task_id)
    assert status["provider"] == "fake"
    assert status["review_status"] == "review_required"

    result = client.get(f"/v1/ultron/workers/tasks/{task_id}/result")
    assert result.status_code == 200
    assert result.json()["result"]["summary"] == "API done."

    changes = client.get(f"/v1/ultron/workers/tasks/{task_id}/changes")
    assert changes.status_code == 200
    assert changes.json()["changes"] == []

    events = client.get(f"/v1/ultron/workers/tasks/{task_id}/events")
    assert events.status_code == 200
    kinds = [event["event_type"] for event in events.json()["events"]]
    assert "task_created" in kinds and "completed" in kinds

    listing = client.get("/v1/ultron/workers/tasks")
    assert listing.status_code == 200
    assert listing.json()["count"] == 1


def test_result_before_completion_is_a_conflict(client):
    gate = threading.Event()
    manager = client.app.state.worker_manager
    manager.registry.get("fake").gate = gate
    task_id = _create(client).json()["task"]["id"]
    response = client.get(f"/v1/ultron/workers/tasks/{task_id}/result")
    assert response.status_code == 409
    manager.cancel(task_id)
    gate.set()


def test_unknown_task_is_404(client):
    assert client.get("/v1/ultron/workers/tasks/task-missing").status_code == 404
    assert (
        client.post("/v1/ultron/workers/tasks/task-missing/cancel").status_code
        == 404
    )


def test_invalid_status_filter_is_400(client):
    response = client.get("/v1/ultron/workers/tasks?status=nonsense")
    assert response.status_code == 400


def test_unknown_provider_is_rejected(client):
    response = _create(client, provider="nope")
    assert response.status_code == 400


def test_disabled_provider_is_unavailable(client, monkeypatch):
    monkeypatch.setenv("ULTRON_WORKER_DISABLED", "fake")
    response = _create(client)
    assert response.status_code == 503


def test_cancel_endpoint(client):
    gate = threading.Event()
    manager = client.app.state.worker_manager
    manager.registry.get("fake").gate = gate
    task_id = _create(client).json()["task"]["id"]
    response = client.post(f"/v1/ultron/workers/tasks/{task_id}/cancel")
    assert response.status_code == 200
    assert response.json()["task"]["status"] == TaskStatus.CANCELLED.value
    gate.set()


def test_review_endpoint_creates_approval(client, wait_for):
    task_id = _create(
        client,
        metadata={
            "fake": {
                "summary": "API done.",
                "files": [{"path": "x.py", "change_type": "modified"}],
            }
        },
    ).json()["task"]["id"]
    wait_for(
        lambda: _task(client, task_id).get("status") == TaskStatus.COMPLETED.value
    )
    response = client.post(f"/v1/ultron/workers/tasks/{task_id}/review")
    assert response.status_code == 200
    review = response.json()["review"]
    assert review["review_status"] == "review_required"
    assert review["approval_id"]


def test_policy_off_blocks_task_creation(client):
    client.app.state.worker_manager._policy_check = lambda _name: False
    assert _create(client).status_code == 403


def test_no_apply_or_merge_endpoint_exists(client):
    paths = {route.path for route in client.app.routes}
    assert not any("apply" in path or "merge" in path for path in paths)


def test_rejects_foreign_origin_for_writes(client):
    response = client.post(
        "/v1/ultron/workers/tasks",
        json={"title": "x", "description": "y"},
        headers={"origin": "http://evil.example"},
    )
    assert response.status_code == 403
