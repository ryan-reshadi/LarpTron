"""Regression tests for the four remaining Stage D2 findings.

D2 shutdown admission, D11 metadata limits and X6b recovery uncertainty are
covered here. D5 lives in the prototype spike and is covered by its own suite.

FakeWorker is a test double. These tests do not prove that a real Freebuff
adapter works.
"""

from __future__ import annotations

import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ultron.server.worker_routes import router
from ultron.workers import (
    FakeWorker,
    ResultNotReady,
    TaskStatus,
    WorkerError,
    WorkerManager,
    WorkerRegistry,
    WorkerShuttingDown,
    WorkerStatus,
)
from ultron.workers.base import WorkerResult
from ultron.workers.manager import (
    MAX_METADATA_DEPTH,
    MAX_METADATA_NODES,
    MAX_METADATA_STRING,
)


def _manager(store, worker=None, *, max_concurrent=1):
    registry = WorkerRegistry()
    registry.register(worker or FakeWorker())
    return WorkerManager(
        store,
        registry,
        max_concurrent=max_concurrent,
        auto_recover=False,
        policy_check=lambda _name: True,
    )


def _submit(manager, **kwargs):
    values = {"title": "Task", "description": "Do the work."}
    values.update(kwargs)
    return manager.create_and_submit(**values)


class _BlockedSubmit(FakeWorker):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.entered = threading.Event()
        self.release = threading.Event()

    def submit(self, task, on_event=None):
        self.entered.set()
        self.release.wait(10.0)
        return super().submit(task, on_event)


# ---------------------------------------------------------------------------
# D2: shutdown admission
# ---------------------------------------------------------------------------
class TestShutdownAdmission:
    def test_create_task_after_close_is_rejected(self, store):
        manager = _manager(store)
        manager.close(close_store=False)
        assert manager.closed is True
        with pytest.raises(WorkerShuttingDown):
            manager.create_task(title="late", description="x")
        with pytest.raises(WorkerShuttingDown):
            manager.create_and_submit(title="late", description="x")
        assert store.list_tasks() == []

    def test_create_task_during_shutdown_is_rejected(self, store, wait_for):
        worker = _BlockedSubmit()
        manager = _manager(store, worker)
        _submit(manager)
        assert worker.entered.wait(5.0)
        closer = threading.Thread(
            target=lambda: manager.close(close_store=False, timeout=2.0),
            daemon=True,
        )
        closer.start()
        wait_for(lambda: manager._closing)
        with pytest.raises(WorkerShuttingDown):
            manager.create_task(title="during", description="x")
        with pytest.raises(WorkerShuttingDown):
            manager.submit("task-does-not-exist")
        worker.release.set()
        closer.join(10.0)
        assert len(store.list_tasks()) == 1

    def test_concurrent_create_and_submit_never_strands_pending(
        self, store
    ):
        manager = _manager(store, FakeWorker(step_delay=0.01))
        barrier = threading.Barrier(9)
        accepted: list[dict] = []
        rejected: list[str] = []

        def call():
            barrier.wait(5.0)
            try:
                accepted.append(
                    manager.create_and_submit(title="t", description="x")
                )
            except WorkerShuttingDown:
                rejected.append("shutting_down")

        threads = [threading.Thread(target=call) for _ in range(8)]
        for thread in threads:
            thread.start()
        barrier.wait(5.0)
        manager.close(close_store=False, timeout=5.0)
        for thread in threads:
            thread.join(10.0)
        assert accepted or rejected
        for task in accepted:
            # An accepted task was always submitted: never left pending.
            assert (
                store.require_task(task["id"]).status is not TaskStatus.PENDING
            )

    def test_a_pending_task_cannot_stay_silently_stranded(self, store):
        manager = _manager(store)
        task = manager.create_task(title="pending", description="x")
        report = manager.close(close_store=False)
        assert report["closed"] is True
        assert report["pending_failed"] == [task["id"]]
        stored = store.require_task(task["id"])
        assert stored.status is TaskStatus.FAILED
        assert "before the task was submitted" in (stored.error or "")
        kinds = [event["event_type"] for event in store.list_events(task["id"])]
        assert "manager_shutdown" in kinds

    def test_repeated_close_is_idempotent(self, store):
        manager = _manager(store)
        _submit(manager)
        first = manager.close(close_store=False)
        second = manager.close(close_store=False)
        third = manager.close(close_store=False)
        assert first["closed"] and second["closed"] and third["closed"]
        assert manager.closed is True

    def test_api_returns_503_when_the_manager_is_shut_down(self, store):
        manager = _manager(store)
        manager.close(close_store=False)
        app = FastAPI()
        app.include_router(router)
        app.state.worker_manager = manager
        client = TestClient(app, base_url="http://127.0.0.1")
        response = client.post(
            "/v1/ultron/workers/tasks",
            json={"title": "late", "description": "x"},
        )
        assert response.status_code == 503
        assert "shutting down" in response.json()["detail"]


# ---------------------------------------------------------------------------
# D11: bounded metadata validation
# ---------------------------------------------------------------------------
def _nested(depth: int) -> dict:
    value: object = "leaf"
    for _ in range(depth):
        value = {"n": value}
    return value  # type: ignore[return-value]


class TestMetadataLimits:
    def test_depth_at_the_limit_is_accepted(self, store):
        manager = _manager(store)
        task = manager.create_task(
            title="deep ok", description="x", metadata=_nested(MAX_METADATA_DEPTH)
        )
        assert task["id"]

    def test_depth_above_the_limit_is_rejected(self, store):
        manager = _manager(store)
        with pytest.raises(WorkerError, match="nested deeper"):
            manager.create_task(
                title="deep",
                description="x",
                metadata=_nested(MAX_METADATA_DEPTH + 1),
            )

    def test_too_many_values_are_rejected(self, store):
        manager = _manager(store)
        with pytest.raises(WorkerError, match="more than"):
            manager.create_task(
                title="wide",
                description="x",
                metadata={"items": list(range(MAX_METADATA_NODES))},
            )

    def test_oversized_string_is_rejected(self, store):
        manager = _manager(store)
        with pytest.raises(WorkerError, match="string is longer"):
            manager.create_task(
                title="long",
                description="x",
                metadata={"blob": "x" * (MAX_METADATA_STRING + 1)},
            )
        task = manager.create_task(
            title="long ok",
            description="x",
            metadata={"blob": "x" * (MAX_METADATA_STRING - 100)},
        )
        assert task["id"]

    def test_oversized_serialized_metadata_is_rejected(self, store):
        manager = _manager(store)
        metadata = {f"k{index}": "x" * 100 for index in range(700)}
        with pytest.raises(WorkerError, match="larger than"):
            manager.create_task(title="big", description="x", metadata=metadata)

    def test_a_cycle_is_rejected(self, store):
        manager = _manager(store)
        cyclic: dict = {}
        cyclic["self"] = cyclic
        with pytest.raises(WorkerError, match="cycle"):
            manager.create_task(title="cycle", description="x", metadata=cyclic)

    def test_unsupported_values_are_rejected(self, store):
        manager = _manager(store)
        for value in (object(), b"bytes", {1, 2}):
            with pytest.raises(WorkerError, match="unsupported value"):
                manager.create_task(
                    title="bad", description="x", metadata={"value": value}
                )
        with pytest.raises(WorkerError, match="keys must be strings"):
            manager.create_task(
                title="bad key", description="x", metadata={1: "one"}
            )
        with pytest.raises(WorkerError, match="non-finite"):
            manager.create_task(
                title="nan", description="x", metadata={"n": float("nan")}
            )

    def test_valid_metadata_is_kept(self, store):
        manager = _manager(store)
        metadata = {
            "a": 1,
            "b": [True, None, 1.5, "x"],
            "c": {"d": "e"},
        }
        task = manager.create_task(
            title="valid", description="x", metadata=metadata
        )
        assert store.require_task(task["id"]).metadata == metadata

    def test_the_http_route_rejects_deep_metadata(self, store):
        manager = _manager(store)
        app = FastAPI()
        app.include_router(router)
        app.state.worker_manager = manager
        client = TestClient(app, base_url="http://127.0.0.1")
        response = client.post(
            "/v1/ultron/workers/tasks",
            json={
                "title": "deep",
                "description": "x",
                "metadata": _nested(MAX_METADATA_DEPTH + 1),
            },
        )
        assert response.status_code == 400
        assert "nested deeper" in response.json()["detail"]


# ---------------------------------------------------------------------------
# X6b: recovery never turns uncertainty into success
# ---------------------------------------------------------------------------
class _ClaimsCompletion(FakeWorker):
    """A provider that claims completion but cannot produce a result."""

    provider_id = "claims"

    def recover(self, worker_task_id, context):
        return WorkerStatus(
            state=TaskStatus.COMPLETED,
            worker_task_id="claims-1",
            message="done",
        )

    def result(self, worker_task_id):
        raise ResultNotReady("no durable result")


class _EmptyResult(FakeWorker):
    """A provider that returns a result with no verifiable content."""

    provider_id = "empty"

    def recover(self, worker_task_id, context):
        return WorkerStatus(
            state=TaskStatus.COMPLETED,
            worker_task_id="empty-1",
            message="done",
        )

    def result(self, worker_task_id):
        return WorkerResult(summary="")


def _reconciliation(store, provider="fake"):
    task = store.create_task(
        title="uncertain", description="x", provider=provider
    )
    store.update_task(task.id, status=TaskStatus.RECONCILIATION, error="unknown")
    return task


def _running(store, provider="fake", metadata=None):
    task = store.create_task(
        title="running",
        description="x",
        provider=provider,
        metadata=metadata or {},
    )
    store.update_task(task.id, status=TaskStatus.ASSIGNED)
    store.update_task(task.id, status=TaskStatus.RUNNING)
    return task


class TestRecoveryUncertainty:
    def test_restart_keeps_an_uncertain_task_uncertain(self, store):
        task = _reconciliation(store)
        manager = _manager(store)
        manager.recover(task.id)
        assert store.require_task(task.id).status is TaskStatus.RECONCILIATION
        kinds = [event["event_type"] for event in manager.events(task.id)]
        assert "recovery_completed" not in kinds

    def test_restart_of_a_running_task_stays_uncertain(self, store):
        task = _running(
            store,
            metadata={"fake": {"outcome": "success", "summary": "Done."}},
        )
        manager = _manager(store)
        manager.recover(task.id)
        recovered = store.require_task(task.id)
        assert recovered.status is TaskStatus.RECONCILIATION
        assert recovered.result is None

    def test_completion_without_a_result_is_not_success(self, store):
        task = _reconciliation(store, provider="claims")
        manager = _manager(store, _ClaimsCompletion())
        manager.recover(task.id)
        recovered = store.require_task(task.id)
        assert recovered.status is TaskStatus.RECONCILIATION
        assert recovered.result is None
        kinds = [event["event_type"] for event in manager.events(task.id)]
        assert "recovery_completed" not in kinds

    def test_a_partial_result_is_not_success(self, store):
        task = _reconciliation(store, provider="empty")
        manager = _manager(store, _EmptyResult())
        manager.recover(task.id)
        assert store.require_task(task.id).status is TaskStatus.RECONCILIATION

    def test_completion_while_cancelling_is_reconciliation(self, store):
        task = _running(store, provider="claims")
        store.update_task(task.id, status=TaskStatus.CANCELLING)
        manager = _manager(store, _ClaimsCompletion())
        manager.recover(task.id)
        recovered = store.require_task(task.id)
        assert recovered.status is TaskStatus.RECONCILIATION
        assert "being cancelled" in (recovered.error or "")

    def test_repeated_recovery_is_idempotent(self, store):
        task = _reconciliation(store)
        manager = _manager(store)
        manager.recover(task.id)
        manager.recover(task.id)
        kinds = [event["event_type"] for event in manager.events(task.id)]
        assert kinds.count("recovery_completed") == 0
        assert store.require_task(task.id).status is TaskStatus.RECONCILIATION

    def test_a_verified_completed_task_is_untouched(self, store):
        task = _running(store)
        store.update_task(task.id, status=TaskStatus.COMPLETED)
        store.update_task(task.id, result={"summary": "verified work"})
        manager = _manager(store)
        assert manager.recover() == []
        assert store.require_task(task.id).status is TaskStatus.COMPLETED

    def test_review_is_refused_without_a_verified_result(self, store):
        task = _running(store)
        store.update_task(task.id, status=TaskStatus.COMPLETED)
        manager = _manager(store)
        with pytest.raises(WorkerError, match="verified result"):
            manager.request_review(task.id)
