"""Task lifecycle, concurrency, cancellation and recovery of WorkerManager."""

from __future__ import annotations

import json
import threading
import time

import pytest

from ultron.tools.approval_store import STATUS_APPROVED, STATUS_DENIED
from ultron.workers import (
    DelegationDisabled,
    FakeWorker,
    InvalidTransition,
    ResultNotReady,
    ReviewStatus,
    TaskStatus,
    UnknownProvider,
    WorkerBusy,
    WorkerError,
    WorkerManager,
    WorkerRegistry,
    WorkerStore,
)


def _manager(store, *, max_concurrent=1, approval_factory=None):
    registry = WorkerRegistry()
    registry.register(FakeWorker())
    return WorkerManager(
        store,
        registry,
        max_concurrent=max_concurrent,
        auto_recover=False,
        approval_store_factory=approval_factory,
        policy_check=lambda _name: True,
    )


def _submit(manager, fake=None, **kwargs):
    values = {
        "title": "Add a test",
        "description": "Cover the empty case.",
        "metadata": {"fake": fake or {}},
    }
    values.update(kwargs)
    return manager.create_and_submit(**values)


def _completed(manager, task_id):
    task = manager.store.require_task(task_id)
    assert task.status is TaskStatus.COMPLETED, task.error
    return task


def test_success_lifecycle(store, manager, wait_for):
    task = _submit(
        manager,
        {
            "summary": "Added the test.",
            "files": [{"path": "tests/test_empty.py", "additions": 8}],
            "tests": [{"command": "pytest", "passed": True}],
        },
    )
    assert task["status"] in {"assigned", "running", "completed"}
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    _completed(manager, task["id"])
    status = manager.status(task["id"])
    assert status["review_status"] == ReviewStatus.REVIEW_REQUIRED.value
    assert status["result_available"] is True
    result = manager.result(task["id"])
    assert result["summary"] == "Added the test."
    assert manager.changes(task["id"])[0]["path"] == "tests/test_empty.py"
    refreshed = manager.status(task["id"])
    assert refreshed["result_retrieved_at"] is not None
    kinds = [event["event_type"] for event in manager.events(task["id"])]
    assert "task_created" in kinds
    assert "worker_started" in kinds
    assert "completed" in kinds
    assert "result_retrieved" in kinds


def test_progress_events_are_recorded(store, manager, wait_for):
    task = _submit(
        manager, {"steps": [20, 55, 100], "step_delay": 0.02}
    )
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    progress = [
        event
        for event in manager.events(task["id"])
        if event["event_type"] == "progress"
    ]
    assert len(progress) >= 2
    assert max(event["data"].get("progress", 0) for event in progress) == 100.0
    assert manager.status(task["id"])["progress"] == 100.0


def test_duplicate_submit_is_rejected(store, manager):
    task = manager.create_task(title="Once", description="Only once")
    manager.submit(task["id"])
    with pytest.raises(InvalidTransition):
        manager.submit(task["id"])


def test_lease_blocks_a_second_owner(store, manager):
    task = manager.create_task(title="Leased", description="Taken")
    assert store.acquire_lease(
        task["id"], worker_id="fake", owner_id="someone-else", ttl_seconds=60
    ) is not None
    with pytest.raises(WorkerBusy):
        manager.submit(task["id"])
    store.release_lease(task["id"], owner_id="someone-else")


def test_cancel_pending_and_running(store, manager, wait_for):
    pending = manager.create_task(title="Never", description="Not started")
    cancelled = manager.cancel(pending["id"])
    assert cancelled["status"] == TaskStatus.CANCELLED.value

    gate = threading.Event()
    manager.registry.get("fake").gate = gate
    task = _submit(manager)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.RUNNING
    )
    stopped = manager.cancel(task["id"])
    assert stopped["status"] == TaskStatus.CANCELLED.value
    assert manager.cancel(task["id"])["status"] == TaskStatus.CANCELLED.value
    with pytest.raises(ResultNotReady):
        manager.result(task["id"])
    gate.set()


def test_cancel_completed_task_is_idempotent(store, manager, wait_for):
    task = _submit(manager)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    assert manager.cancel(task["id"])["status"] == TaskStatus.COMPLETED.value


def test_failure_keeps_error_and_history(store, manager, wait_for):
    task = _submit(
        manager, {"outcome": "failure", "error": "tests failed"}
    )
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.FAILED
    )
    status = manager.status(task["id"])
    assert status["error"] == "tests failed"
    assert status["result_error"] == "tests failed"
    with pytest.raises(ResultNotReady):
        manager.result(task["id"])


def test_interrupted_task_is_not_reported_as_completed(
    store, manager, wait_for
):
    task = _submit(manager, {"outcome": "interrupt"})
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.INTERRUPTED
    )
    status = manager.status(task["id"])
    assert status["status"] == TaskStatus.INTERRUPTED.value
    assert status["error"]


def test_timeout_fails_the_task(store, manager, wait_for):
    task = manager.create_and_submit(
        title="Slow",
        description="Times out.",
        metadata={
            "fake": {"step_delay": 1.0, "steps": [10, 100]},
            "timeout_seconds": 0.2,
        },
    )
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.FAILED,
        timeout=5.0,
    )
    status = manager.status(task["id"])
    assert "timed out" in (status["error"] or "")


def test_second_task_queues_until_a_slot_frees(store, wait_for):
    gate = threading.Event()
    manager = _manager(store, max_concurrent=1)
    manager.registry.get("fake").gate = gate
    first = _submit(manager)
    wait_for(
        lambda: manager.store.require_task(first["id"]).status
        is TaskStatus.RUNNING
    )
    second = _submit(manager)
    assert manager.status(second["id"])["status"] == TaskStatus.ASSIGNED.value
    assert manager.status(second["id"])["queued"] is True
    manager.cancel(first["id"])
    wait_for(
        lambda: manager.store.require_task(second["id"]).status
        is TaskStatus.RUNNING
    )
    manager.cancel(second["id"])
    gate.set()
    manager.close(close_store=False)


def test_only_the_fake_provider_is_registered():
    from ultron.workers import build_registry

    registry = build_registry()
    assert registry.providers() == ["fake", "local"]
    with pytest.raises(UnknownProvider):
        registry.get("freebuff")


def test_unknown_provider_and_empty_title(store, manager):
    with pytest.raises(UnknownProvider):
        manager.create_task(title="x", description="y", provider="nope")
    with pytest.raises(WorkerError):
        manager.create_task(title="  ", description="y")


def test_result_before_completion_raises(store, manager):
    task = manager.create_task(title="Later", description="Not yet")
    with pytest.raises(ResultNotReady):
        manager.result(task["id"])


def test_recover_running_task_stays_uncertain(store, wait_for):
    task = store.create_task(
        title="Recovered",
        description="Was running when the process died",
        provider="fake",
        metadata={"fake": {"outcome": "success", "summary": "Already done."}},
    )
    store.update_task(task.id, status=TaskStatus.ASSIGNED)
    store.update_task(task.id, status=TaskStatus.RUNNING)

    manager = _manager(store)
    recovered = manager.recover()
    assert any(item["task_id"] == task.id for item in recovered)
    done = store.require_task(task.id)
    # A restart is not evidence: the fake worker keeps no durable result.
    assert done.status is TaskStatus.RECONCILIATION
    assert done.result is None
    kinds = [event["event_type"] for event in store.list_events(task.id)]
    assert "worker_started" not in kinds  # never resubmitted
    assert "recovery_completed" not in kinds
    manager.close(close_store=False)


def test_recover_does_not_trust_a_configured_outcome(store):
    task = store.create_task(
        title="Interrupted",
        description="Was running",
        provider="fake",
        metadata={"fake": {"outcome": "interrupt"}},
    )
    store.update_task(task.id, status=TaskStatus.ASSIGNED)
    store.update_task(task.id, status=TaskStatus.RUNNING)
    manager = _manager(store)
    manager.recover()
    recovered = store.require_task(task.id)
    # A configured outcome is not evidence of what happened.
    assert recovered.status is TaskStatus.RECONCILIATION
    assert "could not prove" in (recovered.error or "")
    manager.close(close_store=False)


def test_recover_pending_does_not_submit(store):
    task = store.create_task(
        title="Pending", description="Never assigned", provider="fake"
    )
    manager = _manager(store)
    manager.recover()
    assert store.require_task(task.id).status is TaskStatus.PENDING
    manager.close(close_store=False)


def test_recover_respects_a_live_foreign_lease(store):
    task = store.create_task(
        title="Owned elsewhere", description="Run by another process",
        provider="fake",
    )
    store.update_task(task.id, status=TaskStatus.ASSIGNED)
    store.update_task(task.id, status=TaskStatus.RUNNING)
    store.acquire_lease(
        task.id, worker_id="fake", owner_id="other-process", ttl_seconds=60
    )
    manager = _manager(store)
    assert manager.recover() == []
    assert store.require_task(task.id).status is TaskStatus.RUNNING
    store.release_lease(task.id, owner_id="other-process")
    manager.close(close_store=False)


def test_recover_disabled_provider_marks_reconciliation(store, monkeypatch):
    task = store.create_task(
        title="Disabled", description="No provider", provider="fake"
    )
    store.update_task(task.id, status=TaskStatus.ASSIGNED)
    store.update_task(task.id, status=TaskStatus.RUNNING)
    monkeypatch.setenv("ULTRON_WORKER_DISABLED", "fake")
    manager = _manager(store)
    manager.recover()
    recovered = store.require_task(task.id)
    assert recovered.status is TaskStatus.RECONCILIATION
    assert "disabled" in (recovered.error or "")
    manager.close(close_store=False)


EVIDENCE = {
    "files": [{"path": "tests/result.py", "change_type": "modified"}]
}


def test_approval_flow_uses_the_existing_store(store, approvals, wait_for):
    manager = _manager(store, approval_factory=lambda: approvals)
    task = _submit(manager, EVIDENCE)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    review = manager.request_review(task["id"])
    assert review["review_status"] == ReviewStatus.REVIEW_REQUIRED.value
    action = approvals.get_action(review["approval_id"])
    assert action is not None and action.action_type == "worker_result"
    assert action.payload["task_id"] == task["id"]
    approvals.update_status(review["approval_id"], STATUS_APPROVED)
    status = manager.status(task["id"])
    assert status["review_status"] == ReviewStatus.APPROVED.value
    manager.close(close_store=False)


def test_rejection_never_integrates(store, approvals, wait_for):
    manager = _manager(store, approval_factory=lambda: approvals)
    task = _submit(manager, EVIDENCE)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    review = manager.request_review(task["id"])
    approvals.update_status(review["approval_id"], STATUS_DENIED)
    status = manager.status(task["id"])
    assert status["review_status"] == ReviewStatus.REJECTED.value
    assert status["status"] == TaskStatus.COMPLETED.value
    manager.close(close_store=False)


def test_review_requires_a_completed_task(store, manager):
    task = manager.create_task(title="Open", description="Not done")
    with pytest.raises(InvalidTransition):
        manager.request_review(task["id"])


def test_repeated_review_does_not_duplicate_approvals(
    store, approvals, wait_for
):
    manager = _manager(store, approval_factory=lambda: approvals)
    task = _submit(manager, EVIDENCE)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    first = manager.request_review(task["id"])
    second = manager.request_review(task["id"])
    assert first["approval_id"] == second["approval_id"]
    pending = approvals.list_pending()
    assert len([a for a in pending if a.payload["task_id"] == task["id"]]) == 1
    manager.close(close_store=False)


def test_two_connections_share_the_same_lease(tmp_path):
    path = tmp_path / "shared-workers.db"
    first_store = WorkerStore(path)
    second_store = WorkerStore(path)
    try:
        task = first_store.create_task(
            title="Shared", description="One owner", provider="fake"
        )
        assert first_store.acquire_lease(
            task.id, worker_id="fake", owner_id="process-a", ttl_seconds=60
        )
        assert second_store.get_lease(task.id) is not None
        assert second_store.release_lease(task.id, owner_id="process-b") is False
        assert second_store.acquire_lease(
            task.id, worker_id="fake", owner_id="process-b", ttl_seconds=60
        ) is None
    finally:
        first_store.close()
        second_store.close()


def test_late_completion_cannot_win_over_a_cancel(store, manager, wait_for):
    gate = threading.Event()
    manager.registry.get("fake").gate = gate
    task = _submit(manager)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.RUNNING
    )
    manager.store.update_task(task["id"], status=TaskStatus.CANCELLING)
    manager._finish_from_provider(task["id"], TaskStatus.COMPLETED)
    final = manager.store.require_task(task["id"])
    assert final.status is TaskStatus.CANCELLED
    assert final.status is not TaskStatus.COMPLETED
    gate.set()
    manager.cancel(task["id"])


def test_completed_result_survives_a_restart(store, manager, wait_for):
    task = _submit(manager)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    manager.close(close_store=False)

    reopened = WorkerStore(store.db_path)
    try:
        restored = reopened.require_task(task["id"])
        assert restored.status is TaskStatus.COMPLETED
        assert restored.result is not None
        assert restored.result_retrieved_at is None
    finally:
        reopened.close()


class _SlowSubmitFake(FakeWorker):
    """A provider whose submit() takes time, to test start-up races."""

    def __init__(self, delay=0.4, **kwargs):
        super().__init__(**kwargs)
        self.submit_delay = delay
        self.submitted = threading.Event()
        self.cancelled_ids: list[str] = []

    def submit(self, task, on_event=None):
        time.sleep(self.submit_delay)
        self.submitted.set()
        return super().submit(task, on_event)

    def cancel(self, worker_task_id):
        self.cancelled_ids.append(worker_task_id)
        return super().cancel(worker_task_id)


def _slow_manager(store, delay=0.4):
    registry = WorkerRegistry()
    worker = _SlowSubmitFake(delay)
    registry.register(worker)
    manager = WorkerManager(
        store,
        registry,
        auto_recover=False,
        policy_check=lambda _name: True,
    )
    return manager, worker


def test_cancel_while_submit_is_running_stops_the_provider(
    store, wait_for
):
    manager, worker = _slow_manager(store)
    task = manager.create_and_submit(title="Slow start", description="Wait")
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.RUNNING
    )
    manager.cancel(task["id"])
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.CANCELLED
    )
    wait_for(lambda: worker.submitted.is_set())
    wait_for(lambda: f"fake-{task['id']}" in worker.cancelled_ids)
    kinds = [event["event_type"] for event in manager.events(task["id"])]
    assert "completed" not in kinds
    manager.close(close_store=False)


def test_deadline_covers_provider_startup(store, wait_for):
    manager, worker = _slow_manager(store, delay=0.5)
    task = manager.create_and_submit(
        title="Slow start",
        description="Wait",
        metadata={"timeout_seconds": 0.15},
    )
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.FAILED
    )
    wait_for(lambda: worker.submitted.is_set())
    wait_for(lambda: f"fake-{task['id']}" in worker.cancelled_ids)
    assert "timed out" in (
        manager.store.require_task(task["id"]).error or ""
    )
    manager.close(close_store=False)


def test_queue_orders_by_priority(store, wait_for):
    gate = threading.Event()
    registry = WorkerRegistry()
    registry.register(FakeWorker(gate=gate))
    manager = WorkerManager(
        store,
        registry,
        max_concurrent=1,
        auto_recover=False,
        policy_check=lambda _name: True,
    )
    running = manager.create_and_submit(title="A", description="Holds")
    wait_for(
        lambda: manager.store.require_task(running["id"]).status
        is TaskStatus.RUNNING
    )
    low = manager.create_and_submit(
        title="Low", description="Later", priority=1
    )
    high = manager.create_and_submit(
        title="High", description="First", priority=9
    )
    assert manager.store.require_task(low["id"]).status is TaskStatus.ASSIGNED
    manager.cancel(running["id"])
    wait_for(
        lambda: manager.store.require_task(high["id"]).status
        is TaskStatus.RUNNING
    )
    assert manager.store.require_task(low["id"]).status is TaskStatus.ASSIGNED
    manager.cancel(high["id"])
    manager.cancel(low["id"])
    gate.set()
    manager.close(close_store=False)


def test_status_does_not_carry_the_diff(store, manager, wait_for):
    task = _submit(
        manager,
        {"summary": "Big change", "diff": "x" * 20000},
    )
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    payload = manager.status(task["id"])
    assert "result" not in payload and "diff" not in payload
    assert payload["result_summary"] == "Big change"
    assert len(json.dumps(payload)) < 5000


def test_delegation_policy_blocks_create_and_submit(store):
    allow = {"value": True}
    registry = WorkerRegistry()
    registry.register(FakeWorker())
    manager = WorkerManager(
        store,
        registry,
        auto_recover=False,
        policy_check=lambda _name: allow["value"],
    )
    task = manager.create_task(title="Allowed", description="At first")
    allow["value"] = False
    with pytest.raises(DelegationDisabled):
        manager.create_task(title="Blocked", description="Now")
    with pytest.raises(DelegationDisabled):
        manager.submit(task["id"])
    assert store.require_task(task["id"]).status is TaskStatus.PENDING
    manager.close(close_store=False)
