"""Broker policy, approval, idempotency, verification and audit."""

from __future__ import annotations

import json

import httpx
import pytest

from ultron.broker import (
    ApprovalInvalid,
    ApprovalRequired,
    BrokerError,
    BrokerPolicy,
    BrokerStore,
    ExternalServiceError,
    GitHubIntegration,
    IdempotencyConflict,
    IntegrationUnavailable,
    InvalidParameters,
    NotionIntegration,
    OperationDenied,
    Parameter,
    RateLimited,
    ServiceBroker,
    UnknownOperation,
    UnknownService,
    VerificationFailed,
    payload_hash,
    redact,
)
from ultron.tools.approval_store import STATUS_APPROVED


def _approve(approvals, broker, parameters, operation="create", task_id="task-1"):
    digest = payload_hash("demo", operation, parameters)
    action = approvals.queue_unique_action(
        action_type="broker_operation",
        description="Approve the demo write",
        payload={
            "service": "demo",
            "operation": operation,
            "parameters": redact(parameters),
            "payload_hash": digest,
            "task_id": task_id,
        },
        permission_key=f"broker:demo.{operation}:{digest[:16]}:{task_id}",
        tier="high",
    )
    approvals.update_status(action.id, STATUS_APPROVED)
    return action


# -- policy -----------------------------------------------------------------


def test_default_deny_blocks_a_read(strict_broker):
    with pytest.raises(OperationDenied):
        strict_broker.invoke(
            service="demo", operation="lookup", parameters={"name": "x"}
        )
    records = strict_broker.store.list_audit(limit=1)
    assert records[0]["status"] == "denied"
    assert records[0]["error_code"] == "operation_denied"


def test_unknown_service_and_operation(broker):
    with pytest.raises(UnknownService):
        broker.invoke(service="nope", operation="lookup", parameters={})
    with pytest.raises(UnknownOperation):
        broker.invoke(service="demo", operation="nope", parameters={})


def test_bad_requests_are_audited(broker):
    with pytest.raises(UnknownService):
        broker.invoke(service="nope", operation="lookup", parameters={})
    with pytest.raises(InvalidParameters):
        broker.invoke(service="demo", operation="lookup", parameters={})
    records = broker.store.list_audit(limit=5)
    assert [item["status"] for item in records] == ["rejected", "rejected"]
    assert {item["error_code"] for item in records} == {
        "unknown_service",
        "invalid_parameters",
    }


def test_operation_scope_must_be_granted(broker):
    with pytest.raises(OperationDenied) as caught:
        broker.invoke(service="demo", operation="admin_read", parameters={})
    assert "demo.admin" in str(caught.value)


def test_parameters_are_strict(broker):
    with pytest.raises(InvalidParameters):
        broker.invoke(service="demo", operation="lookup", parameters={})
    with pytest.raises(InvalidParameters):
        broker.invoke(
            service="demo", operation="lookup", parameters={"name": "x", "extra": 1}
        )
    with pytest.raises(InvalidParameters):
        broker.invoke(service="demo", operation="lookup", parameters={"name": 7})


def test_read_result_and_audit(broker, integration):
    result = broker.invoke(
        service="demo", operation="lookup", parameters={"name": "alpha"}
    )
    assert result.data == {"name": "alpha", "value": 42}
    assert result.verified is None
    assert integration.calls == [("lookup", {"name": "alpha"})]
    audit = broker.store.list_audit(limit=1)[0]
    assert audit["status"] == "ok"
    assert audit["detail"]["parameters"] == {"name": "alpha"}


# -- approval ---------------------------------------------------------------


def test_write_without_idempotency_key_is_refused(broker):
    with pytest.raises(InvalidParameters):
        broker.invoke(
            service="demo", operation="plain_write", parameters={"name": "x"}
        )


def test_write_needs_approval(broker, integration):
    with pytest.raises(ApprovalRequired) as caught:
        broker.invoke(
            service="demo",
            operation="create",
            parameters={"name": "x"},
            idempotency_key="k1",
        )
    assert caught.value.payload_hash == payload_hash("demo", "create", {"name": "x"})
    assert integration.calls == []


def test_approval_is_bound_to_the_exact_payload(broker, approvals):
    action = approvals.queue_unique_action(
        action_type="broker_operation",
        description="Different payload",
        payload={
            "service": "demo",
            "operation": "create",
            "payload_hash": payload_hash("demo", "create", {"name": "other"}),
            "task_id": "task-1",
        },
        permission_key="broker:demo.create:wrong:task-1",
        tier="high",
    )
    approvals.update_status(action.id, STATUS_APPROVED)
    with pytest.raises(ApprovalInvalid):
        broker.invoke(
            service="demo",
            operation="create",
            parameters={"name": "x"},
            idempotency_key="k1",
            approval_id=action.id,
            task_id="task-1",
        )


def test_concurrent_approval_use_runs_once(broker, approvals, integration):
    from concurrent.futures import ThreadPoolExecutor

    parameters = {"name": "race item"}
    action = _approve(approvals, broker, parameters)
    integration.delay = 0.2

    def call(index: int):
        return broker.invoke(
            service="demo",
            operation="create",
            parameters=parameters,
            idempotency_key=f"race-{index}",
            approval_id=action.id,
            task_id="task-1",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call, index) for index in range(2)]
    outcomes = []
    for future in futures:
        try:
            outcomes.append(future.result())
        except Exception as exc:  # noqa: BLE001 - the other caller must refuse
            outcomes.append(exc)
    assert sum(1 for item in outcomes if isinstance(item, ApprovalInvalid)) == 1
    assert sum(1 for item in outcomes if not isinstance(item, Exception)) == 1
    assert [call[0] for call in integration.calls].count("create") == 1
    assert approvals.get_action(action.id).status == "executed"


def test_claim_is_exclusive_and_deny_cannot_override_it(approvals):
    action = approvals.queue_unique_action(
        action_type="broker_operation",
        description="Claim probe",
        payload={"task_id": "task-1", "payload_hash": "x"},
        permission_key="broker:claim-probe",
        tier="high",
    )
    assert approvals.claim_action(action.id) is False, "pending is not claimable"
    assert approvals.approve_action(action.id) == "approved"
    assert approvals.approve_action(action.id) == "approved"
    assert approvals.claim_action(action.id) is True
    assert approvals.claim_action(action.id) is False, "one claim only"
    assert approvals.deny_action(action.id) == "executing"
    assert approvals.approve_action(action.id) == "executing"
    approvals.update_status(action.id, STATUS_APPROVED)
    assert approvals.deny_action(action.id) == "denied"


def test_approved_write_runs_once_and_verifies(broker, approvals, integration):
    parameters = {"name": "approved item"}
    action = _approve(approvals, broker, parameters)
    result = broker.invoke(
        service="demo",
        operation="create",
        parameters=parameters,
        idempotency_key="approved-1",
        approval_id=action.id,
        task_id="task-1",
    )
    assert result.data["id"] == "item-1"
    assert result.verified is True
    assert approvals.get_action(action.id).status == "executed"
    # The approval cannot be used a second time.
    with pytest.raises(ApprovalInvalid):
        broker.invoke(
            service="demo",
            operation="create",
            parameters=parameters,
            idempotency_key="approved-2",
            approval_id=action.id,
            task_id="task-1",
        )
    # The idempotency key still replays without a second call.
    again = broker.invoke(
        service="demo",
        operation="create",
        parameters=parameters,
        idempotency_key="approved-1",
        task_id="task-1",
    )
    assert again.replayed is True
    assert [call[0] for call in integration.calls].count("create") == 1


def test_approval_for_another_task_is_refused(broker, approvals):
    parameters = {"name": "task bound"}
    action = _approve(approvals, broker, parameters, task_id="task-1")
    with pytest.raises(ApprovalInvalid):
        broker.invoke(
            service="demo",
            operation="create",
            parameters=parameters,
            idempotency_key="k2",
            approval_id=action.id,
            task_id="task-2",
        )


def test_verification_failure_is_recorded_as_unverified(
    broker, approvals, integration
):
    integration.verify_writes = False
    parameters = {"name": "unverified"}
    action = _approve(approvals, broker, parameters)
    with pytest.raises(VerificationFailed):
        broker.invoke(
            service="demo",
            operation="create",
            parameters=parameters,
            idempotency_key="verify-1",
            approval_id=action.id,
            task_id="task-1",
        )
    audit = broker.store.list_audit(limit=1)[0]
    assert audit["status"] == "unverified"
    assert audit["error_code"] == "verification_failed"
    assert approvals.get_action(action.id).status == "executed"


def test_adapter_crash_is_normalized_and_not_retried(
    broker, approvals, integration
):
    integration.fail_writes = True
    parameters = {"name": "boom"}
    action = _approve(approvals, broker, parameters)
    with pytest.raises(IntegrationUnavailable):
        broker.invoke(
            service="demo",
            operation="create",
            parameters=parameters,
            idempotency_key="crash-1",
            approval_id=action.id,
            task_id="task-1",
        )
    calls = len(integration.calls)
    with pytest.raises(BrokerError):
        broker.invoke(
            service="demo",
            operation="plain_write",
            parameters=parameters,
            idempotency_key="crash-1",
        )
    assert len(integration.calls) == calls, "a failed call must not run again"


def test_idempotent_replay(broker, integration):
    first = broker.invoke(
        service="demo",
        operation="plain_write",
        parameters={"name": "once"},
        idempotency_key="same-key",
    )
    second = broker.invoke(
        service="demo",
        operation="plain_write",
        parameters={"name": "once"},
        idempotency_key="same-key",
    )
    assert first.replayed is False
    assert second.replayed is True
    assert second.data == first.data
    assert len(integration.calls) == 1


def test_stale_idempotency_claim_becomes_uncertain(tmp_path, integration, approvals):
    now = [1000.0]
    clock = lambda: now[0]  # noqa: E731 - a tiny test clock
    store = BrokerStore(tmp_path / "stale.db", clock=clock)
    broker = ServiceBroker(
        policy=BrokerPolicy(services={"demo"}, allow_writes=True),
        store=store,
        approvals=approvals,
        clock=clock,
        stale_after=60,
    )
    broker.register(integration)
    parameters = {"name": "maybe"}
    digest = payload_hash("demo", "plain_write", parameters)
    assert store.begin(
        "stale-key",
        service="demo",
        operation="plain_write",
        payload_hash=digest,
    ) is None
    now[0] += 600
    with pytest.raises(BrokerError) as caught:
        broker.invoke(
            service="demo",
            operation="plain_write",
            parameters=parameters,
            idempotency_key="stale-key",
        )
    assert "did not finish" in str(caught.value)
    assert integration.calls == []
    assert store.get("stale-key")["status"] == "uncertain"
    broker.close()


def test_idempotency_conflict(broker):
    broker.invoke(
        service="demo",
        operation="plain_write",
        parameters={"name": "one"},
        idempotency_key="conflict",
    )
    with pytest.raises(IdempotencyConflict):
        broker.invoke(
            service="demo",
            operation="plain_write",
            parameters={"name": "two"},
            idempotency_key="conflict",
        )


def test_rate_limit(broker):
    for index in range(30):
        broker.invoke(
            service="demo",
            operation="plain_write",
            parameters={"name": f"item-{index}"},
            idempotency_key=f"rate-{index}",
        )
    with pytest.raises(RateLimited):
        broker.invoke(
            service="demo",
            operation="plain_write",
            parameters={"name": "over"},
            idempotency_key="rate-over",
        )


def test_redact_removes_secrets():
    cleaned = redact(
        {
            "api_token": "abc",
            "nested": {"password": "hunter2", "safe": "ok"},
            "long": "x" * 900,
        }
    )
    assert cleaned["api_token"] == "[redacted]"
    assert cleaned["nested"]["password"] == "[redacted]"
    assert cleaned["nested"]["safe"] == "ok"
    assert cleaned["long"].endswith("…")


# -- Notion ----------------------------------------------------------------

_PAGE = {
    "id": "page-1",
    "url": "https://notion.so/page-1",
    "archived": False,
    "created_time": "2026-12-01T00:00:00.000Z",
    "last_edited_time": "2026-12-01T00:00:00.000Z",
    "properties": {
        "Name": {"type": "title", "title": [{"plain_text": "Write the report"}]},
        "Status": {"type": "select", "select": {"name": "Todo"}},
    },
}


def _notion(handler, *, token="secret-token", database="db-1"):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return NotionIntegration(
        token=token, database_id=database, client=client
    )


def _notion_broker(tmp_path, integration, approvals=None):
    broker = ServiceBroker(
        policy=BrokerPolicy(services={"notion"}, allow_writes=True),
        store=BrokerStore(tmp_path / "notion.db"),
        approvals=approvals,
    )
    broker.register(integration)
    return broker


def test_notion_list_tasks_normalizes(tmp_path, approvals):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["version"] = request.headers.get("Notion-Version")
        seen["authorization"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"results": [_PAGE]})

    integration = _notion(handler)
    broker = _notion_broker(tmp_path, integration, approvals)
    result = broker.invoke(service="notion", operation="list_tasks", parameters={})
    assert result.data["count"] == 1
    assert result.data["tasks"][0]["title"] == "Write the report"
    assert result.data["tasks"][0]["status"] == "Todo"
    assert seen["method"] == "POST"
    assert seen["path"] == "/v1/databases/db-1/query"
    assert seen["version"] == "2022-06-28"
    assert seen["authorization"] == "Bearer secret-token"


def test_notion_create_task_verifies_by_reading_back(tmp_path, approvals):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["parent"] == {"database_id": "db-1"}
            assert (
                body["properties"]["Name"]["title"][0]["text"]["content"]
                == "Write the report"
            )
            return httpx.Response(200, json=_PAGE)
        return httpx.Response(200, json=_PAGE)

    integration = _notion(handler)
    broker = _notion_broker(tmp_path, integration, approvals)
    parameters = {"title": "Write the report"}
    digest = payload_hash("notion", "create_task", parameters)
    action = approvals.queue_unique_action(
        action_type="broker_operation",
        description="Approve the Notion task",
        payload={
            "service": "notion",
            "operation": "create_task",
            "payload_hash": digest,
            "task_id": "task-1",
        },
        permission_key=f"broker:notion.create:{digest[:16]}:task-1",
        tier="high",
    )
    approvals.update_status(action.id, STATUS_APPROVED)
    result = broker.invoke(
        service="notion",
        operation="create_task",
        parameters=parameters,
        idempotency_key="notion-1",
        approval_id=action.id,
        task_id="task-1",
    )
    assert result.verified is True
    assert result.data["page"]["id"] == "page-1"
    assert calls == ["POST /v1/pages", "GET /v1/pages/page-1"]


def test_notion_create_task_fails_when_readback_differs(tmp_path, approvals):
    other = {**_PAGE, "properties": {
        "Name": {"type": "title", "title": [{"plain_text": "Different"}]}
    }}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json=_PAGE)
        return httpx.Response(200, json=other)

    integration = _notion(handler)
    broker = _notion_broker(tmp_path, integration, approvals)
    parameters = {"title": "Write the report"}
    digest = payload_hash("notion", "create_task", parameters)
    action = approvals.queue_unique_action(
        action_type="broker_operation",
        description="Approve the Notion task",
        payload={
            "service": "notion",
            "operation": "create_task",
            "payload_hash": digest,
            "task_id": "task-1",
        },
        permission_key=f"broker:notion.create:{digest[:16]}:task-2",
        tier="high",
    )
    approvals.update_status(action.id, STATUS_APPROVED)
    with pytest.raises(VerificationFailed):
        broker.invoke(
            service="notion",
            operation="create_task",
            parameters=parameters,
            idempotency_key="notion-2",
            approval_id=action.id,
            task_id="task-1",
        )


def test_notion_verification_requires_a_readable_status(tmp_path, approvals):
    without_status = {
        **_PAGE,
        "properties": {
            "Name": {"type": "title", "title": [{"plain_text": "Write the report"}]}
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json=without_status)
        return httpx.Response(200, json=without_status)

    integration = _notion(handler)
    broker = _notion_broker(tmp_path, integration, approvals)
    parameters = {"title": "Write the report", "status": "Todo"}
    digest = payload_hash("notion", "create_task", parameters)
    action = approvals.queue_unique_action(
        action_type="broker_operation",
        description="Approve the Notion task",
        payload={
            "service": "notion",
            "operation": "create_task",
            "payload_hash": digest,
            "task_id": "task-1",
        },
        permission_key=f"broker:notion.create:{digest[:16]}:task-3",
        tier="high",
    )
    approvals.update_status(action.id, STATUS_APPROVED)
    with pytest.raises(VerificationFailed):
        broker.invoke(
            service="notion",
            operation="create_task",
            parameters=parameters,
            idempotency_key="notion-3",
            approval_id=action.id,
            task_id="task-1",
        )


def test_notion_rejects_a_bad_token_without_leaking_it(tmp_path, approvals):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"object": "error", "code": "unauthorized"}
        )

    integration = _notion(handler)
    broker = _notion_broker(tmp_path, integration, approvals)
    with pytest.raises(ExternalServiceError) as caught:
        broker.invoke(
            service="notion",
            operation="list_tasks",
            parameters={},
            idempotency_key="notion-401",
        )
    assert "secret-token" not in str(caught.value)
    assert "401" in str(caught.value)
    audit = broker.store.list_audit(limit=1)[0]
    assert audit["status"] == "failed"
    assert "secret-token" not in json.dumps(audit)


def test_notion_without_configuration_is_unavailable(tmp_path, approvals):
    integration = NotionIntegration(token="", database_id="")
    broker = _notion_broker(tmp_path, integration, approvals)
    with pytest.raises(IntegrationUnavailable):
        broker.invoke(
            service="notion", operation="list_tasks", parameters={}
        )
    status = broker.integration_status()[0]
    assert status["configured"] is False
    assert "secret" not in json.dumps(status).lower()


# -- GitHub ----------------------------------------------------------------


def _github(handler):
    return GitHubIntegration(
        token="gh-token", client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def _github_broker(tmp_path, integration):
    broker = ServiceBroker(
        policy=BrokerPolicy(services={"github"}, allow_writes=False),
        store=BrokerStore(tmp_path / "github.db"),
    )
    broker.register(integration)
    return broker


def test_github_lists_issues_and_skips_pull_requests(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"number": 3, "title": "Fix bug", "state": "open", "labels": []},
                {
                    "number": 4,
                    "title": "A PR",
                    "state": "open",
                    "pull_request": {"url": "x"},
                },
            ],
        )

    broker = _github_broker(tmp_path, _github(handler))
    result = broker.invoke(
        service="github",
        operation="list_issues",
        parameters={"repository": "owner/repo"},
    )
    assert result.data["count"] == 1
    assert result.data["issues"][0]["number"] == 3


def test_github_missing_repository_is_a_clean_error(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    broker = _github_broker(tmp_path, _github(handler))
    with pytest.raises(ExternalServiceError):
        broker.invoke(
            service="github",
            operation="get_repository",
            parameters={"repository": "owner/repo"},
        )
    with pytest.raises(InvalidParameters):
        broker.invoke(
            service="github",
            operation="get_repository",
            parameters={"repository": "bad name"},
        )


def test_github_writes_are_denied(tmp_path):
    broker = _github_broker(
        tmp_path, _github(lambda request: httpx.Response(200, json={}))
    )
    with pytest.raises(UnknownOperation):
        broker.invoke(
            service="github",
            operation="create_issue",
            parameters={"repository": "owner/repo", "title": "x"},
        )


def test_parameter_class_requires_declared_types():
    spec = Parameter(str, required=True, max_length=3, choices=("a", "b"))
    assert spec.check("value", "a") == "a"
    with pytest.raises(InvalidParameters):
        spec.check("value", "c")
    with pytest.raises(InvalidParameters):
        spec.check("value", "abcd")
    with pytest.raises(InvalidParameters):
        spec.check("value", 1)
