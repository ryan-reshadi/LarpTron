"""End-to-end: a task through the public API reaches the broker and approval.

The test enters through ``POST /v1/ultron/workers/tasks``. The real manager
dispatches the production ``local`` provider, which sends protocol messages
through the manager's channel. The test then approves the action through the
normal approval route and reads the completed task and its audit trail.

Nothing here calls the protocol parser, the broker or the manager directly to
make a request. Only fixture setup uses those objects.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ultron.broker import (
    BrokerPolicy,
    BrokerStore,
    ServiceBroker,
    WorkspaceIntegration,
    set_broker,
)
from ultron.server.approval_routes import router as approval_router
from ultron.server.worker_routes import router as worker_router
from ultron.tools.approval_store import STATUS_EXECUTED, ApprovalStore
from ultron.workers import (
    WorkerManager,
    WorkerStore,
    build_registry,
)

TASK_BODY = {
    "title": "Write an approved note",
    "description": "Read the workspace, then write one note with approval.",
    "provider": "local",
    "review_required": False,
    "metadata": {
        "protocol": {
            "steps": [
                {
                    "type": "information_request",
                    "service": "workspace",
                    "operation": "list_notes",
                    "parameters": {},
                },
                {
                    "type": "progress_update",
                    "progress": 50,
                    "message": "about to request the write",
                },
                {
                    "type": "action_request",
                    "service": "workspace",
                    "operation": "write_note",
                    "parameters": {
                        "name": "approved.md",
                        "content": "# Approved\n\nThis note was written once.\n",
                    },
                },
                {
                    "type": "final_report",
                    "summary": "Wrote the approved note.",
                },
            ]
        }
    },
}


@pytest.fixture
def system(tmp_path):
    workspace = tmp_path / "workspace"
    approvals = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    broker = ServiceBroker(
        policy=BrokerPolicy(services={"workspace"}, allow_writes=True),
        store=BrokerStore(tmp_path / "broker.db"),
        approvals=approvals,
    )
    broker.register(WorkspaceIntegration(root=workspace))
    set_broker(broker)
    store = WorkerStore(tmp_path / "workers.db")
    manager = WorkerManager(
        store,
        build_registry(),
        auto_recover=False,
        approval_store_factory=lambda: approvals,
        policy_check=lambda _name: True,
    )
    app = FastAPI()
    app.include_router(worker_router)
    app.include_router(approval_router)
    app.state.worker_manager = manager
    # Do not inject approval_store: the route must use the manager's store,
    # which is the production path after the first worker request.
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield {
            "client": client,
            "manager": manager,
            "approvals": approvals,
            "broker": broker,
            "workspace": workspace,
        }
    manager.close(close_store=True)
    set_broker(None)
    broker.close()
    approvals.close()


def _wait(check, predicate, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = check()
        if predicate(last):
            return last
        time.sleep(0.05)
    raise AssertionError(f"condition not met within {timeout}s: {last!r}")


def _status(client: TestClient, task_id: str) -> dict:
    response = client.get(f"/v1/ultron/workers/tasks/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _create(client: TestClient, **overrides) -> str:
    body = {**TASK_BODY, **overrides}
    response = client.post("/v1/ultron/workers/tasks", json=body)
    assert response.status_code == 200, response.text
    return response.json()["task"]["id"]


def test_task_requests_information_and_an_approved_action(system):
    client = system["client"]
    approvals = system["approvals"]
    broker = system["broker"]
    workspace = system["workspace"]
    task_id = _create(client)

    waiting = _wait(
        lambda: _status(client, task_id),
        lambda data: data.get("display_state") == "waiting_for_approval",
    )
    assert waiting["status"] == "running"
    assert waiting["pending_approvals"], waiting
    action = waiting["pending_approvals"][0]
    assert action["operation"] == "workspace.write_note"

    # Two approval clicks race for the same one-use claim; the broker must
    # still execute exactly one write below.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(client.post, f"/v1/approvals/{action['id']}/approve")
            for _ in range(2)
        ]
        decisions = [future.result() for future in futures]
    assert any(response.status_code == 200 for response in decisions)
    assert all(response.status_code in (200, 409) for response in decisions)

    done = _wait(
        lambda: _status(client, task_id),
        lambda data: data.get("status") == "completed",
    )
    assert done["result_verified"] is True

    result = client.get(f"/v1/ultron/workers/tasks/{task_id}/result")
    assert result.status_code == 200
    payload = result.json()["result"]
    assert payload["verification"]["verified"] is True
    assert payload["artifacts"][0]["path"] == "notes/approved.md"
    assert payload["summary"] == "Wrote the approved note."

    note = workspace / "notes" / "approved.md"
    assert note.read_text(encoding="utf-8").startswith("# Approved")

    messages = client.get(f"/v1/ultron/workers/tasks/{task_id}/messages").json()
    kinds = [item["message_type"] for item in messages["messages"]]
    assert kinds.count("information_request") == 1
    assert kinds.count("action_request") == 2  # first ask, then the approved send
    assert "progress_update" in kinds
    assert kinds.count("final_report") == 1

    events = client.get(f"/v1/ultron/workers/tasks/{task_id}/events").json()
    types = [item["event_type"] for item in events["events"]]
    for expected in (
        "information_requested",
        "information_returned",
        "approval_requested",
        "approval_granted",
        "action_completed",
        "worker_final_report",
    ):
        assert expected in types, (expected, types)

    assert approvals.get_action(action["id"]).status == STATUS_EXECUTED
    audit = broker.store.list_audit(limit=50, task_id=task_id)
    writes = [item for item in audit if item["operation"] == "write_note"]
    executed = [item for item in writes if item["status"] == "ok"]
    refused = [item for item in writes if item["status"] == "rejected"]
    assert len(executed) == 1
    assert len(refused) == 1
    assert refused[0]["error_code"] == "approval_required"
    assert [item for item in audit if item["operation"] == "list_notes"][0][
        "status"
    ] == "ok"
    # The same public approval cannot be claimed again after execution.
    reused = client.post(f"/v1/approvals/{action['id']}/approve")
    assert reused.status_code == 409, reused.text


def test_cancelled_action_writes_nothing(system):
    client = system["client"]
    workspace = system["workspace"]
    task_id = _create(
        client,
        title="Cancelled note",
        metadata={
            "protocol": {
                "steps": [
                    {
                        "type": "action_request",
                        "service": "workspace",
                        "operation": "write_note",
                        "parameters": {
                            "name": "cancelled.md",
                            "content": "must not exist",
                        },
                    }
                ]
            }
        },
    )
    waiting = _wait(
        lambda: _status(client, task_id),
        lambda data: data.get("display_state") == "waiting_for_approval",
    )
    action_id = waiting["pending_approvals"][0]["id"]
    cancelled = client.post(f"/v1/ultron/workers/tasks/{task_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    done = _wait(
        lambda: _status(client, task_id),
        lambda data: data.get("status") == "cancelled",
    )
    assert "display_state" not in done
    listing = client.get("/v1/ultron/workers/tasks").json()["tasks"]
    listed = next(item for item in listing if item["id"] == task_id)
    assert "display_state" not in listed
    pending = client.get("/v1/approvals/pending").json()["actions"]
    assert all(item["id"] != action_id for item in pending)
    assert not (workspace / "notes" / "cancelled.md").exists()


def test_public_message_log_redacts_secret_parameters(system):
    client = system["client"]
    secret = "SK-SECRET-E2E-1234567890"
    task_id = _create(
        client,
        title="Redacted request",
        metadata={
            "protocol": {
                "steps": [
                    {
                        "type": "information_request",
                        "service": "workspace",
                        "operation": "read_note",
                        "parameters": {
                            "name": "missing.md",
                            "api_token": secret,
                        },
                    }
                ]
            }
        },
    )

    _wait(
        lambda: _status(client, task_id),
        lambda data: data.get("status") in ("failed", "completed"),
    )
    messages = client.get(f"/v1/ultron/workers/tasks/{task_id}/messages")
    assert messages.status_code == 200, messages.text
    body = messages.json()
    encoded = json.dumps(body)
    assert secret not in encoded
    requests = [
        item
        for item in body["messages"]
        if item.get("message_type") == "information_request"
    ]
    assert requests
    assert requests[0]["payload"]["parameters"]["api_token"] == "[redacted]"


def test_denied_action_stops_the_task_without_a_write(system):
    client = system["client"]
    workspace = system["workspace"]
    task_id = _create(
        client,
        title="Denied note",
        metadata={
            "protocol": {
                "steps": [
                    {
                        "type": "action_request",
                        "service": "workspace",
                        "operation": "write_note",
                        "parameters": {
                            "name": "denied.md",
                            "content": "must not exist",
                        },
                    }
                ]
            }
        },
    )

    waiting = _wait(
        lambda: _status(client, task_id),
        lambda data: data.get("display_state") == "waiting_for_approval",
    )
    action_id = waiting["pending_approvals"][0]["id"]
    denied = client.post(f"/v1/approvals/{action_id}/deny")
    assert denied.status_code == 200, denied.text

    failed = _wait(
        lambda: _status(client, task_id),
        lambda data: data.get("status") == "failed",
    )
    assert "approve" in (failed.get("error") or "").lower()
    assert not (workspace / "notes" / "denied.md").exists()

    events = client.get(f"/v1/ultron/workers/tasks/{task_id}/events").json()
    types = [item["event_type"] for item in events["events"]]
    assert "approval_denied" in types
    assert "action_completed" not in types
