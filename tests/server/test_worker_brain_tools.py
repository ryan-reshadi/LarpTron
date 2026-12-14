"""Delegation tools pass through the tool policy and reach the manager."""

from __future__ import annotations

import json
import threading

import pytest

from ultron.server import ultron_brain, ultron_policy
from ultron.workers import (
    FakeWorker,
    TaskStatus,
    WorkerManager,
    WorkerRegistry,
    WorkerStore,
    set_worker_manager,
)

TOOL_NAMES = {
    "delegate_coding_task",
    "get_agent_status",
    "get_agent_result",
    "cancel_agent_task",
}


@pytest.fixture
def workers_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "workers")
    database = WorkerStore(tmp_path / "workers.db")
    registry = WorkerRegistry()
    registry.register(FakeWorker())
    manager = WorkerManager(database, registry, auto_recover=False)
    set_worker_manager(manager)
    try:
        yield manager
    finally:
        set_worker_manager(None)
        manager.close()


@pytest.fixture
def workers_disabled(monkeypatch):
    monkeypatch.delenv("ULTRON_TOOLS_ALLOWED", raising=False)
    monkeypatch.delenv("ULTRON_PRIVACY", raising=False)


def test_delegation_is_off_by_default(workers_disabled):
    names = {tool["function"]["name"] for tool in ultron_brain._tools()}
    assert not (TOOL_NAMES & names)
    assert ultron_policy.allowed("delegate_coding_task") is False
    out = ultron_brain._run_tool_raw(
        "t",
        "delegate_coding_task",
        {"title": "x", "description": "y"},
        "delegate this",
    )
    assert out.startswith("The tool delegate_coding_task is turned off")


def test_open_privacy_level_still_does_not_enable_delegation(monkeypatch):
    monkeypatch.delenv("ULTRON_TOOLS_ALLOWED", raising=False)
    monkeypatch.setenv("ULTRON_PRIVACY", "open")
    names = {tool["function"]["name"] for tool in ultron_brain._tools()}
    assert not (TOOL_NAMES & names)
    assert ultron_policy.allowed("delegate_coding_task") is False


def test_enabling_workers_adds_the_tools(workers_enabled):
    names = {tool["function"]["name"] for tool in ultron_brain._tools()}
    assert TOOL_NAMES <= names
    assert ultron_policy.allowed_groups() & {"workers"}


def test_delegate_status_result_and_cancel(workers_enabled):
    workers_enabled.registry.get("fake").gate = threading.Event()
    raw = ultron_brain._run_tool_raw(
        "t",
        "delegate_coding_task",
        {
            "title": "Fix the parser",
            "description": "Handle empty input.",
            "provider": "fake",
        },
        "ask the worker to fix the parser",
    )
    payload = json.loads(raw)
    task_id = payload["task_id"]
    assert payload["status"] in {"assigned", "running", "completed"}

    status_raw = ultron_brain._run_tool_raw(
        "t", "get_agent_status", {"task_id": task_id}, "how is it going"
    )
    status = json.loads(status_raw)
    assert status["task_id"] == task_id

    cancel_raw = ultron_brain._run_tool_raw(
        "t", "cancel_agent_task", {"task_id": task_id}, "cancel it"
    )
    cancelled = json.loads(cancel_raw)
    assert cancelled["status"] == TaskStatus.CANCELLED.value


def test_status_tool_never_calls_a_model(workers_enabled, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("status must not invoke inference")

    monkeypatch.setattr(ultron_brain, "_chat", boom)
    monkeypatch.setattr(ultron_brain, "_chat_stream", boom)
    raw = ultron_brain._run_tool_raw(
        "t",
        "delegate_coding_task",
        {"title": "Status only", "description": "No model."},
        "delegate",
    )
    task_id = json.loads(raw)["task_id"]
    status = json.loads(
        ultron_brain._run_tool_raw(
            "t", "get_agent_status", {"task_id": task_id}, "status"
        )
    )
    assert status["status"] in {"assigned", "running", "completed"}


def test_result_tool_is_clear_before_completion(workers_enabled):
    raw = ultron_brain._run_tool_raw(
        "t",
        "delegate_coding_task",
        {"title": "Slow", "description": "Wait."},
        "delegate",
    )
    task_id = json.loads(raw)["task_id"]
    out = ultron_brain._run_tool_raw(
        "t", "get_agent_result", {"task_id": task_id}, "result"
    )
    assert out.startswith("Result not ready") or out.startswith("{")
