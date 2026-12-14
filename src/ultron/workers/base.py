"""Provider-independent worker interface and shared task types.

OpenUltron is the manager; an external coding agent is a worker. This module
holds only what every provider shares: the task/result/event shapes, the
execution state machine and the ``TaskWorker`` interface. Provider details
(ConPTY, conversation ids, CLI paths) stay inside the adapter.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, ClassVar, Mapping


class TaskStatus(str, Enum):
    """Execution status. Acceptance is tracked separately."""

    PENDING = "pending"
    ASSIGNED = "assigned"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    # The manager could not establish the real state. Never guessed.
    RECONCILIATION = "reconciliation"


class ReviewStatus(str, Enum):
    """Acceptance status, logically separate from execution."""

    NOT_REQUIRED = "not_required"
    REVIEW_REQUIRED = "review_required"
    APPROVED = "approved"
    REJECTED = "rejected"
    INTEGRATED = "integrated"


TERMINAL_STATUSES = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.INTERRUPTED,
    }
)

ACTIVE_STATUSES = frozenset(
    {TaskStatus.ASSIGNED, TaskStatus.RUNNING, TaskStatus.CANCELLING}
)

# Only these moves are legal. A duplicate submit (PENDING -> ASSIGNED twice),
# a completed task going back to running, or a cancel becoming a completion
# is rejected instead of silently overwritten.
ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset(
        {
            TaskStatus.ASSIGNED,
            TaskStatus.CANCELLED,
            TaskStatus.FAILED,
            TaskStatus.RECONCILIATION,
        }
    ),
    TaskStatus.ASSIGNED: frozenset(
        {
            TaskStatus.RUNNING,
            TaskStatus.CANCELLING,
            TaskStatus.CANCELLED,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.RECONCILIATION,
        }
    ),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.CANCELLING,
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.RECONCILIATION,
        }
    ),
    TaskStatus.CANCELLING: frozenset(
        {
            TaskStatus.CANCELLED,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.RECONCILIATION,
        }
    ),
    # Reconciliation is the only non-terminal state that can resolve to an
    # outcome, and only after evidence is collected.
    TaskStatus.RECONCILIATION: frozenset(
        {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.INTERRUPTED,
        }
    ),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
    TaskStatus.INTERRUPTED: frozenset(),
}


class WorkerError(RuntimeError):
    """Base class for worker failures with a message meant for the user."""


class UnknownProvider(WorkerError):
    """No worker is registered under this provider identifier."""


class DuplicateProvider(WorkerError):
    """A provider with this identifier is already registered."""


class WorkerUnavailable(WorkerError):
    """The provider exists but is disabled or cannot run right now."""


class WorkerBusy(WorkerError):
    """Another task owns the provider's execution slot."""


class WorkerShuttingDown(WorkerError):
    """The manager is shutting down and cannot accept new work."""


class TaskNotFound(WorkerError):
    """No task with this id."""


class InvalidTransition(WorkerError):
    """The requested status change is not legal for this task."""


class ResultNotReady(WorkerError):
    """The task has not produced a retrievable result yet."""


class ProviderDisabled(WorkerUnavailable):
    """The provider is administratively disabled."""


class DelegationDisabled(WorkerError):
    """Worker delegation is switched off by the tool policy."""


class WorkerTimeout(WorkerError):
    """The provider did not finish inside the task deadline."""


def can_transition(current: TaskStatus, target: TaskStatus) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


def ensure_transition(current: TaskStatus, target: TaskStatus) -> None:
    if not can_transition(current, target):
        raise InvalidTransition(
            f"cannot change task status from {current.value} to {target.value}"
        )


@dataclass(frozen=True)
class TaskSpec:
    """What a provider receives. No manager-only fields leak in."""

    id: str
    title: str
    description: str
    project_path: str = ""
    priority: int = 0
    metadata: Mapping[str, Any] = field(default_factory=dict)
    timeout_seconds: float | None = None


@dataclass
class WorkerEvent:
    """A provider progress event. ``kind`` is a task status or ``progress``."""

    kind: str
    message: str = ""
    progress: float | None = None
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "progress": self.progress,
            "data": dict(self.data),
            "timestamp": self.timestamp,
        }


EventSink = Callable[[WorkerEvent], None]


@dataclass
class WorkerStatus:
    """A provider's view of one worker-side task."""

    state: TaskStatus
    worker_task_id: str | None = None
    progress: float | None = None
    message: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "worker_task_id": self.worker_task_id,
            "progress": self.progress,
            "message": self.message,
            "metadata": dict(self.metadata),
            "updated_at": self.updated_at,
        }


@dataclass
class FileChange:
    path: str
    change_type: str = "modified"  # added | modified | removed
    additions: int = 0
    deletions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "change_type": self.change_type,
            "additions": self.additions,
            "deletions": self.deletions,
        }


@dataclass
class TestReport:
    command: str
    passed: bool | None = None
    summary: str = ""
    output: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "passed": self.passed,
            "summary": self.summary,
            "output": self.output,
        }


@dataclass
class WorkerResult:
    """Structured outcome. A completion is not an acceptance."""

    summary: str = ""
    files_changed: list[FileChange] = field(default_factory=list)
    diff: str | None = None
    tests: list[TestReport] = field(default_factory=list)
    # Content-addressed deliverables for non-code work (research reports,
    # generated documents). Each entry needs an id or path and a sha256.
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    retrieved_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "files_changed": [change.to_dict() for change in self.files_changed],
            "diff": self.diff,
            "tests": [report.to_dict() for report in self.tests],
            "artifacts": [dict(item) for item in self.artifacts],
            "warnings": list(self.warnings),
            "error": self.error,
            "metadata": dict(self.metadata),
            "retrieved_at": self.retrieved_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "WorkerResult":
        if not data:
            return cls()
        changes = []
        for item in data.get("files_changed") or []:
            if not isinstance(item, Mapping) or not item.get("path"):
                continue
            changes.append(
                FileChange(
                    path=str(item["path"]),
                    change_type=str(item.get("change_type") or "modified"),
                    additions=int(item.get("additions") or 0),
                    deletions=int(item.get("deletions") or 0),
                )
            )
        tests = []
        for item in data.get("tests") or []:
            if not isinstance(item, Mapping):
                continue
            tests.append(
                TestReport(
                    command=str(item.get("command") or ""),
                    passed=item.get("passed"),
                    summary=str(item.get("summary") or ""),
                    output=str(item.get("output") or ""),
                )
            )
        artifacts = [
            dict(item)
            for item in data.get("artifacts") or []
            if isinstance(item, Mapping)
        ]
        return cls(
            summary=str(data.get("summary") or ""),
            files_changed=changes,
            diff=data.get("diff"),
            tests=tests,
            artifacts=artifacts,
            warnings=[str(w) for w in data.get("warnings") or []],
            error=data.get("error"),
            metadata=dict(data.get("metadata") or {}),
            retrieved_at=data.get("retrieved_at"),
        )


class TaskWorker(ABC):
    """The only surface a provider must implement.

    Implementations must not raise provider-specific exception types through
    this interface; wrap them in :class:`WorkerError`.
    """

    provider_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""

    @abstractmethod
    def available(self) -> bool:
        """True when this provider can accept a task right now."""

    @abstractmethod
    def submit(self, task: TaskSpec, on_event: EventSink | None = None) -> str:
        """Start ``task``; return the provider-side task id.

        ``on_event`` is called from whatever thread the provider uses. It must
        not block for long and must tolerate a closed manager.
        """

    @abstractmethod
    def status(self, worker_task_id: str) -> WorkerStatus:
        """Current provider-side state. Must not start or restart work."""

    @abstractmethod
    def result(self, worker_task_id: str) -> WorkerResult:
        """Final outcome. Raises :class:`ResultNotReady` before completion."""

    def changes(self, worker_task_id: str) -> list[FileChange]:
        """Files the provider reports as changed (synthetic for the fake)."""
        return self.result(worker_task_id).files_changed

    @abstractmethod
    def cancel(self, worker_task_id: str) -> bool:
        """Ask the provider to stop. True when it stopped or was already done."""

    def recover(
        self, worker_task_id: str | None, context: Mapping[str, Any]
    ) -> WorkerStatus | None:
        """Re-establish state after a manager restart.

        Return ``None`` when the provider cannot prove the state; the manager
        then marks the task for reconciliation. Implementations must never
        resubmit work here.
        """
        return None

    def bind_protocol(self, task_id: str, channel: Any) -> None:
        """Receive the live protocol channel for a task before ``submit``.

        The manager calls this on the execution thread. An adapter that needs
        information or external actions sends structured requests through the
        channel. Providers that do not use the protocol may ignore it. The
        channel is valid until ``unbind_protocol`` is called.
        """

    def unbind_protocol(self, task_id: str) -> None:
        """Drop the task's protocol channel after ``submit`` returns."""

    def execution_identity(self, worker_task_id: str) -> Mapping[str, Any] | None:
        """The local execution that runs a worker-side task, if any.

        A local process adapter returns its PID, process creation time, a
        unique execution id and the workspace. The manager persists that
        identity and checks it before trusting recovery. A remote provider
        that owns execution state server-side may return ``None`` and must
        prove state through :meth:`recover` instead. A workspace or command
        line alone is never used.
        """
        return None

    def close(self) -> None:
        """Release provider resources. Must be idempotent."""


__all__ = [
    "ACTIVE_STATUSES",
    "ALLOWED_TRANSITIONS",
    "DelegationDisabled",
    "DuplicateProvider",
    "EventSink",
    "FileChange",
    "InvalidTransition",
    "ProviderDisabled",
    "ResultNotReady",
    "ReviewStatus",
    "TERMINAL_STATUSES",
    "TaskNotFound",
    "TaskSpec",
    "TaskStatus",
    "TaskWorker",
    "TestReport",
    "UnknownProvider",
    "WorkerBusy",
    "WorkerError",
    "WorkerEvent",
    "WorkerResult",
    "WorkerStatus",
    "WorkerTimeout",
    "WorkerUnavailable",
    "can_transition",
    "ensure_transition",
]
