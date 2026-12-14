"""Regression tests for the Stage D2 lifecycle, approval and API fixes.

Each class names the finding it covers. Concurrency tests use real threads.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ultron.server.worker_routes import router
from ultron.tools.approval_store import STATUS_APPROVED
from ultron.workers import (
    FakeWorker,
    InvalidProjectPath,
    InvalidTransition,
    ProjectRegistry,
    ReviewStatus,
    TaskStatus,
    UnregisteredProject,
    WorkerError,
    WorkerManager,
    WorkerRegistry,
)


def _manager(store, worker=None, *, max_concurrent=1, approvals=None, **kwargs):
    registry = WorkerRegistry()
    registry.register(worker or FakeWorker())
    manager = WorkerManager(
        store,
        registry,
        max_concurrent=max_concurrent,
        auto_recover=False,
        approval_store_factory=(lambda: approvals) if approvals else None,
        policy_check=lambda _name: True,
        project_registry=ProjectRegistry(),
        **kwargs,
    )
    return manager


def _submit(manager, fake=None, **kwargs):
    values = {
        "title": "Task",
        "description": "Do the work.",
        "metadata": {"fake": fake or {}},
    }
    values.update(kwargs)
    return manager.create_and_submit(**values)


def _terminal_kinds(manager, task_id):
    return [
        event["event_type"]
        for event in manager.events(task_id)
        if event["event_type"]
        in {"completed", "failed", "cancelled", "interrupted"}
    ]


class _SlowSubmitFake(FakeWorker):
    def __init__(self, delay=0.0, **kwargs):
        super().__init__(**kwargs)
        self.submit_delay = delay
        self.started = threading.Event()
        self.returned = threading.Event()

    def submit(self, task, on_event=None):
        self.started.set()
        time.sleep(self.submit_delay)
        try:
            return super().submit(task, on_event)
        finally:
            self.returned.set()


class _SlowCancelFake(FakeWorker):
    """The first provider cancel blocks, so a timeout callback stalls there."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.cancel_entered = threading.Event()
        self.release_cancel = threading.Event()
        self._blocked_once = False

    def cancel(self, worker_task_id):
        if not self._blocked_once:
            self._blocked_once = True
            self.cancel_entered.set()
            self.release_cancel.wait(10.0)
        return super().cancel(worker_task_id)


class _BlockedSubmitFake(FakeWorker):
    """submit() waits until the test releases it."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.release = threading.Event()
        self.entered = threading.Event()

    def submit(self, task, on_event=None):
        self.entered.set()
        self.release.wait(10.0)
        return super().submit(task, on_event)


def _named_threads(prefix="worker-task-"):
    return [t for t in threading.enumerate() if t.name.startswith(prefix)]


# ---------------------------------------------------------------------------
# D2 / D3: thread lifecycle and concurrency slots
# ---------------------------------------------------------------------------
class TestExecutionLifecycle:
    def test_shutdown_during_a_slow_submit_leaves_no_thread(self, store):
        worker = _SlowSubmitFake(delay=0.4)
        manager = _manager(store, worker)
        _submit(manager)
        assert worker.started.wait(3.0)
        report = manager.close(timeout=5.0)
        assert report["closed"] is True
        assert report["orphans"] == []
        assert store.closed is True
        assert manager.wait_for_orphans(0.0) == []
        assert _named_threads() == []

    def test_timeout_then_immediate_shutdown_is_clean(self, store, wait_for):
        worker = _SlowSubmitFake(delay=0.6)
        manager = _manager(store, worker)
        task = manager.create_and_submit(
            title="Timeout",
            description="Slow start",
            metadata={"timeout_seconds": 0.05},
        )
        wait_for(
            lambda: store.require_task(task["id"]).status is TaskStatus.FAILED
        )
        report = manager.close(timeout=5.0)
        assert report["orphans"] == []
        assert store.closed is True
        assert _named_threads() == []

    def test_a_blocked_submit_thread_is_reported_and_the_store_stays_open(
        self, store
    ):
        worker = _BlockedSubmitFake()
        manager = _manager(store, worker)
        _submit(manager)
        assert worker.entered.wait(3.0)
        report = manager.close(timeout=0.2)
        assert report["closed"] is True
        assert report["orphans"], report
        assert report["store_closed"] is False
        assert store.closed is False
        # The store is still usable because a live thread may still need it.
        assert store.list_tasks() != []
        worker.release.set()
        assert manager.wait_for_orphans(5.0) == []
        # A second close finishes the deferred store shutdown.
        second = manager.close()
        assert second["store_closed"] is True
        assert store.closed is True

    def test_no_store_access_is_possible_after_a_clean_close(
        self, store, wait_for
    ):
        manager = _manager(store)
        task = _submit(manager)
        wait_for(
            lambda: store.get_task(task["id"]).status is TaskStatus.COMPLETED
        )
        report = manager.close()
        assert report["store_closed"] is True
        assert store.closed is True
        with pytest.raises(sqlite3.ProgrammingError):
            store.get_task(task["id"])
        assert _named_threads() == []

    def test_timeout_does_not_reuse_a_slot_while_submit_runs(self, store, wait_for):
        worker = _SlowSubmitFake(delay=0.5)
        manager = _manager(store, worker, max_concurrent=1)
        first = manager.create_and_submit(
            title="First",
            description="Times out while starting",
            metadata={"timeout_seconds": 0.05},
        )
        wait_for(
            lambda: store.require_task(first["id"]).status is TaskStatus.FAILED
        )
        second = manager.create_and_submit(title="Second", description="Waits")
        assert first["id"] in manager._slots
        assert store.require_task(second["id"]).status is TaskStatus.ASSIGNED
        # The first submit call is still on the stack, so the second must wait.
        time.sleep(0.15)
        assert store.require_task(second["id"]).status is TaskStatus.ASSIGNED
        wait_for(
            lambda: store.require_task(second["id"]).status is TaskStatus.RUNNING
        )
        assert first["id"] not in manager._slots
        wait_for(
            lambda: store.require_task(second["id"]).status
            is TaskStatus.COMPLETED
        )
        manager.close(close_store=False)

    def test_an_inflight_timeout_callback_keeps_the_store_open(self, store, wait_for):
        gate = threading.Event()
        worker = _SlowCancelFake(gate=gate)
        manager = _manager(store, worker)
        task = manager.create_and_submit(
            title="Timeout",
            description="Cancel callback stalls",
            metadata={"timeout_seconds": 0.05},
        )
        assert worker.cancel_entered.wait(5.0)
        report = manager.close(timeout=0.2)
        assert "worker-timeout-callback" in report["orphans"]
        assert report["store_closed"] is False
        assert store.closed is False
        # The callback is still running, so the task row must stay readable.
        assert store.get_task(task["id"]) is not None
        worker.release_cancel.set()
        assert manager.wait_for_orphans(5.0) == []
        assert manager.close()["store_closed"] is True
        gate.set()

    def test_cancel_waits_for_a_slow_submit_thread(self, store, wait_for):
        worker = _SlowSubmitFake(delay=0.4)
        manager = _manager(store, worker)
        task = _submit(manager)
        wait_for(
            lambda: store.require_task(task["id"]).status is TaskStatus.RUNNING
        )
        manager.cancel(task["id"])
        assert worker.returned.wait(3.0)
        wait_for(
            lambda: store.require_task(task["id"]).status is TaskStatus.CANCELLED
        )
        manager.close(timeout=5.0)
        assert _named_threads() == []
        assert store.closed is True


# ---------------------------------------------------------------------------
# D6 / D7: atomic review creation and expiry renewal
# ---------------------------------------------------------------------------
def _complete(manager, wait_for, fake=None):
    # A review now needs structural result evidence, not just a summary.
    evidence = {
        "files": [
            {
                "path": "tests/result.py",
                "change_type": "modified",
                "additions": 1,
                "deletions": 0,
            }
        ]
    }
    evidence.update(fake or {})
    task = _submit(manager, evidence)
    wait_for(
        lambda: manager.store.require_task(task["id"]).status
        is TaskStatus.COMPLETED
    )
    return task


class TestReviewAtomicity:
    def test_concurrent_reviews_share_one_persisted_id(
        self, store, approvals, wait_for
    ):
        manager = _manager(store, approvals=approvals)
        task = _complete(manager, wait_for)
        barrier = threading.Barrier(8)
        results = []
        errors = []

        def call():
            try:
                barrier.wait(5.0)
                results.append(manager.request_review(task["id"]))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=call) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        assert errors == []
        ids = {item["approval_id"] for item in results}
        assert len(ids) == 1, ids
        approval_id = ids.pop()
        assert approvals.get_action(approval_id) is not None
        stored = store.require_task(task["id"])
        assert stored.metadata["approval_id"] == approval_id
        rows = approvals.list_pending()
        matching = [a for a in rows if a.payload.get("task_id") == task["id"]]
        assert len(matching) == 1
        manager.close(close_store=False)

    def test_metadata_never_points_at_a_missing_approval(
        self, store, approvals, wait_for
    ):
        manager = _manager(store, approvals=approvals)
        task = _complete(manager, wait_for)
        review = manager.request_review(task["id"])
        stored = store.require_task(task["id"])
        assert stored.metadata["approval_id"] == review["approval_id"]
        assert approvals.get_action(review["approval_id"]) is not None
        manager.close(close_store=False)

    def test_expired_approval_is_cleared_and_can_be_renewed(
        self, store, approvals, wait_for
    ):
        manager = _manager(store, approvals=approvals)
        task = _complete(manager, wait_for)
        first = manager.request_review(task["id"])
        _expire(approvals, first["approval_id"])
        status = manager.status(task["id"])
        assert status["review_status"] == ReviewStatus.REVIEW_REQUIRED.value
        stored = store.require_task(task["id"])
        assert "approval_id" not in stored.metadata
        kinds = [event["event_type"] for event in manager.events(task["id"])]
        assert "approval_expired" in kinds
        # Historical record is preserved.
        assert approvals.get_action(first["approval_id"]) is not None

        second = manager.request_review(task["id"])
        assert second["approval_id"] != first["approval_id"]
        assert approvals.get_action(second["approval_id"]) is not None
        assert store.require_task(task["id"]).metadata["approval_id"] == (
            second["approval_id"]
        )
        manager.close(close_store=False)

    def test_expired_approval_is_never_treated_as_approved(
        self, store, approvals, wait_for
    ):
        manager = _manager(store, approvals=approvals)
        task = _complete(manager, wait_for)
        review = manager.request_review(task["id"])
        _expire(approvals, review["approval_id"])
        for _ in range(3):
            status = manager.status(task["id"])
            assert status["review_status"] != ReviewStatus.APPROVED.value
        manager.close(close_store=False)

    def test_concurrent_renewal_creates_one_new_approval(
        self, store, approvals, wait_for
    ):
        manager = _manager(store, approvals=approvals)
        task = _complete(manager, wait_for)
        first = manager.request_review(task["id"])
        _expire(approvals, first["approval_id"])
        barrier = threading.Barrier(6)
        ids = []
        errors = []

        def call():
            try:
                barrier.wait(5.0)
                ids.append(manager.request_review(task["id"])["approval_id"])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=call) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        assert errors == []
        assert len(set(ids)) == 1, ids
        new_id = ids[0]
        assert new_id != first["approval_id"]
        assert approvals.get_action(new_id) is not None
        manager.close(close_store=False)

    def test_an_approval_after_expiry_never_counts_as_approved(
        self, store, approvals, wait_for
    ):
        manager = _manager(store, approvals=approvals)
        task = _complete(manager, wait_for)
        review = manager.request_review(task["id"])
        _expire(approvals, review["approval_id"])
        # A late decision must not revive the expired approval.
        approvals.update_status(review["approval_id"], STATUS_APPROVED)
        status = manager.status(task["id"])
        assert status["review_status"] == ReviewStatus.REVIEW_REQUIRED.value
        stored = store.require_task(task["id"])
        assert "approval_id" not in stored.metadata
        manager.close(close_store=False)

    def test_expired_approval_route_refuses_a_late_decision(self, approvals):
        import ultron.server.approval_routes as routes

        action = approvals.queue_action(
            action_type="worker_result",
            description="Review a worker result",
            payload={"task_id": "task-x"},
            permission_key="worker_result:task-x",
            tier="medium",
            ttl_hours=1,
        )
        _expire(approvals, action.id)
        app = FastAPI()
        app.include_router(routes.router)
        original = routes._store
        routes._store = approvals
        try:
            client = TestClient(app)
            response = client.post(f"/v1/approvals/{action.id}/approve")
            assert response.status_code == 410
            assert approvals.get_action(action.id).status == "pending"
        finally:
            routes._store = original

    def test_phantom_reference_is_cleared(self, store, approvals, wait_for):
        manager = _manager(store, approvals=approvals)
        task = _complete(manager, wait_for)
        metadata = dict(store.require_task(task["id"]).metadata)
        metadata["approval_id"] = "does-not-exist"
        store.update_task(task["id"], metadata=metadata)
        store.update_task(
            task["id"], review_status=ReviewStatus.REVIEW_REQUIRED
        )
        review = manager.request_review(task["id"])
        assert review["approval_id"] != "does-not-exist"
        assert approvals.get_action(review["approval_id"]) is not None
        manager.close(close_store=False)


def _expire(store, approval_id):
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    store._conn.execute(
        "UPDATE pending_actions SET expires_at = ? WHERE id = ?",
        (past, approval_id),
    )
    store._conn.commit()


class TestApprovalBatch:
    def test_listing_uses_one_approval_lookup(self, store, approvals, wait_for):
        manager = _manager(store, approvals=approvals)
        tasks = [_complete(manager, wait_for) for _ in range(4)]
        for task in tasks:
            manager.request_review(task["id"])
        calls = []
        original = approvals.get_actions

        def counting(ids):
            calls.append(list(ids))
            return original(ids)

        approvals.get_actions = counting
        listed = manager.list_tasks()
        assert len(listed) == 4
        assert len(calls) == 1
        assert len(calls[0]) == 4
        manager.close(close_store=False)


# ---------------------------------------------------------------------------
# D8: reconciliation has a safe way out
# ---------------------------------------------------------------------------
def _reconciliation_task(store):
    task = store.create_task(
        title="Uncertain",
        description="Provider state unknown",
        provider="fake",
        review_required=False,
    )
    store.update_task(task.id, status=TaskStatus.RECONCILIATION, error="unknown")
    return task


class TestReconciliation:
    def test_cancel_resolves_reconciliation(self, store):
        task = _reconciliation_task(store)
        manager = _manager(store)
        status = manager.cancel(task.id)
        assert status["status"] == TaskStatus.CANCELLED.value
        events = manager.events(task.id)
        resolved = [e for e in events if e["event_type"] == "reconciliation_resolved"]
        assert len(resolved) == 1
        assert "cancelled" in resolved[0]["message"]
        assert resolved[0]["data"]["status"] == "cancelled"
        manager.close(close_store=False)

    def test_manual_resolution_records_reason_and_is_idempotent(self, store):
        task = _reconciliation_task(store)
        manager = _manager(store)
        status = manager.resolve_reconciliation(
            task.id, status="failed", reason="provider log shows a crash"
        )
        assert status["status"] == TaskStatus.FAILED.value
        assert store.require_task(task.id).error == "provider log shows a crash"
        events = manager.events(task.id)
        assert [e["event_type"] for e in events].count("failed") == 0
        assert [e["event_type"] for e in events].count(
            "reconciliation_resolved"
        ) == 1
        again = manager.resolve_reconciliation(
            task.id, status="failed", reason="second attempt"
        )
        assert again["action"] == "already_resolved"
        assert len(
            [e for e in manager.events(task.id)
             if e["event_type"] == "reconciliation_resolved"]
        ) == 1
        manager.close(close_store=False)

    def test_invalid_resolutions_are_rejected(self, store):
        task = _reconciliation_task(store)
        manager = _manager(store)
        with pytest.raises(WorkerError):
            manager.resolve_reconciliation(task.id, status="cancelled", reason=" ")
        with pytest.raises(WorkerError):
            manager.resolve_reconciliation(
                task.id, status="running", reason="not terminal"
            )
        with pytest.raises(WorkerError):
            manager.resolve_reconciliation(
                task.id, status="completed", reason="no evidence"
            )
        open_task = manager.create_task(title="Pending", description="x")
        with pytest.raises(InvalidTransition):
            manager.resolve_reconciliation(
                open_task["id"], status="cancelled", reason="wrong state"
            )
        assert store.require_task(task.id).status is TaskStatus.RECONCILIATION
        manager.close(close_store=False)


# ---------------------------------------------------------------------------
# D9 / D10: bookkeeping, shutdown events and one terminal event
# ---------------------------------------------------------------------------
class TestBookkeepingAndEvents:
    def test_completed_task_has_no_shutdown_event(self, store, wait_for):
        manager = _manager(store)
        task = _complete(manager, wait_for)
        manager.close(close_store=False)
        kinds = [event["event_type"] for event in manager.events(task["id"])]
        assert "manager_shutdown" not in kinds

    def test_active_task_shutdown_event_describes_the_real_state(self, store, wait_for):
        gate = threading.Event()
        worker = FakeWorker(gate=gate)
        manager = _manager(store, worker)
        task = _submit(manager)
        wait_for(
            lambda: store.require_task(task["id"]).status is TaskStatus.RUNNING
        )
        manager.close(close_store=False, timeout=5.0)
        events = [e for e in manager.events(task["id"])
                  if e["event_type"] == "manager_shutdown"]
        assert len(events) == 1
        assert events[0]["data"]["status"] == "running"
        assert "running" in events[0]["message"]
        assert store.require_task(task["id"]).status is TaskStatus.RUNNING
        gate.set()

    def test_fake_worker_prunes_finished_jobs(self, store, wait_for):
        worker = FakeWorker(max_jobs=4)
        manager = _manager(store, worker)
        for _ in range(12):
            task = _submit(manager)
            wait_for(
                lambda: store.get_task(task["id"]).status
                is TaskStatus.COMPLETED
            )
        assert worker.job_count <= 4
        wait_for(lambda: manager._worker_ids == {})
        wait_for(lambda: manager._slots == set())
        manager.close(close_store=False)

    def test_exactly_one_terminal_event_per_outcome(self, store, wait_for):
        manager = _manager(store)
        done = _submit(manager)
        wait_for(
            lambda: store.get_task(done["id"]).status is TaskStatus.COMPLETED
        )
        failed = _submit(manager, {"outcome": "failure", "error": "boom"})
        wait_for(
            lambda: store.get_task(failed["id"]).status is TaskStatus.FAILED
        )
        assert _terminal_kinds(manager, done["id"]) == ["completed"]
        assert _terminal_kinds(manager, failed["id"]) == ["failed"]
        manager.close(close_store=False)

    def test_late_completion_after_cancel_is_recorded_once(self, store, wait_for):
        gate = threading.Event()
        worker = FakeWorker(gate=gate)
        manager = _manager(store, worker)
        task = _submit(manager)
        wait_for(
            lambda: store.get_task(task["id"]).status is TaskStatus.RUNNING
        )
        store.update_task(task["id"], status=TaskStatus.CANCELLING)
        manager._finish_from_provider(
            task["id"], TaskStatus.COMPLETED, None
        )
        manager._finish_from_provider(
            task["id"], TaskStatus.COMPLETED, None
        )
        final = store.require_task(task["id"])
        assert final.status is TaskStatus.CANCELLED
        assert _terminal_kinds(manager, task["id"]) == ["cancelled"]
        gate.set()
        manager.close(close_store=False)

    def test_duplicate_provider_terminal_events_are_ignored(self, store, wait_for):
        manager = _manager(store)
        task = _submit(manager)
        wait_for(
            lambda: store.get_task(task["id"]).status is TaskStatus.COMPLETED
        )
        manager._finish_from_provider(task["id"], TaskStatus.FAILED, None)
        assert _terminal_kinds(manager, task["id"]) == ["completed"]
        manager.close(close_store=False)


class TestRetention:
    def test_event_history_is_capped_and_task_rows_are_kept(self, store):
        task = store.create_task(
            title="Loud", description="Many events", provider="fake",
            review_required=False,
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.update_task(task.id, status=TaskStatus.COMPLETED)
        for index in range(300):
            store.append_event(task.id, "progress", message=str(index))
        active = store.create_task(
            title="Active", description="Not terminal", provider="fake"
        )
        for index in range(10):
            store.append_event(active.id, "progress", message=str(index))
        result = store.prune_history(max_events_per_task=40, keep_recent_events=10)
        assert result["tasks_pruned"] == 1
        # 300 events: keep the first plus the newest ten; the rest go.
        assert result["events_removed"] == 289
        kept = store.list_events(task.id)
        assert len(kept) == 12  # first, newest ten, and the prune marker
        assert kept[0]["message"] == "0"
        assert kept[-1]["event_type"] == "history_pruned"
        assert store.get_task(task.id) is not None
        assert len(store.list_events(active.id)) == 10

    def test_review_pending_history_is_never_pruned(self, store):
        task = store.create_task(
            title="Awaiting review", description="Keep history", provider="fake"
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.update_task(task.id, status=TaskStatus.COMPLETED)
        for index in range(100):
            store.append_event(task.id, "progress", message=str(index))
        assert store.prune_history(max_events_per_task=10, keep_recent_events=5) == {
            "tasks_pruned": 0,
            "events_removed": 0,
        }
        assert len(store.list_events(task.id)) == 100


# ---------------------------------------------------------------------------
# D11 / D12: metadata limit, project allowlist, content type
# ---------------------------------------------------------------------------
class TestProjectAllowlist:
    def test_empty_path_is_allowed(self, tmp_path):
        registry = ProjectRegistry()
        assert registry.accept("") == ""

    def test_relative_and_missing_paths_are_rejected(self, tmp_path):
        registry = ProjectRegistry()
        with pytest.raises(InvalidProjectPath):
            registry.accept("relative/project")
        with pytest.raises(InvalidProjectPath):
            registry.accept(str(tmp_path / "does-not-exist"))

    def test_unregistered_absolute_path_is_rejected(self, tmp_path):
        registry = ProjectRegistry()
        with pytest.raises(UnregisteredProject):
            registry.accept(str(tmp_path))

    def test_registered_root_and_child_are_accepted(self, tmp_path):
        root = tmp_path / "repo"
        child = root / "src"
        child.mkdir(parents=True)
        registry = ProjectRegistry([str(root)])
        assert registry.accept(str(root)) == str(root.resolve())
        assert registry.accept(str(child)) == str(child.resolve())

    def test_windows_case_and_separator_normalisation(self, tmp_path):
        root = tmp_path / "Repo"
        root.mkdir()
        registry = ProjectRegistry([str(root)])
        assert registry.accept(str(root).upper()) == str(root.resolve())
        assert registry.accept(str(root).replace(os.sep, "/")) == str(root.resolve())

    def test_sibling_with_the_same_prefix_is_rejected(self, tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        sibling = tmp_path / "repo-other"
        sibling.mkdir()
        registry = ProjectRegistry([str(root)])
        with pytest.raises(UnregisteredProject):
            registry.accept(str(sibling))

    def test_manager_stores_the_normalised_path(self, store, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        manager = _manager(store)
        manager.register_project(str(project))
        task = manager.create_task(
            title="Registered", description="ok", project_path=str(project)
        )
        assert store.require_task(task["id"]).project_path == str(project.resolve())
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        with pytest.raises(UnregisteredProject):
            manager.create_task(
                title="Nope", description="x",
                project_path=str(elsewhere),
            )
        manager.close(close_store=False)

    def test_metadata_size_limit(self, store):
        manager = _manager(store)
        with pytest.raises(WorkerError):
            manager.create_task(
                title="Huge",
                description="x",
                metadata={"blob": "x" * (65 * 1024)},
            )
        task = manager.create_task(
            title="Fine", description="x", metadata={"blob": "x" * 1024}
        )
        assert task["id"]
        manager.close(close_store=False)


@pytest.fixture
def api(tmp_path, store, approvals):
    project = tmp_path / "registered-project"
    project.mkdir()
    worker = FakeWorker()
    manager = _manager(store, worker, approvals=approvals)
    manager.register_project(str(project))
    app = FastAPI()
    app.include_router(router)
    app.state.worker_manager = manager
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client, manager, str(project)
    manager.close(close_store=False)


class TestWorkerApi:
    def test_unsupported_content_type_is_415(self, api):
        client, _manager_, _project = api
        response = client.post(
            "/v1/ultron/workers/tasks",
            content=json.dumps({"title": "x", "description": "y"}),
            headers={"content-type": "text/plain"},
        )
        assert response.status_code == 415

    def test_unregistered_project_path_is_403(self, api, tmp_path):
        client, _manager_, _project = api
        response = client.post(
            "/v1/ultron/workers/tasks",
            json={"title": "x", "description": "y", "project_path": str(tmp_path)},
        )
        assert response.status_code == 403
        assert "not registered" in response.json()["detail"]

    def test_relative_project_path_is_400(self, api):
        client, _manager_, _project = api
        response = client.post(
            "/v1/ultron/workers/tasks",
            json={"title": "x", "description": "y", "project_path": "src"},
        )
        assert response.status_code == 400

    def test_registered_project_path_is_accepted(self, api):
        client, _manager_, project = api
        response = client.post(
            "/v1/ultron/workers/tasks",
            json={
                "title": "x",
                "description": "y",
                "project_path": project,
                "review_required": False,
            },
        )
        assert response.status_code == 200, response.text

    def test_oversized_metadata_is_400(self, api):
        client, _manager_, _project = api
        response = client.post(
            "/v1/ultron/workers/tasks",
            json={
                "title": "x",
                "description": "y",
                "metadata": {"blob": "x" * (65 * 1024)},
            },
        )
        assert response.status_code == 400

    def test_resolve_endpoint_only_accepts_reconciliation(self, api):
        client, manager, _project = api
        task = manager.store.create_task(
            title="Uncertain", description="x", provider="fake"
        )
        manager.store.update_task(task.id, status=TaskStatus.RECONCILIATION)
        response = client.post(
            f"/v1/ultron/workers/tasks/{task.id}/resolve",
            json={"status": "cancelled", "reason": "user decided to stop"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["task"]["status"] == "cancelled"
        again = client.post(
            f"/v1/ultron/workers/tasks/{task.id}/resolve",
            json={"status": "cancelled", "reason": "again"},
        )
        assert again.status_code == 200
        assert again.json()["task"]["action"] == "already_resolved"
        conflicting = client.post(
            f"/v1/ultron/workers/tasks/{task.id}/resolve",
            json={"status": "failed", "reason": "different outcome"},
        )
        assert conflicting.status_code == 409


# ---------------------------------------------------------------------------
# Stage D2 audit regressions: cross-instance review and terminal atomicity
# ---------------------------------------------------------------------------
class TestCrossInstanceReview:
    def test_two_managers_create_exactly_one_approval(self, tmp_path):
        from ultron.tools.approval_store import ApprovalStore
        from ultron.workers import WorkerStore

        database = tmp_path / "workers.db"
        approvals_path = str(tmp_path / "approvals.db")
        store_a = WorkerStore(database)
        store_b = WorkerStore(database)
        approvals_a = ApprovalStore(approvals_path)
        approvals_b = ApprovalStore(approvals_path)
        manager_a = _manager(store_a, approvals=approvals_a)
        manager_b = _manager(store_b, approvals=approvals_b)
        try:
            task = store_a.create_task(
                title="Cross", description="x", provider="fake"
            )
            for status in (
                TaskStatus.ASSIGNED,
                TaskStatus.RUNNING,
                TaskStatus.COMPLETED,
            ):
                store_a.update_task(task.id, status=status)
            store_a.update_task(
                task.id,
                result={
                    "summary": "done",
                    "files_changed": [
                        {"path": "x.py", "change_type": "modified"}
                    ],
                },
            )
            # Force both callers to see "no pending approval" before either
            # inserts, which is exactly the cross-instance race.
            barrier = threading.Barrier(2)
            for store_ref in (approvals_a, approvals_b):
                original = store_ref.find_pending_by_permission_key

                def finder(key, _original=original):
                    found = _original(key)
                    try:
                        barrier.wait(5.0)
                    except threading.BrokenBarrierError:
                        pass
                    return found

                store_ref.find_pending_by_permission_key = finder
            ids = []
            errors = []

            def call(manager_ref):
                try:
                    ids.append(
                        manager_ref.request_review(task.id)["approval_id"]
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [
                threading.Thread(target=call, args=(item,))
                for item in (manager_a, manager_b)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)
            assert errors == []
            rows = approvals_a._conn.execute(
                "SELECT id FROM pending_actions WHERE permission_key = ?",
                (f"worker_result:{task.id}",),
            ).fetchall()
            assert len(rows) == 1, [tuple(row) for row in rows]
            approval_id = rows[0][0]
            assert set(ids) == {approval_id}
            metadata = store_a.require_task(task.id).metadata or {}
            assert metadata.get("approval_id") == approval_id
        finally:
            manager_a.close(close_store=False)
            manager_b.close(close_store=False)
            approvals_a.close()
            approvals_b.close()
            store_a.close()
            store_b.close()

    def test_a_live_approval_is_reused_not_duplicated(self, approvals):
        first = approvals.queue_unique_action(
            action_type="worker_result",
            description="Review a worker result",
            payload={"task_id": "task-1"},
            permission_key="worker_result:task-1",
            tier="medium",
        )
        second = approvals.queue_unique_action(
            action_type="worker_result",
            description="Review a worker result",
            payload={"task_id": "task-1"},
            permission_key="worker_result:task-1",
            tier="medium",
        )
        assert second.id == first.id
        matching = [
            item
            for item in approvals.list_pending()
            if item.permission_key == "worker_result:task-1"
        ]
        assert len(matching) == 1

    def test_a_plain_queue_cannot_replace_a_live_worker_approval(
        self, approvals
    ):
        first = approvals.queue_unique_action(
            action_type="worker_result",
            description="Review a worker result",
            payload={"task_id": "task-2"},
            permission_key="worker_result:task-2",
            tier="medium",
        )
        with pytest.raises(sqlite3.IntegrityError):
            approvals.queue_action(
                action_type="worker_result",
                description="Replace it",
                payload={"task_id": "task-2"},
                permission_key="worker_result:task-2",
                tier="medium",
            )
        assert approvals.get_action(first.id) is not None


class TestTerminalTransaction:
    def test_finish_task_writes_state_and_event_together(self, store):
        task = store.create_task(
            title="Atomic", description="x", provider="fake"
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            message="done",
            data={"ok": True},
            completed_at=store._clock(),
        )
        assert store.require_task(task.id).status is TaskStatus.COMPLETED
        events = store.list_events(task.id)
        assert [event["event_type"] for event in events] == ["completed"]

    def test_a_failed_event_write_rolls_back_the_terminal_state(
        self, store, wait_for
    ):
        gate = threading.Event()
        worker = FakeWorker(gate=gate)
        manager = _manager(store, worker)
        task = _submit(manager)
        wait_for(
            lambda: store.get_task(task["id"]).status is TaskStatus.RUNNING
        )
        original = store._insert_event_locked

        def failing(task_id, event_type, *, message="", data=None):
            if event_type == "completed":
                raise RuntimeError("simulated crash before the terminal event")
            return original(task_id, event_type, message=message, data=data)

        store._insert_event_locked = failing
        original_result = manager._collect_result
        manager._collect_result = lambda _task, _status: {
            "summary": "done",
            "files_changed": [
                {"path": "x.py", "change_type": "modified"}
            ],
        }
        try:
            with pytest.raises(RuntimeError):
                manager._finish_from_provider(
                    task["id"], TaskStatus.COMPLETED, None
                )
        finally:
            store._insert_event_locked = original
            manager._collect_result = original_result
        # Neither half is durable: no terminal row without its event.
        assert store.require_task(task["id"]).status is TaskStatus.RUNNING
        assert _terminal_kinds(manager, task["id"]) == []
        gate.set()
        wait_for(
            lambda: store.get_task(task["id"]).status is TaskStatus.COMPLETED
        )
        assert _terminal_kinds(manager, task["id"]) == ["completed"]
        manager.close(close_store=False)
