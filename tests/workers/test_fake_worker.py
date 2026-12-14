"""The fake worker must be deterministic, useful and side-effect free."""

from __future__ import annotations

import threading

import pytest

from ultron.workers import FakeWorker, TaskNotFound, TaskSpec, TaskStatus
from ultron.workers.base import ResultNotReady


def _spec(metadata=None, task_id="task-fake"):
    return TaskSpec(
        id=task_id,
        title="Fake task",
        description="Do the fake work.",
        metadata=metadata or {},
    )


def _wait(predicate, timeout=5.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_success_emits_progress_and_a_structured_result():
    worker = FakeWorker()
    events = []
    worker_task_id = worker.submit(
        _spec(
            {
                "fake": {
                    "steps": [25, 60, 100],
                    "step_delay": 0.01,
                    "summary": "Added the test.",
                    "files": [
                        {"path": "tests/test_x.py", "additions": 12}
                    ],
                    "tests": [
                        {
                            "command": "pytest tests/test_x.py",
                            "passed": True,
                            "summary": "1 passed",
                        }
                    ],
                }
            }
        ),
        events.append,
    )
    assert _wait(
        lambda: worker.status(worker_task_id).state is TaskStatus.COMPLETED
    )
    result = worker.result(worker_task_id)
    assert result.summary == "Added the test."
    assert result.files_changed[0].path == "tests/test_x.py"
    assert result.tests[0].passed is True
    assert result.diff and "synthetic change" in result.diff
    kinds = [event.kind for event in events]
    assert "progress" in kinds and kinds[-1] == "completed"
    worker.close()


def test_failure_keeps_the_error_and_result():
    worker = FakeWorker()
    worker_task_id = worker.submit(
        _spec({"fake": {"outcome": "failure", "error": "tests failed"}})
    )
    assert _wait(
        lambda: worker.status(worker_task_id).state is TaskStatus.FAILED
    )
    result = worker.result(worker_task_id)
    assert result.error == "tests failed"
    worker.close()


def test_interrupted_job_is_not_successful():
    worker = FakeWorker()
    worker_task_id = worker.submit(
        _spec({"fake": {"outcome": "interrupt", "steps": [10, 50, 100]}})
    )
    assert _wait(
        lambda: worker.status(worker_task_id).state is TaskStatus.INTERRUPTED
    )
    with pytest.raises(ResultNotReady):
        worker.result(worker_task_id)
    worker.close()


def test_gate_makes_running_observable_and_cancel_stops_it():
    gate = threading.Event()
    worker = FakeWorker(gate=gate)
    worker_task_id = worker.submit(_spec())
    assert _wait(
        lambda: worker.status(worker_task_id).state is TaskStatus.RUNNING
    )
    assert worker.cancel(worker_task_id) is True
    assert _wait(
        lambda: worker.status(worker_task_id).state is not TaskStatus.RUNNING
    )
    assert worker.status(worker_task_id).state is TaskStatus.CANCELLED
    gate.set()
    worker.close()


def test_recover_reports_a_job_this_worker_still_holds():
    worker = FakeWorker()
    worker_task_id = worker.submit(_spec())
    assert _wait(
        lambda: worker.status(worker_task_id).state is TaskStatus.COMPLETED
    )
    status = worker.recover(worker_task_id, {"task_id": "task-recovered"})
    assert status is not None
    assert status.state is TaskStatus.COMPLETED
    assert worker.result(worker_task_id).summary
    worker.close()


def test_recover_returns_none_after_a_restart():
    worker = FakeWorker()
    context = {
        "task_id": "task-recovered",
        "title": "Old task",
        "metadata": {
            "fake": {"outcome": "success", "summary": "Recovered work."}
        },
    }
    # The fake worker keeps no durable state, so a restart cannot prove
    # anything. A configured outcome is not evidence.
    assert worker.recover(None, context) is None
    worker.close()


def test_recover_returns_none_for_unknown_outcome():
    worker = FakeWorker()
    assert worker.recover("fake-x", {"metadata": {"fake": {"outcome": "?"}}}) is None
    worker.close()


def test_unknown_task_id_raises():
    worker = FakeWorker()
    with pytest.raises(TaskNotFound):
        worker.status("fake-missing")
    assert worker.cancel("fake-missing") is False
    worker.close()


def test_fake_worker_cannot_touch_files_or_run_commands(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("fake worker must not run commands")

    import os
    import subprocess

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)

    worker = FakeWorker()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spec = TaskSpec(
        id="task-safe",
        title="Safe",
        description="Must not write.",
        project_path=str(workspace),
        metadata={"fake": {"files": [{"path": "app.py"}]}},
    )
    worker_task_id = worker.submit(spec)
    assert _wait(
        lambda: worker.status(worker_task_id).state is TaskStatus.COMPLETED
    )
    assert list(workspace.iterdir()) == []
    worker.close()
