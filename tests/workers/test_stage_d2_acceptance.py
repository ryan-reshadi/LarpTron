"""Adversarial acceptance tests for the Stage D2 findings.

Each class covers one finding: D2 shutdown, D5 ownership, D10 terminal
idempotency, D11 metadata and X6b verification. The fixtures are local; no
real provider, process or network is used.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from ultron.tools.approval_store import ApprovalStore
from ultron.workers import (
    ExecutionIdentity,
    FakeWorker,
    InvalidTransition,
    TaskStatus,
    WorkerError,
    WorkerManager,
    WorkerRegistry,
    WorkerShuttingDown,
    WorkerStore,
    identify_workspace_owner,
)
from ultron.workers.base import (
    FileChange,
    ResultNotReady,
    TaskWorker,
    WorkerEvent,
    WorkerResult,
    WorkerStatus,
)
from ultron.workers.manager import (
    MAX_METADATA_BYTES,
    MAX_METADATA_STRING,
)

FILES = [
    {
        "path": "tests/result.py",
        "change_type": "modified",
        "additions": 1,
        "deletions": 0,
    }
]
ARTIFACT = {"id": "report.md", "sha256": "a" * 64}


def _manager(store, worker=None, *, inspector=None, approvals=None):
    registry = WorkerRegistry()
    registry.register(worker or FakeWorker())
    return WorkerManager(
        store,
        registry,
        auto_recover=False,
        policy_check=lambda _name: True,
        process_inspector=inspector,
        approval_store_factory=(lambda: approvals) if approvals else None,
    )


def _submit(manager, fake=None, *, provider="fake"):
    return manager.create_and_submit(
        title="Task",
        description="Do the work.",
        provider=provider,
        metadata={"fake": fake or {}},
    )


def _wait(predicate, timeout=5.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class _Inspector:
    """Deterministic process facts for ownership tests."""

    def __init__(self, readings):
        self.readings = list(readings)
        self.calls = 0

    def inspect(self, pid):
        self.calls += 1
        if not self.readings:
            return None, None
        return self.readings.pop(0)


class _GatedWorker(FakeWorker):
    provider_id = "gated"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.go = threading.Event()
        self.paused = threading.Event()
        self.resume = threading.Event()

    def submit(self, task, on_event=None):
        def fire():
            self.go.wait(10.0)
            on_event(
                WorkerEvent(
                    kind="completed",
                    message="done",
                    data={"worker_task_id": "gated-1"},
                )
            )

        threading.Thread(target=fire, daemon=True).start()
        return "gated-1"

    def result(self, worker_task_id):
        return WorkerResult(
            summary="done",
            files_changed=[FileChange(path="x.py")],
        )

    def cancel(self, worker_task_id):
        return True

    def close(self):
        pass

    def recover(self, worker_task_id, context):
        return None


class _RecoverSeen(FakeWorker):
    provider_id = "seen"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.recoveries = 0

    def recover(self, worker_task_id, context):
        self.recoveries += 1
        return WorkerStatus(state=TaskStatus.FAILED, message="proved failed")


# ---------------------------------------------------------------------------
# D2: one shutdown, drained callbacks, recoverable work
# ---------------------------------------------------------------------------
class TestShutdownLifecycle:
    def test_concurrent_close_never_closes_the_store_under_the_owner(
        self, store
    ):
        worker = FakeWorker(step_delay=30.0)
        manager = _manager(store, worker)
        first = _submit(manager)
        assert _wait(
            lambda: store.require_task(first["id"]).status
            is TaskStatus.RUNNING
        )
        second = _submit(manager)
        assert store.require_task(second["id"]).status is TaskStatus.ASSIGNED
        assert second["id"] in manager._queued

        paused = threading.Event()
        resume = threading.Event()
        original_get = store.get_task
        closed_access: list[str] = []
        close_calls: list[int] = []
        original_close = store.close
        original_prune = store.prune_history

        def pausing_get(task_id):
            if (
                manager._closing
                and task_id == second["id"]
                and not paused.is_set()
            ):
                paused.set()
                resume.wait(10.0)
            return original_get(task_id)

        def recording_prune(**kwargs):
            if store.closed:
                closed_access.append("prune_history")
            return original_prune(**kwargs)

        def recording_close():
            close_calls.append(1)
            return original_close()

        store.get_task = pausing_get
        store.prune_history = recording_prune
        store.close = recording_close
        errors: list[BaseException] = []

        def run_close():
            try:
                manager.close(close_store=True, timeout=0.3)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        owner = threading.Thread(target=run_close, daemon=True)
        owner.start()
        assert paused.wait(5.0)
        import time

        started = time.monotonic()
        other = manager.close(close_store=True, timeout=0.2)
        elapsed = time.monotonic() - started
        # The non-owner must not close the store while the owner still needs
        # it, must report that shutdown is unfinished, and must stay bounded
        # even though the owner is paused inside a store call.
        assert elapsed < 3.0, elapsed
        assert store.closed is False
        assert other["closed"] is False or other["store_closed"] is False
        assert "store_closed" in other
        resume.set()
        owner.join(15.0)
        assert errors == []
        assert store.closed is True
        assert close_calls == [1]
        assert closed_access == []

    def test_a_callback_waiting_for_the_lock_cannot_reach_a_closed_store(
        self, store
    ):
        manager = _manager(store)
        task = manager.create_task(title="callback", description="x")
        closed_access: list[str] = []
        original_get = store.get_task

        def recording_get(task_id):
            if store.closed:
                closed_access.append(task_id)
            return original_get(task_id)

        store.get_task = recording_get
        manager._lock.acquire()
        try:
            callback = threading.Thread(
                target=lambda: manager._handle_event(
                    task["id"],
                    WorkerEvent(kind="progress", progress=10.0),
                ),
                daemon=True,
            )
            callback.start()
            import time

            time.sleep(0.05)  # the callback is waiting for the manager lock
            closer = threading.Thread(
                target=lambda: manager.close(close_store=True, timeout=1.0),
                daemon=True,
            )
            closer.start()
            time.sleep(0.05)
        finally:
            manager._lock.release()
        callback.join(5.0)
        closer.join(5.0)
        assert not callback.is_alive()
        assert not closer.is_alive()
        assert store.closed is True
        assert closed_access == []

    def test_an_inflight_callback_keeps_the_store_open_until_it_finishes(
        self, store
    ):
        worker = _GatedWorker()
        manager = _manager(store, worker)
        after_close: list[str] = []
        original_get = store.get_task

        def recording_get(task_id):
            if store.closed:
                after_close.append(task_id)
            return original_get(task_id)

        store.get_task = recording_get

        def tracer(frame, event, arg):
            if (
                event == "call"
                and frame.f_code.co_name == "_finish_from_provider"
                and not worker.paused.is_set()
            ):
                worker.paused.set()
                worker.resume.wait(10.0)
            return tracer

        threading.settrace(tracer)
        try:
            task = _submit(manager, provider="gated")
            assert _wait(
                lambda: store.get_task(task["id"]).worker_task_id
                == "gated-1"
            )
            worker.go.set()
            assert worker.paused.wait(5.0)
            report = manager.close(close_store=True, timeout=0.3)
            # The callback is drained or the store stays open. It is never
            # closed under the callback.
            assert store.closed is False
            assert "worker-callback" in report["orphans"]
        finally:
            worker.resume.set()
            threading.settrace(None)
        assert _wait(lambda: manager.wait_for_orphans(0.0) == [], 5.0)
        second = manager.close()
        assert second["store_closed"] is True
        assert store.closed is True
        assert after_close == []

    def test_a_running_task_becomes_immediately_recoverable(self, store):
        gate = threading.Event()
        manager = _manager(store, FakeWorker(gate=gate))
        task = _submit(manager)
        assert _wait(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.RUNNING
        )
        report = manager.close(close_store=False, timeout=1.0)
        assert report["orphans"] == []
        # The clean shutdown releases the old lease; the row stays running for
        # the next manager to reconcile.
        assert store.require_task(task["id"]).status is TaskStatus.RUNNING
        assert store.get_lease(task["id"]) is None
        kinds = [
            event["event_type"]
            for event in store.list_events(task["id"])
        ]
        assert "manager_shutdown" in kinds
        assert "lease_released" in kinds

        reopened = WorkerStore(store.db_path)
        try:
            recovery = _manager(reopened)
            outcome = recovery.recover(task["id"])
            stored = reopened.require_task(task["id"])
            assert stored.status is TaskStatus.RECONCILIATION
            assert outcome and outcome[0]["action"] == "reconciliation"
            recovery.close(close_store=False)
        finally:
            reopened.close()

    def test_repeated_close_returns_the_same_report(self, store):
        manager = _manager(store)
        _submit(manager)
        first = manager.close(close_store=False)
        second = manager.close(close_store=False)
        assert first["closed"] is True
        assert second["closed"] is True
        assert second["store_closed"] is False

    def test_the_api_returns_503_after_the_store_closes(self, store):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from ultron.server.worker_routes import router

        manager = _manager(store)
        manager.close()
        app = FastAPI()
        app.include_router(router)
        app.state.worker_manager = manager
        client = TestClient(app, base_url="http://127.0.0.1")
        response = client.get("/v1/ultron/workers/tasks/task-x")
        assert response.status_code == 503
        assert "closed" in response.json()["detail"]

    def test_store_access_after_close_is_still_refused(self, store):
        manager = _manager(store)
        _submit(manager)
        manager.close()
        with pytest.raises(sqlite3.ProgrammingError):
            store.get_task("task-x")
        # The manager surface maps the same state to the typed 503 error.
        with pytest.raises(WorkerShuttingDown):
            manager.status("task-x")

    def test_a_hanging_provider_close_is_bounded(self, store):
        class HangingClose(FakeWorker):
            provider_id = "hanging-close"

            def __init__(self):
                super().__init__()
                self.closing = threading.Event()
                self.release = threading.Event()

            def close(self):
                self.closing.set()
                self.release.wait(10.0)

        worker = HangingClose()
        manager = _manager(store, worker)
        _submit(manager, provider="hanging-close")
        import time

        started = time.monotonic()
        report = manager.close(close_store=True, timeout=0.2)
        assert time.monotonic() - started < 3.0
        assert "worker-registry-close" in report["orphans"]
        assert store.closed is False
        worker.release.set()
        assert manager.wait_for_orphans(5.0) == []
        assert manager.close()["store_closed"] is True

    def test_a_hanging_provider_result_does_not_hold_the_manager_lock(
        self, store
    ):
        class HangingResult(TaskWorker):
            provider_id = "hanging-result"

            def __init__(self):
                self.go = threading.Event()
                self.entered = threading.Event()
                self.release = threading.Event()

            def available(self):
                return True

            def submit(self, task, on_event=None):
                def fire():
                    self.go.wait(10.0)
                    on_event(
                        WorkerEvent(
                            kind="completed",
                            message="done",
                            data={"worker_task_id": "hanging-result-1"},
                        )
                    )

                threading.Thread(target=fire, daemon=True).start()
                return "hanging-result-1"

            def status(self, worker_task_id):
                return WorkerStatus(
                    state=TaskStatus.RUNNING,
                    worker_task_id=worker_task_id,
                )

            def result(self, worker_task_id):
                self.entered.set()
                self.release.wait(10.0)
                return WorkerResult(
                    summary="done", files_changed=[FileChange(path="x.py")]
                )

            def cancel(self, worker_task_id):
                return True

            def close(self):
                pass

        worker = HangingResult()
        manager = _manager(store, worker)
        task = manager.create_and_submit(
            title="Result", description="x", provider="hanging-result"
        )
        assert _wait(
            lambda: store.require_task(task["id"]).worker_task_id
            is not None
        )
        worker.go.set()
        assert worker.entered.wait(5.0)
        import time

        started = time.monotonic()
        report = manager.close(close_store=True, timeout=0.2)
        assert time.monotonic() - started < 3.0
        assert "worker-callback" in report["orphans"]
        assert store.closed is False
        worker.release.set()
        assert manager.wait_for_orphans(5.0) == []
        stored = store.require_task(task["id"])
        assert stored.status is TaskStatus.COMPLETED
        assert stored.result["verification"]["verified"] is True
        assert manager.close()["store_closed"] is True

    def test_a_slow_terminal_write_cannot_hold_close_past_its_budget(
        self, store
    ):
        worker = _GatedWorker()
        manager = _manager(store, worker)
        task = manager.create_and_submit(
            title="Slow write", description="x", provider="gated"
        )
        assert _wait(
            lambda: store.require_task(task["id"]).worker_task_id
            is not None
        )
        import time

        original = store.finish_task
        entered = threading.Event()

        def slow_finish(*args, **kwargs):
            entered.set()
            time.sleep(1.5)
            return original(*args, **kwargs)

        store.finish_task = slow_finish
        try:
            worker.go.set()
            assert entered.wait(5.0)
            started = time.monotonic()
            report = manager.close(close_store=True, timeout=0.2)
            elapsed = time.monotonic() - started
            assert elapsed < 1.0
            assert report["closed"] is False
            assert report["store_closed"] is False
            assert "manager-lock" in report["orphans"]
            assert _wait(
                lambda: store.require_task(task["id"]).status
                is TaskStatus.COMPLETED,
                5.0,
            )
            assert manager.close()["store_closed"] is True
        finally:
            store.finish_task = original

    def test_a_callback_that_starts_a_slow_write_during_close_is_bounded(
        self, store
    ):
        worker = _GatedWorker()
        manager = _manager(store, worker)
        paused = threading.Event()
        resume = threading.Event()

        def tracer(frame, event, arg):
            if (
                event == "call"
                and frame.f_code.co_name == "_finish_from_provider"
                and not paused.is_set()
            ):
                paused.set()
                resume.wait(10.0)
            return tracer

        import time

        original = store.finish_task
        entered = threading.Event()
        release_write = threading.Event()

        def slow_finish(*args, **kwargs):
            entered.set()
            release_write.wait(10.0)
            return original(*args, **kwargs)

        store.finish_task = slow_finish
        result: dict[str, object] = {}
        try:
            threading.settrace(tracer)
            task = _submit(manager, provider="gated")
            assert _wait(
                lambda: store.require_task(task["id"]).worker_task_id
                is not None
            )
            worker.go.set()
            assert paused.wait(5.0)

            def closer() -> None:
                result["report"] = manager.close(
                    close_store=True, timeout=0.5
                )

            started = time.monotonic()
            thread = threading.Thread(target=closer)
            thread.start()
            assert _wait(lambda: manager._closing, 2.0)
            resume.set()
            assert entered.wait(5.0)
            thread.join(3.0)
            assert not thread.is_alive()
            assert time.monotonic() - started < 2.0
            report = result["report"]
            assert "worker-callback" in report["orphans"]
            assert store.closed is False
            release_write.set()
            assert _wait(lambda: manager.wait_for_orphans(0.0) == [], 5.0)
            assert store.require_task(task["id"]).status is TaskStatus.COMPLETED
            assert manager.close()["store_closed"] is True
        finally:
            resume.set()
            release_write.set()
            threading.settrace(None)
            store.finish_task = original

    def test_a_hanging_provider_cancel_is_bounded(self, store):
        class SlowCancel(FakeWorker):
            provider_id = "slow-cancel"

            def __init__(self):
                super().__init__(gate=threading.Event())
                self.started = threading.Event()
                self.release = threading.Event()

            def cancel(self, worker_task_id):
                self.started.set()
                self.release.wait(10.0)
                return False

        worker = SlowCancel()
        manager = _manager(store, worker)
        _submit(manager, provider="slow-cancel")
        assert _wait(
            lambda: store.list_tasks(status=TaskStatus.RUNNING)
        )
        import time

        started = time.monotonic()
        report = manager.close(close_store=True, timeout=0.5)
        assert time.monotonic() - started < 3.0
        assert "worker-provider-cancel" in report["orphans"]
        assert store.closed is False
        worker.release.set()
        assert manager.wait_for_orphans(5.0) == []
        assert manager.close()["store_closed"] is True

    def test_a_deferred_lease_is_released_once_the_orphan_exits(self, store):
        """A worker that cannot be stopped keeps its task recoverable later."""

        class Stuck(TaskWorker):
            provider_id = "stuck"

            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()

            def available(self):
                return True

            def submit(self, task, on_event=None):
                self.entered.set()
                self.release.wait(10.0)
                return "stuck-1"

            def status(self, worker_task_id):
                return WorkerStatus(
                    state=TaskStatus.RUNNING, worker_task_id=worker_task_id
                )

            def result(self, worker_task_id):
                raise ResultNotReady("still running")

            def cancel(self, worker_task_id):
                return False  # cannot stop it

            def close(self):
                pass

        worker = Stuck()
        manager = _manager(store, worker)
        task = manager.create_and_submit(
            title="Stuck", description="x", provider="stuck"
        )
        assert worker.entered.wait(5.0)
        report = manager.close(close_store=True, timeout=0.1)
        assert report["orphans"]
        assert store.get_lease(task["id"]) is not None
        worker.release.set()
        assert manager.wait_for_orphans(5.0) == []
        assert store.require_task(task["id"]).status is TaskStatus.RUNNING
        assert store.get_lease(task["id"]) is not None

        lease_at_close: list[object] = []
        original_close = store.close

        def recording_close():
            lease_at_close.append(store.get_lease(task["id"]))
            return original_close()

        store.close = recording_close
        try:
            second = manager.close()
        finally:
            store.close = original_close
        assert lease_at_close == [None]
        assert second["store_closed"] is True
        assert store.closed is True

    def test_close_while_submit_is_blocked_keeps_the_store_safe(self, store):
        class Blocked(FakeWorker):
            provider_id = "blocked"

            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def submit(self, task, on_event=None):
                self.entered.set()
                self.release.wait(10.0)
                return super().submit(task, on_event)

        worker = Blocked()
        manager = _manager(store, worker)
        task = manager.create_and_submit(
            title="Blocked", description="x", provider="blocked"
        )
        assert worker.entered.wait(5.0)
        report = manager.close(close_store=True, timeout=0.2)
        assert report["orphans"]
        assert report["store_closed"] is False
        assert store.get_task(task["id"]) is not None
        worker.release.set()
        assert manager.wait_for_orphans(5.0) == []
        assert manager.close()["store_closed"] is True


# ---------------------------------------------------------------------------
# D5: execution identity, never workspace or command line
# ---------------------------------------------------------------------------
class TestOwnership:
    def test_workspace_alone_is_never_ownership(self):
        result = identify_workspace_owner(
            "C:\\work\\project", identity=None, inspector=_Inspector([])
        )
        assert result.alive is None

    def test_matching_identity_is_alive(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        inspector = _Inspector([(True, 1000.0), (True, 1000.0)])
        result = identify_workspace_owner(
            "C:\\work\\project", identity=identity, inspector=inspector
        )
        assert result.alive is True
        assert result.pid == 4321
        assert result.execution_id == "run-1"

    def test_missing_creation_time_is_unknown(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        inspector = _Inspector([(True, None)])
        assert (
            identify_workspace_owner(
                "C:\\work\\project", identity=identity, inspector=inspector
            ).alive
            is None
        )

    def test_unreadable_process_is_unknown_not_dead(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        inspector = _Inspector([(None, None)])
        assert (
            identify_workspace_owner(
                "C:\\work\\project", identity=identity, inspector=inspector
            ).alive
            is None
        )

    def test_pid_reuse_is_dead(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        inspector = _Inspector([(True, 5000.0)])
        result = identify_workspace_owner(
            "C:\\work\\project", identity=identity, inspector=inspector
        )
        assert result.alive is False
        assert "reused" in result.reason

    def test_process_disappearing_during_the_check_is_unknown(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        inspector = _Inspector([(True, 1000.0), (False, None)])
        result = identify_workspace_owner(
            "C:\\work\\project", identity=identity, inspector=inspector
        )
        assert result.alive is None
        assert "disappeared" in result.reason

    def test_an_identity_without_a_workspace_is_unknown(self):
        from ultron.workers.ownership import ExecutionIdentity

        with pytest.raises(ValueError, match="workspace"):
            ExecutionIdentity.from_mapping(
                {
                    "pid": 4321,
                    "create_time": 1000.0,
                    "execution_id": "run-1",
                }
            )
        result = identify_workspace_owner(
            "C:\\work\\project",
            identity={
                "pid": 4321,
                "create_time": 1000.0,
                "execution_id": "run-1",
            },
            inspector=_Inspector([(True, 1000.0)]),
        )
        assert result.alive is None

    def test_a_missing_expected_workspace_is_unknown(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        result = identify_workspace_owner(
            "",
            identity=identity,
            inspector=_Inspector([(True, 1000.0), (True, 1000.0)]),
        )
        assert result.alive is None
        assert "no workspace" in result.reason

    def test_a_command_line_is_never_read(self, monkeypatch):
        import ultron.workers.ownership as ownership

        class NoCmdline:
            def create_time(self):
                return 1000.0

            @property
            def cmdline(self):
                raise AssertionError("the command line must not be read")

        class FakePsutil:
            class NoSuchProcess(Exception):
                pass

            def Process(self, pid):
                return NoCmdline()

            def pid_exists(self, pid):
                return True

        monkeypatch.setattr(ownership, "psutil", FakePsutil())
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        result = identify_workspace_owner(
            "C:\\work\\project", identity=identity
        )
        assert result.alive is True

    def test_a_stale_foreign_lease_is_swept_before_recovery(self, store):
        worker = _RecoverSeen()
        task = store.create_task(
            title="Stale", description="x", provider="seen"
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.acquire_lease(
            task.id, worker_id="seen", owner_id="old-process", ttl_seconds=60
        )
        store._conn.execute(
            "UPDATE worker_leases SET expires_at = 0 WHERE task_id = ?",
            (task.id,),
        )
        store._conn.commit()
        manager = _manager(store, worker)
        manager.recover()
        assert store.require_task(task.id).status is TaskStatus.FAILED
        assert store.get_lease(task.id) is None
        manager.close(close_store=False)

    def test_a_conflicting_lease_is_unknown(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\project",
        )
        result = identify_workspace_owner(
            "C:\\work\\project",
            identity=identity,
            inspector=_Inspector([(True, 1000.0), (True, 1000.0)]),
            lease_execution_id="run-2",
        )
        assert result.alive is None

    def test_a_different_workspace_is_unknown(self):
        identity = ExecutionIdentity(
            pid=4321,
            create_time=1000.0,
            execution_id="run-1",
            workspace="C:\\work\\other",
        )
        result = identify_workspace_owner(
            "C:\\work\\project",
            identity=identity,
            inspector=_Inspector([(True, 1000.0)]),
        )
        assert result.alive is None

    def test_recovery_does_not_call_the_provider_when_ownership_is_gone(
        self, store
    ):
        worker = _RecoverSeen()
        workspace = str(Path(store.db_path).parent)
        task = store.create_task(
            title="Owned",
            description="x",
            provider="seen",
            project_path=workspace,
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.update_task(
            task.id,
            execution_identity={
                "pid": 4321,
                "create_time": 1000.0,
                "execution_id": "run-1",
                "workspace": workspace,
            },
        )
        manager = _manager(
            store,
            worker,
            inspector=_Inspector([(False, None)]),
        )
        outcome = manager.recover(task.id)
        assert store.require_task(task.id).status is TaskStatus.RECONCILIATION
        assert worker.recoveries == 0
        assert "ownership" in (outcome[0].get("reason") or "")
        manager.close(close_store=False)

    def test_recovery_proceeds_when_the_execution_matches(self, store):
        worker = _RecoverSeen()
        workspace = str(Path(store.db_path).parent)
        task = store.create_task(
            title="Owned",
            description="x",
            provider="seen",
            project_path=workspace,
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.update_task(
            task.id,
            execution_identity={
                "pid": 4321,
                "create_time": 1000.0,
                "execution_id": "run-1",
                "workspace": workspace,
            },
        )
        manager = _manager(
            store,
            worker,
            inspector=_Inspector([(True, 1000.0), (True, 1000.0)]),
        )
        manager.recover(task.id)
        assert worker.recoveries == 1
        assert store.require_task(task.id).status is TaskStatus.FAILED
        manager.close(close_store=False)

    def test_a_task_without_a_workspace_is_unknown(self, store):
        worker = _RecoverSeen()
        task = store.create_task(
            title="No workspace", description="x", provider="seen"
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.update_task(
            task.id,
            execution_identity={
                "pid": 4321,
                "create_time": 1000.0,
                "execution_id": "run-1",
                "workspace": str(Path(store.db_path).parent),
            },
        )
        manager = _manager(
            store,
            worker,
            inspector=_Inspector([(True, 1000.0), (True, 1000.0)]),
        )
        outcome = manager.recover(task.id)
        assert store.require_task(task.id).status is TaskStatus.RECONCILIATION
        assert worker.recoveries == 0
        assert "no workspace" in (outcome[0].get("reason") or "")
        manager.close(close_store=False)

    def test_a_provider_identity_is_recorded_for_recovery(self, store):
        class IdentityWorker(FakeWorker):
            provider_id = "identity"

            def __init__(self):
                super().__init__()
                self.workspace = ""

            def submit(self, task, on_event=None):
                self.workspace = task.project_path
                return super().submit(task, on_event)

            def execution_identity(self, worker_task_id):
                return {
                    "pid": 4321,
                    "create_time": 1000.0,
                    "execution_id": "run-1",
                    "workspace": self.workspace,
                }

        project = str(Path(store.db_path).parent)
        manager = _manager(store, IdentityWorker())
        manager.register_project(project)
        task = manager.create_and_submit(
            title="Identity",
            description="x",
            provider="identity",
            project_path=project,
            metadata={"fake": {"files": FILES}},
        )
        assert _wait(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        stored = store.require_task(task["id"])
        assert stored.execution_identity is not None
        assert stored.execution_identity["execution_id"] == "run-1"
        kinds = [
            event["event_type"] for event in store.list_events(task["id"])
        ]
        assert "execution_identity_recorded" in kinds
        manager.close(close_store=False)


# ---------------------------------------------------------------------------
# D10: terminal idempotency at the storage layer
# ---------------------------------------------------------------------------
class TestTerminalIdempotency:
    def _running(self, store):
        task = store.create_task(title="T", description="x", provider="fake")
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        return task

    def test_the_same_terminal_transition_twice_writes_one_event(self, store):
        task = self._running(store)
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            message="done",
        )
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            message="done again",
        )
        kinds = [
            event["event_type"] for event in store.list_events(task.id)
        ]
        assert kinds == ["completed"]
        assert store.require_task(task.id).status is TaskStatus.COMPLETED

    def test_a_different_terminal_transition_is_refused(self, store):
        task = self._running(store)
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            message="done",
        )
        with pytest.raises(InvalidTransition):
            store.finish_task(
                task.id,
                status=TaskStatus.FAILED,
                event_type="failed",
                message="late",
            )
        assert store.require_task(task.id).status is TaskStatus.COMPLETED
        kinds = [
            event["event_type"] for event in store.list_events(task.id)
        ]
        assert kinds == ["completed"]

    def test_concurrent_terminal_transitions_produce_one_event(self, store):
        task = self._running(store)
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def finish(status):
            try:
                barrier.wait(5.0)
                store.finish_task(
                    task.id,
                    status=status,
                    event_type=status.value,
                    message="done",
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=finish, args=(status,))
            for status in (TaskStatus.COMPLETED, TaskStatus.FAILED)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        terminal = [
            event["event_type"]
            for event in store.list_events(task.id)
            if event["event_type"] in {"completed", "failed"}
        ]
        assert len(terminal) == 1
        assert len(errors) == 1
        assert isinstance(errors[0], InvalidTransition)

    def test_two_stores_cannot_both_finish_one_task(self, tmp_path):
        path = tmp_path / "shared.db"
        first = WorkerStore(path)
        second = WorkerStore(path)
        try:
            task = first.create_task(
                title="T", description="x", provider="fake"
            )
            first.update_task(task.id, status=TaskStatus.ASSIGNED)
            first.update_task(task.id, status=TaskStatus.RUNNING)
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def finish(store_ref, status):
                try:
                    barrier.wait(5.0)
                    store_ref.finish_task(
                        task.id,
                        status=status,
                        event_type=status.value,
                    )
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [
                threading.Thread(
                    target=finish, args=(store_ref, status)
                )
                for store_ref, status in (
                    (first, TaskStatus.COMPLETED),
                    (second, TaskStatus.FAILED),
                )
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)
            events = [
                event["event_type"]
                for event in first.list_events(task.id)
                if event["event_type"] in {"completed", "failed"}
            ]
            assert len(events) == 1
            assert len(errors) == 1
            assert isinstance(errors[0], InvalidTransition)
        finally:
            first.close()
            second.close()

    def test_a_duplicate_terminal_call_does_not_rewrite_the_result(self, store):
        task = self._running(store)
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            result={"summary": "first"},
        )
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            result={"summary": "second"},
            message="again",
        )
        stored = store.require_task(task.id)
        assert stored.result == {"summary": "first"}
        assert stored.status is TaskStatus.COMPLETED

    def test_a_failed_insert_can_be_retried(self, store):
        task = self._running(store)
        original = store._insert_event_locked

        def failing(task_id, event_type, *, message="", data=None):
            raise RuntimeError("simulated failure")

        store._insert_event_locked = failing
        try:
            with pytest.raises(RuntimeError):
                store.finish_task(
                    task.id,
                    status=TaskStatus.COMPLETED,
                    event_type="completed",
                )
        finally:
            store._insert_event_locked = original
        assert store.require_task(task.id).status is TaskStatus.RUNNING
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            message="retry",
        )
        kinds = [
            event["event_type"] for event in store.list_events(task.id)
        ]
        assert kinds == ["completed"]


# ---------------------------------------------------------------------------
# D11: metadata limits and hostile inputs
# ---------------------------------------------------------------------------
class TestMetadata:
    def test_a_string_at_the_documented_limit_is_accepted(self, store):
        manager = _manager(store)
        task = manager.create_task(
            title="limit",
            description="x",
            metadata={"s": "x" * MAX_METADATA_STRING},
        )
        assert task["id"]

    def test_one_character_over_the_string_limit_is_refused(self, store):
        manager = _manager(store)
        with pytest.raises(WorkerError, match="string is longer"):
            manager.create_task(
                title="limit",
                description="x",
                metadata={"s": "x" * (MAX_METADATA_STRING + 1)},
            )

    def test_exactly_the_serialized_limit_is_accepted(self, store):
        manager = _manager(store)
        first = MAX_METADATA_BYTES // 2
        second = MAX_METADATA_BYTES - first - 18
        metadata = {"a": "x" * first, "b": "y" * second}
        assert len(json.dumps(metadata)) == MAX_METADATA_BYTES
        task = manager.create_task(
            title="exact", description="x", metadata=metadata
        )
        assert task["id"]

    def test_one_byte_over_the_serialized_limit_is_refused(self, store):
        manager = _manager(store)
        first = MAX_METADATA_BYTES // 2
        second = MAX_METADATA_BYTES - first - 18
        metadata = {"a": "x" * first, "b": "y" * (second + 1)}
        assert len(json.dumps(metadata)) == MAX_METADATA_BYTES + 1
        with pytest.raises(WorkerError, match="larger than"):
            manager.create_task(
                title="over", description="x", metadata=metadata
            )

    def test_a_hostile_mapping_is_a_controlled_error(self, store):
        class Hostile(dict):
            def items(self):
                raise RuntimeError("boom")

        manager = _manager(store)
        with pytest.raises(WorkerError, match="could not be read"):
            manager.create_task(
                title="hostile", description="x", metadata=Hostile()
            )

    def test_the_http_route_rejects_an_oversized_string(self, store):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from ultron.server.worker_routes import router

        manager = _manager(store)
        app = FastAPI()
        app.include_router(router)
        app.state.worker_manager = manager
        client = TestClient(app, base_url="http://127.0.0.1")
        response = client.post(
            "/v1/ultron/workers/tasks",
            json={
                "title": "long",
                "description": "x",
                "metadata": {"s": "x" * (MAX_METADATA_STRING + 1)},
            },
        )
        assert response.status_code == 400
        assert "string is longer" in response.json()["detail"]

    def test_a_hostile_sequence_is_a_controlled_error(self, store):
        class Hostile(list):
            def __iter__(self):
                raise RuntimeError("boom")

        manager = _manager(store)
        with pytest.raises(WorkerError, match="could not be read"):
            manager.create_task(
                title="hostile", description="x", metadata={"v": Hostile()}
            )


# ---------------------------------------------------------------------------
# X6b: structural verification gates review and recovery
# ---------------------------------------------------------------------------
class TestVerification:
    def test_a_fabricated_summary_does_not_permit_approval(
        self, store, wait_for
    ):
        approvals = ApprovalStore(
            str(Path(store.db_path).parent / "approvals.db")
        )
        manager = _manager(store, FakeWorker(), approvals=approvals)
        task = _submit(
            manager, {"summary": "I definitely finished. Trust me."}
        )
        wait_for(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        status = manager.status(task["id"])
        assert status["result_verified"] is False
        with pytest.raises(WorkerError, match="no verified result"):
            manager.request_review(task["id"])
        assert approvals.list_pending() == []
        manager.close(close_store=False)
        approvals.close()

    def test_a_valid_file_change_permits_review(self, store, wait_for):
        approvals = ApprovalStore(
            str(Path(store.db_path).parent / "approvals.db")
        )
        manager = _manager(store, FakeWorker(), approvals=approvals)
        task = _submit(manager, {"files": FILES})
        wait_for(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        assert manager.status(task["id"])["result_verified"] is True
        review = manager.request_review(task["id"])
        assert review["approval_id"]
        manager.close(close_store=False)
        approvals.close()

    def test_a_valid_non_code_artifact_permits_review(
        self, store, wait_for
    ):
        approvals = ApprovalStore(
            str(Path(store.db_path).parent / "approvals.db")
        )
        manager = _manager(store, FakeWorker(), approvals=approvals)
        task = _submit(
            manager,
            {"summary": "Report written.", "artifacts": [ARTIFACT]},
        )
        wait_for(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        assert manager.status(task["id"])["result_verified"] is True
        assert manager.request_review(task["id"])["approval_id"]
        manager.close(close_store=False)
        approvals.close()

    def test_an_invalid_artifact_does_not_permit_review(
        self, store, wait_for
    ):
        manager = _manager(store, FakeWorker())
        task = _submit(
            manager,
            {
                "summary": "Report written.",
                "artifacts": [{"id": "report.md", "sha256": "nope"}],
            },
        )
        wait_for(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        assert manager.status(task["id"])["result_verified"] is False
        with pytest.raises(WorkerError, match="no verified result"):
            manager.request_review(task["id"])
        manager.close(close_store=False)

    def test_failing_tests_are_not_verified(self, store, wait_for):
        manager = _manager(store, FakeWorker())
        task = _submit(
            manager,
            {
                "files": FILES,
                "tests": [{"command": "pytest", "passed": False}],
            },
        )
        wait_for(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        assert manager.status(task["id"])["result_verified"] is False
        with pytest.raises(WorkerError, match="no verified result"):
            manager.request_review(task["id"])
        manager.close(close_store=False)

    def test_completion_without_a_result_goes_to_reconciliation(
        self, store
    ):
        class Claims(FakeWorker):
            provider_id = "claims-noresult"

            def result(self, worker_task_id):
                from ultron.workers import ResultNotReady

                raise ResultNotReady("no result")

        manager = _manager(store, Claims())
        task = _submit(manager, provider="claims-noresult")
        assert _wait(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.RECONCILIATION
        )
        assert store.require_task(task["id"]).result is None
        manager.close(close_store=False)

    def test_verification_survives_a_restart_before_review(
        self, store, wait_for
    ):
        manager = _manager(store, FakeWorker())
        task = _submit(manager, {"files": FILES})
        wait_for(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        manager.close(close_store=False)
        reopened = WorkerStore(store.db_path)
        approvals = ApprovalStore(
            str(Path(store.db_path).parent / "restart-approvals.db")
        )
        try:
            restarted = _manager(
                reopened, FakeWorker(), approvals=approvals
            )
            stored = reopened.require_task(task["id"])
            assert stored.result["verification"]["verified"] is True
            review = restarted.request_review(task["id"])
            assert review["approval_id"]
            restarted.close(close_store=False)
        finally:
            approvals.close()
            reopened.close()

    def test_review_after_a_restart_recomputes_missing_verification(self, store):
        task = store.create_task(
            title="Legacy", description="x", provider="fake"
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)
        store.finish_task(
            task.id,
            status=TaskStatus.COMPLETED,
            event_type="completed",
            result={"summary": "done", "files_changed": FILES},
        )
        store.mark_result_retrieved(task.id)
        reopened = WorkerStore(store.db_path)
        approvals = ApprovalStore(
            str(Path(store.db_path).parent / "legacy-approvals.db")
        )
        try:
            manager = _manager(reopened, FakeWorker(), approvals=approvals)
            review = manager.request_review(task.id)
            assert review["approval_id"]
            stored = reopened.require_task(task.id)
            assert stored.result["verification"]["verified"] is True
            assert stored.result_retrieved_at is not None
            manager.close(close_store=False)
        finally:
            approvals.close()
            reopened.close()

    def test_an_invalid_diff_is_not_verified(self, store, wait_for):
        manager = _manager(store, FakeWorker())
        task = _submit(manager, {"diff": "this is not a unified diff"})
        wait_for(
            lambda: store.require_task(task["id"]).status
            is TaskStatus.COMPLETED
        )
        assert manager.status(task["id"])["result_verified"] is False
        with pytest.raises(WorkerError, match="no verified result"):
            manager.request_review(task["id"])
        manager.close(close_store=False)

    def test_resolving_to_completed_needs_verification(self, store):
        task = store.create_task(title="U", description="x", provider="fake")
        store.update_task(task.id, status=TaskStatus.RECONCILIATION)
        store.update_task(task.id, result={"summary": "trust me"})
        manager = _manager(store)
        with pytest.raises(WorkerError, match="verified result"):
            manager.resolve_reconciliation(
                task.id, status="completed", reason="looks fine"
            )
        assert store.require_task(task.id).status is TaskStatus.RECONCILIATION
        manager.close(close_store=False)

    def test_recovery_with_specific_ownership_and_valid_result_completes(
        self, store
    ):
        task = store.create_task(
            title="Recoverable", description="x", provider="fake"
        )
        store.update_task(task.id, status=TaskStatus.ASSIGNED)
        store.update_task(task.id, status=TaskStatus.RUNNING)

        class Done(FakeWorker):
            provider_id = "fake"

            def recover(self, worker_task_id, context):
                return WorkerStatus(
                    state=TaskStatus.COMPLETED,
                    worker_task_id="done-1",
                    message="done",
                )

            def result(self, worker_task_id):
                return WorkerResult(
                    summary="done",
                    files_changed=[FileChange(path="x.py")],
                )

        manager = _manager(store, Done())
        manager.recover(task.id)
        stored = store.require_task(task.id)
        assert stored.status is TaskStatus.COMPLETED
        assert stored.result["verification"]["verified"] is True
        manager.close(close_store=False)
