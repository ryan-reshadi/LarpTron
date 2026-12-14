"""Structured worker protocol: validation, bounds, rounds and approvals."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ultron.broker import (
    Access,
    Approval,
    BrokerPolicy,
    BrokerStore,
    Operation,
    Parameter,
    ServiceBroker,
    set_broker,
)
from ultron.tools.approval_store import STATUS_APPROVED, ApprovalStore
from ultron.workers import (
    DelegationDisabled,
    FakeWorker,
    TaskStatus,
    WorkerManager,
    WorkerRegistry,
)
from ultron.workers.protocol import (
    CorrelationError,
    DuplicateMessage,
    MalformedMessage,
    MessageTooLarge,
    ProtocolError,
    RoundLimitExceeded,
    UnknownMessageType,
    UnsupportedVersion,
    WorkerProtocol,
    parse_message,
)
from ultron.workers.store import WorkerStore


class DemoIntegration:
    service = "demo"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def operations(self):
        return [
            Operation(
                service="demo",
                name="lookup",
                description="Read one item.",
                access=Access.READ,
                parameters={
                    "name": Parameter(str, required=True, max_length=100)
                },
                handler=self.lookup,
            ),
            Operation(
                service="demo",
                name="create",
                description="Create one item.",
                access=Access.WRITE,
                approval=Approval.REQUIRED,
                parameters={
                    "name": Parameter(str, required=True, max_length=100)
                },
                handler=self.create,
                verify=lambda context, params, data: None,
            ),
        ]

    def status(self):
        return {"configured": True}

    def lookup(self, context, params):
        self.calls.append(("lookup", dict(params)))
        return {"name": params["name"], "value": 1}

    def create(self, context, params):
        self.calls.append(("create", dict(params)))
        return {"id": "item-1", "name": params["name"]}


@pytest.fixture
def store(tmp_path):
    database = WorkerStore(tmp_path / "workers.db")
    yield database
    database.close()


@pytest.fixture
def approvals(tmp_path):
    database = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    yield database
    database.close()


@pytest.fixture
def integration():
    return DemoIntegration()


@pytest.fixture
def broker(tmp_path, integration, approvals):
    instance = ServiceBroker(
        policy=BrokerPolicy(services={"demo"}, allow_writes=True),
        store=BrokerStore(tmp_path / "broker.db"),
        approvals=approvals,
    )
    instance.register(integration)
    set_broker(instance)
    yield instance
    set_broker(None)
    instance.close()


@pytest.fixture
def protocol(store, broker, approvals):
    return WorkerProtocol(store, broker, approvals)


@pytest.fixture
def task(store):
    return store.create_task(
        title="Protocol task", provider="fake", review_required=False
    )


def message(task_id: str, kind: str, **fields) -> dict:
    body = {
        "protocol_version": "1",
        "type": kind,
        "workflow_id": task_id,
        "request_id": "req-1",
        "worker_id": "worker-1",
    }
    body.update(fields)
    return body


def test_information_request_returns_a_broker_result(protocol, task, store, broker):
    response = protocol.handle(
        task.id,
        message(
            task.id,
            "information_request",
            service="demo",
            operation="lookup",
            parameters={"name": "alpha"},
        ),
    )
    assert response["type"] == "information_response"
    assert response["status"] == "ok"
    assert response["response_to"] == "req-1"
    assert response["data"]["result"]["data"] == {"name": "alpha", "value": 1}
    kinds = [event["event_type"] for event in store.list_events(task.id)]
    assert "information_requested" in kinds
    assert "information_returned" in kinds
    stored = store.get_worker_message(task.id, "req-1")
    assert stored["status"] == "ok"
    assert stored["response"]["type"] == "information_response"


def test_information_request_cannot_run_a_write(protocol, task, store):
    with pytest.raises(ProtocolError) as caught:
        protocol.handle(
            task.id,
            message(
                task.id,
                "information_request",
                service="demo",
                operation="create",
                parameters={"name": "x"},
            ),
        )
    assert caught.value.code == "not_permitted"
    assert store.get_worker_message(task.id, "req-1")["status"] == "rejected"


def test_action_requires_approval_then_runs_once(
    protocol, task, store, approvals, integration
):
    request = message(
        task.id,
        "action_request",
        service="demo",
        operation="create",
        parameters={"name": "new item"},
        idempotency_key="action-1",
    )
    pending = protocol.handle(task.id, request)
    assert pending["status"] == "pending_approval"
    approval_id = pending["data"]["approval_id"]
    action = approvals.get_action(approval_id)
    assert action.action_type == "broker_operation"
    assert action.status == "pending"
    assert action.payload["task_id"] == task.id
    assert action.payload["payload_hash"] == pending["data"]["payload_hash"]
    assert any(
        event["event_type"] == "approval_requested"
        for event in store.list_events(task.id)
    )
    assert integration.calls == []

    approvals.update_status(approval_id, STATUS_APPROVED)
    approved_request = {
        **request,
        "request_id": "req-2",
        "approval_id": approval_id,
    }
    result = protocol.handle(task.id, approved_request)
    assert result["status"] == "ok"
    assert result["data"]["verified"] is True
    assert integration.calls == [("create", {"name": "new item"})]
    assert approvals.get_action(approval_id).status == "executed"
    assert any(
        event["event_type"] == "action_completed"
        for event in store.list_events(task.id)
    )


def test_replayed_request_is_not_executed_twice(protocol, task, integration):
    request = message(
        task.id,
        "information_request",
        service="demo",
        operation="lookup",
        parameters={"name": "alpha"},
    )
    first = protocol.handle(task.id, request)
    second = protocol.handle(task.id, request)
    assert second["replayed"] is True
    assert second["data"] == first["data"]
    assert len(integration.calls) == 1


def test_duplicate_in_flight_message_is_refused(protocol, task, store):
    store.reserve_worker_message(
        task.id,
        request_id="req-1",
        message_type="progress_update",
        worker_id="worker-1",
    )
    with pytest.raises(DuplicateMessage):
        protocol.handle(task.id, message(task.id, "progress_update"))


def test_stale_in_flight_message_becomes_uncertain(
    tmp_path, broker, approvals, integration
):
    now = [1000.0]
    store = WorkerStore(tmp_path / "stale.db", clock=lambda: now[0])
    task = store.create_task(title="Stale", provider="fake")
    store.reserve_worker_message(
        task.id,
        request_id="req-1",
        message_type="action_request",
        worker_id="worker-1",
    )
    now[0] += 600
    protocol = WorkerProtocol(store, broker, approvals, stale_after=60)
    response = protocol.handle(
        task.id,
        message(
            task.id,
            "action_request",
            service="demo",
            operation="create",
            parameters={"name": "maybe"},
            idempotency_key="stale-1",
        ),
    )
    assert response["status"] == "error"
    assert response["error"]["code"] == "message_outcome_uncertain"
    assert integration.calls == [], "a stale request must not run its action"
    assert store.get_worker_message(task.id, "req-1")["status"] == "uncertain"
    store.close()


def test_secret_parameters_are_not_persisted(protocol, task, store):
    response = protocol.handle(
        task.id,
        message(
            task.id,
            "action_request",
            service="demo",
            operation="create",
            parameters={"api_token": "SK-SECRET-123"},
            idempotency_key="secret-1",
        ),
    )
    assert response["status"] == "error"
    stored = store.get_worker_message(task.id, "req-1")
    assert stored["payload"]["parameters"] == {"api_token": "[redacted]"}
    assert "SK-SECRET-123" not in json.dumps(stored)


def test_timeout_claim_is_stored(protocol, task, store):
    protocol.handle(
        task.id,
        message(task.id, "progress_update", timeout_seconds=30),
    )
    assert store.get_worker_message(task.id, "req-1")["payload"][
        "timeout_seconds"
    ] == 30


def test_failed_subtask_creation_finalizes_the_message(protocol, task, store):
    def spawn(subtask, parent_id):
        raise RuntimeError("spawn failed")

    request = message(
        task.id,
        "task_decomposition",
        subtasks=[{"title": "One"}],
    )
    with pytest.raises(ProtocolError):
        protocol.handle(task.id, request, spawn=spawn)
    stored = store.get_worker_message(task.id, "req-1")
    assert stored["status"] == "error"
    replay = protocol.handle(task.id, request, spawn=spawn)
    assert replay["replayed"] is True
    assert replay["error"]["code"] == "internal_error"


def test_refused_subtask_creation_returns_a_typed_error(protocol, task, store):
    def spawn(subtask, parent_id):
        raise DelegationDisabled("workers are off")

    response = protocol.handle(
        task.id,
        message(
            task.id,
            "task_decomposition",
            subtasks=[{"title": "One"}],
        ),
        spawn=spawn,
    )
    assert response["status"] == "error"
    assert response["error"]["message"] == "workers are off"
    assert store.get_worker_message(task.id, "req-1")["status"] == "error"


def test_unknown_field_is_rejected(protocol, task):
    with pytest.raises(MalformedMessage):
        protocol.handle(
            task.id, message(task.id, "progress_update", surprise="value")
        )


def test_unknown_type_and_version_are_rejected(protocol, task):
    with pytest.raises(UnknownMessageType):
        protocol.handle(task.id, message(task.id, "run_shell"))
    with pytest.raises(UnsupportedVersion):
        protocol.handle(
            task.id,
            message(task.id, "progress_update", protocol_version="2"),
        )


def test_message_size_cap_allows_one_large_string(protocol, task):
    accepted = protocol.handle(
        task.id,
        message(
            task.id,
            "final_report",
            request_id="req-big-ok",
            summary="x" * (60 * 1024),
        ),
    )
    assert accepted["status"] == "recorded"
    with pytest.raises(MalformedMessage):
        protocol.handle(
            task.id,
            message(
                task.id,
                "final_report",
                request_id="req-big-no",
                summary="x" * (60 * 1024 + 1),
            ),
        )


def test_whole_message_size_cap(protocol, task):
    with pytest.raises(MessageTooLarge):
        protocol.handle(task.id, "{" + " " * (97 * 1024) + "}")


def test_deep_and_wide_payloads_are_bounded(protocol, task):
    nested: dict = {"leaf": "x"}
    for _ in range(12):
        nested = {"next": nested}
    with pytest.raises(MalformedMessage):
        protocol.handle(
            task.id,
            message(
                task.id,
                "information_request",
                service="demo",
                operation="lookup",
                parameters=nested,
            ),
        )


class Hostile(Mapping):
    """A mapping whose iteration raises, like the D11 audit probe."""

    def __getitem__(self, key):
        raise KeyError(key)

    def __iter__(self) -> Iterator:
        raise RuntimeError("hostile mapping")

    def __len__(self) -> int:
        return 0


def test_hostile_mapping_becomes_a_typed_error():
    with pytest.raises(MalformedMessage):
        parse_message(Hostile())
    with pytest.raises(MalformedMessage):
        parse_message(
            {
                "protocol_version": "1",
                "type": "information_request",
                "workflow_id": "task-1",
                "request_id": "req-1",
                "worker_id": "worker-1",
                "service": "demo",
                "operation": "lookup",
                "parameters": {"nested": Hostile()},
            }
        )


def test_correlation_and_workflow_must_match(protocol, task):
    with pytest.raises(CorrelationError):
        protocol.handle(
            task.id,
            message(
                task.id,
                "progress_update",
                response_to="resp-unknown",
            ),
        )
    with pytest.raises(CorrelationError):
        protocol.handle(
            "task-other", message(task.id, "progress_update")
        )
    protocol.handle(task.id, message(task.id, "progress_update"))
    accepted = protocol.handle(
        task.id,
        message(
            task.id,
            "progress_update",
            request_id="req-2",
            response_to="resp-req-1",
        ),
    )
    assert accepted["status"] == "recorded"


def test_terminal_task_refuses_messages(protocol, store):
    task = store.create_task(title="done", provider="fake")
    store.finish_task(
        task.id, status=TaskStatus.CANCELLED, event_type="cancelled"
    )
    with pytest.raises(ProtocolError):
        protocol.handle(task.id, message(task.id, "progress_update"))


def test_round_limit(store, broker, approvals, task):
    limited = WorkerProtocol(
        store, broker, approvals, max_messages=1, max_information_requests=1
    )
    limited.handle(task.id, message(task.id, "progress_update"))
    with pytest.raises(RoundLimitExceeded):
        limited.handle(
            task.id,
            message(task.id, "progress_update", request_id="req-2"),
        )


def test_progress_is_persisted(protocol, task, store):
    response = protocol.handle(
        task.id,
        message(
            task.id,
            "progress_update",
            message="half way",
            progress=40,
            phase="research",
        ),
    )
    assert response["status"] == "recorded"
    updated = store.require_task(task.id)
    assert updated.progress == 40
    latest = store.latest_event(task.id)
    assert latest["event_type"] == "progress_reported"
    assert latest["data"]["phase"] == "research"


def test_final_report_is_a_claim_not_a_completion(protocol, task, store):
    response = protocol.handle(
        task.id,
        message(
            task.id,
            "final_report",
            summary="Everything is done, I promise.",
            artifacts=[{"path": "report.md", "sha256": "a" * 64}],
        ),
    )
    assert response["status"] == "recorded"
    assert response["data"]["accepted"] is False
    assert store.require_task(task.id).status is TaskStatus.PENDING


def test_decomposition_proposal(protocol, task, store):
    spawned: list[tuple[dict, str]] = []

    def spawn(subtask, parent_id):
        spawned.append((dict(subtask), parent_id))
        return {"id": f"child-{len(spawned)}", "status": "pending"}

    response = protocol.handle(
        task.id,
        message(
            task.id,
            "task_decomposition",
            subtasks=[
                {"title": "One", "description": "First"},
                {"title": "Two", "depends_on": ["One"]},
            ],
        ),
        spawn=spawn,
    )
    assert response["status"] == "accepted"
    assert [item["task_id"] for item in response["data"]["subtasks"]] == [
        "child-1",
        "child-2",
    ]
    assert [item[1] for item in spawned] == [task.id, task.id]
    with pytest.raises(MalformedMessage):
        protocol.handle(
            task.id,
            message(
                task.id,
                "task_decomposition",
                request_id="req-many",
                subtasks=[{"title": f"T{index}"} for index in range(7)],
            ),
        )


def test_policy_denial_is_a_structured_response(store, task, tmp_path):
    broker = ServiceBroker(
        policy=BrokerPolicy(services=set(), allow_writes=False),
        store=BrokerStore(tmp_path / "deny.db"),
    )
    broker.register(DemoIntegration())
    protocol = WorkerProtocol(store, broker, None)
    response = protocol.handle(
        task.id,
        message(
            task.id,
            "information_request",
            service="demo",
            operation="lookup",
            parameters={"name": "x"},
        ),
    )
    assert response["status"] == "error"
    assert response["error"]["code"] == "operation_denied"
    broker.close()


def _manager(store, approvals):
    registry = WorkerRegistry()
    registry.register(FakeWorker())
    return WorkerManager(
        store,
        registry,
        auto_recover=False,
        approval_store_factory=lambda: approvals,
        policy_check=lambda _name: True,
    )


def test_status_shows_waiting_for_approval(store, approvals, broker):
    manager = _manager(store, approvals)
    task = manager.create_task(title="Needs approval", provider="fake")
    response = manager.ingest_worker_message(
        task["id"],
        message(
            task["id"],
            "action_request",
            service="demo",
            operation="create",
            parameters={"name": "status item"},
            idempotency_key="status-1",
        ),
    )
    assert response["status"] == "pending_approval"
    status = manager.status(task["id"])
    assert status["status"] == "pending"
    assert status["display_state"] == "waiting_for_approval"
    assert status["pending_approvals"][0]["operation"] == "demo.create"
    assert status["pending_approvals"][0]["id"] == response["data"]["approval_id"]
    listed = manager.list_tasks()
    assert listed[0]["display_state"] == "waiting_for_approval"
    assert listed[0]["pending_approvals"][0]["id"] == response["data"]["approval_id"]
    manager.close(close_store=False)


def test_messages_route_and_origin_guard(store, approvals, broker):
    manager = _manager(store, approvals)
    from ultron.server.worker_routes import router

    app = FastAPI()
    app.include_router(router)
    app.state.worker_manager = manager
    task = manager.create_task(title="Routed", provider="fake")
    manager.ingest_worker_message(
        task["id"],
        message(
            task["id"],
            "information_request",
            service="demo",
            operation="lookup",
            parameters={"name": "routed"},
        ),
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        listed = client.get(f"/v1/ultron/workers/tasks/{task['id']}/messages")
        assert listed.status_code == 200, listed.text
        assert listed.json()["count"] == 1
        assert listed.json()["messages"][0]["message_type"] == "information_request"
        refused = client.get(
            f"/v1/ultron/workers/tasks/{task['id']}/messages",
            headers={"origin": "https://evil.example"},
        )
        assert refused.status_code == 403
    manager.close(close_store=False)
