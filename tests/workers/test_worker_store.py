"""Persistence, event history and lease tests for WorkerStore."""

from __future__ import annotations

import pytest

from ultron.workers.base import InvalidTransition, ReviewStatus, TaskStatus
from ultron.workers.store import WorkerStore


def _task(store, **overrides):
    values = {
        "title": "Add a parser test",
        "description": "Cover the empty input case.",
        "provider": "fake",
    }
    values.update(overrides)
    return store.create_task(**values)


def test_create_and_read_task(store):
    task = _task(store, priority=7, metadata={"source": "test"})
    assert task.id.startswith("task-")
    assert task.status is TaskStatus.PENDING
    assert task.review_status is ReviewStatus.REVIEW_REQUIRED
    assert task.priority == 7
    assert store.get_task(task.id).metadata == {"source": "test"}
    assert store.get_task("missing") is None
    assert store.list_tasks()[0].id == task.id


def test_status_transitions_are_enforced(store):
    task = _task(store)
    with pytest.raises(InvalidTransition):
        store.update_task(task.id, status=TaskStatus.RUNNING)
    updated = store.update_task(task.id, status=TaskStatus.ASSIGNED)
    assert updated.status is TaskStatus.ASSIGNED
    store.update_task(task.id, status=TaskStatus.RUNNING)
    store.update_task(task.id, status=TaskStatus.CANCELLING)
    store.update_task(task.id, status=TaskStatus.CANCELLED)
    with pytest.raises(InvalidTransition):
        store.update_task(task.id, status=TaskStatus.COMPLETED)


def test_reconciliation_can_resolve(store):
    task = _task(store)
    store.update_task(task.id, status=TaskStatus.RECONCILIATION)
    done = store.update_task(task.id, status=TaskStatus.COMPLETED)
    assert done.status is TaskStatus.COMPLETED


def test_unknown_update_field_is_rejected(store):
    task = _task(store)
    with pytest.raises(ValueError):
        store.update_task(task.id, status=TaskStatus.ASSIGNED, password="x")


def test_event_history_is_append_only_and_ordered(store):
    task = _task(store)
    first = store.append_event(task.id, "task_created", message="created")
    second = store.append_event(
        task.id, "progress", message="half", data={"progress": 50}
    )
    assert second > first
    events = store.list_events(task.id)
    assert [e["event_type"] for e in events] == ["task_created", "progress"]
    assert events[1]["data"] == {"progress": 50}
    assert store.list_events(task.id, after_id=first) == events[1:]
    # A status change never rewrites history.
    store.update_task(task.id, status=TaskStatus.ASSIGNED)
    assert len(store.list_events(task.id)) == 2


def test_events_are_scoped_to_their_task(store):
    one = _task(store)
    two = _task(store, title="Other task")
    store.append_event(one.id, "one")
    store.append_event(two.id, "two")
    assert [e["event_type"] for e in store.list_events(one.id)] == ["one"]
    assert [e["event_type"] for e in store.list_events(two.id)] == ["two"]


def test_lease_is_exclusive_and_expires():
    now = [1000.0]
    store = WorkerStore(":memory:", clock=lambda: now[0])
    task = _task(store)
    lease = store.acquire_lease(
        task.id, worker_id="fake", owner_id="owner-a", ttl_seconds=10
    )
    assert lease is not None
    assert store.acquire_lease(
        task.id, worker_id="fake", owner_id="owner-b", ttl_seconds=10
    ) is None
    assert store.heartbeat_lease(
        task.id, owner_id="owner-b", ttl_seconds=10
    ) is False
    assert store.heartbeat_lease(
        task.id, owner_id="owner-a", ttl_seconds=10
    ) is True
    now[0] += 11
    taken = store.acquire_lease(
        task.id, worker_id="fake", owner_id="owner-b", ttl_seconds=10
    )
    assert taken is not None and taken.owner_id == "owner-b"
    store.close()


def test_release_requires_the_owner():
    store = WorkerStore(":memory:")
    task = _task(store)
    store.acquire_lease(
        task.id, worker_id="fake", owner_id="owner-a", ttl_seconds=30
    )
    assert store.release_lease(task.id, owner_id="owner-b") is False
    assert store.get_lease(task.id) is not None
    assert store.release_lease(task.id, owner_id="owner-a") is True
    assert store.get_lease(task.id) is None
    store.close()


def test_sweep_only_removes_expired_leases():
    now = [500.0]
    store = WorkerStore(":memory:", clock=lambda: now[0])
    one = _task(store)
    two = _task(store, title="Second")
    store.acquire_lease(one.id, worker_id="fake", owner_id="a", ttl_seconds=5)
    store.acquire_lease(two.id, worker_id="fake", owner_id="a", ttl_seconds=50)
    now[0] += 10
    assert store.sweep_expired_leases() == 1
    assert store.get_lease(one.id) is None
    assert store.get_lease(two.id) is not None
    store.close()


def test_database_survives_reopen(tmp_path):
    path = tmp_path / "workers.db"
    first = WorkerStore(path)
    task = _task(first, metadata={"fake": {"outcome": "failure"}})
    first.update_task(
        task.id,
        status=TaskStatus.ASSIGNED,
        result={"summary": "kept"},
        metadata={"fake": {"outcome": "failure"}},
    )
    first.close()

    second = WorkerStore(path)
    restored = second.require_task(task.id)
    assert restored.status is TaskStatus.ASSIGNED
    assert restored.result == {"summary": "kept"}
    assert restored.metadata == {"fake": {"outcome": "failure"}}
    second.close()


def test_recovery_candidates_exclude_terminal_tasks(store):
    pending = _task(store)
    done = _task(store, title="Done")
    store.update_task(done.id, status=TaskStatus.ASSIGNED)
    store.update_task(done.id, status=TaskStatus.RUNNING)
    store.update_task(done.id, status=TaskStatus.COMPLETED)
    candidates = {task.id for task in store.recovery_candidates()}
    assert candidates == {pending.id}


def test_review_status_is_independent_of_execution(store):
    task = _task(store)
    store.update_task(task.id, status=TaskStatus.ASSIGNED)
    store.update_task(task.id, status=TaskStatus.RUNNING)
    completed = store.update_task(task.id, status=TaskStatus.COMPLETED)
    assert completed.status is TaskStatus.COMPLETED
    assert completed.review_status is ReviewStatus.REVIEW_REQUIRED
    approved = store.update_task(
        task.id, review_status=ReviewStatus.APPROVED
    )
    assert approved.status is TaskStatus.COMPLETED
