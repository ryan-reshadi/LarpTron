"""Provider-independent worker management for OpenUltron.

Two providers are registered: the deterministic ``fake`` worker and the
plan-driven ``local`` protocol worker. Real Freebuff execution stays disabled
in this stage; see ``docs`` and the Stage D report for the reason.
"""

from __future__ import annotations

import os
import threading

from ultron.workers.base import (
    DelegationDisabled,
    FileChange,
    InvalidTransition,
    ResultNotReady,
    ReviewStatus,
    TaskNotFound,
    TaskSpec,
    TaskStatus,
    TaskWorker,
    TestReport,
    UnknownProvider,
    WorkerBusy,
    WorkerError,
    WorkerEvent,
    WorkerResult,
    WorkerShuttingDown,
    WorkerStatus,
    WorkerUnavailable,
)
from ultron.workers.channel import ProtocolClient
from ultron.workers.fake import FakeWorker
from ultron.workers.local import LocalProtocolWorker
from ultron.workers.manager import WorkerManager
from ultron.workers.ownership import (
    ExecutionIdentity,
    OwnerIdentity,
    ProcessInspector,
    PsutilInspector,
    identify_workspace_owner,
)
from ultron.workers.projects import (
    InvalidProjectPath,
    ProjectRegistry,
    UnregisteredProject,
)
from ultron.workers.protocol import (
    CorrelationError,
    Envelope,
    MalformedMessage,
    MessageTooLarge,
    MessageType,
    ProtocolError,
    RoundLimitExceeded,
    UnknownMessageType,
    UnsupportedVersion,
    WorkerProtocol,
    parse_message,
)
from ultron.workers.registry import WorkerRegistry
from ultron.workers.store import TaskRecord, WorkerStore
from ultron.workers.verification import Verification, verify_result

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_MANAGER: WorkerManager | None = None


def build_registry() -> WorkerRegistry:
    """The providers enabled in this stage. Add future providers here.

    ``fake`` is the deterministic test double. ``local`` is the production
    protocol provider: real broker calls, no model, no external account.
    """
    registry = WorkerRegistry()
    registry.register(FakeWorker())
    registry.register(LocalProtocolWorker())
    return registry


def build_manager(
    *,
    store: WorkerStore | None = None,
    registry: WorkerRegistry | None = None,
    max_concurrent: int | None = None,
    auto_recover: bool = True,
) -> WorkerManager:
    if max_concurrent is None:
        try:
            max_concurrent = int(os.environ.get("ULTRON_WORKER_MAX_CONCURRENT", "1"))
        except ValueError:
            max_concurrent = 1
    return WorkerManager(
        store or WorkerStore(),
        registry or build_registry(),
        max_concurrent=max(1, max_concurrent),
        auto_recover=auto_recover,
    )


def get_worker_manager() -> WorkerManager:
    """Process-wide manager used by the API routes."""
    global _DEFAULT_MANAGER
    with _DEFAULT_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = build_manager()
        return _DEFAULT_MANAGER


def set_worker_manager(manager: WorkerManager | None) -> None:
    global _DEFAULT_MANAGER
    with _DEFAULT_LOCK:
        _DEFAULT_MANAGER = manager


def reset_worker_manager() -> None:
    """Test/shutdown helper: close and forget the process manager."""
    global _DEFAULT_MANAGER
    with _DEFAULT_LOCK:
        manager = _DEFAULT_MANAGER
        _DEFAULT_MANAGER = None
    if manager is not None:
        manager.close()


__all__ = [
    "CorrelationError",
    "DelegationDisabled",
    "Envelope",
    "ExecutionIdentity",
    "FileChange",
    "FakeWorker",
    "InvalidProjectPath",
    "InvalidTransition",
    "LocalProtocolWorker",
    "MalformedMessage",
    "MessageTooLarge",
    "MessageType",
    "OwnerIdentity",
    "ProcessInspector",
    "ProjectRegistry",
    "ProtocolClient",
    "ProtocolError",
    "PsutilInspector",
    "ResultNotReady",
    "ReviewStatus",
    "RoundLimitExceeded",
    "TaskNotFound",
    "TaskRecord",
    "TaskSpec",
    "TaskStatus",
    "TaskWorker",
    "TestReport",
    "UnknownMessageType",
    "UnknownProvider",
    "UnregisteredProject",
    "UnsupportedVersion",
    "Verification",
    "WorkerBusy",
    "WorkerError",
    "WorkerEvent",
    "WorkerManager",
    "WorkerProtocol",
    "WorkerRegistry",
    "WorkerResult",
    "WorkerShuttingDown",
    "WorkerStatus",
    "WorkerStore",
    "WorkerUnavailable",
    "build_manager",
    "build_registry",
    "get_worker_manager",
    "identify_workspace_owner",
    "parse_message",
    "reset_worker_manager",
    "set_worker_manager",
    "verify_result",
]
