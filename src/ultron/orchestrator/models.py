"""Durable domain model and lifecycle rules for the OpenUltron orchestrator.

OpenUltron is the source of truth for conversations, messages, tasks,
missions, role sessions, workspaces, change proposals and audit events.
This module holds the plain data shapes and the *deterministic* transition
tables. Models never decide policy and never write to storage.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class OrchestratorError(RuntimeError):
    """Base class for orchestrator failures with a user-facing message."""


class NotFound(OrchestratorError):
    """A requested record does not exist."""


class InvalidState(OrchestratorError):
    """The requested state change is not legal for this record."""


class StaleVersion(OrchestratorError):
    """The caller worked from an older version than the stored one."""


class InvalidProposal(OrchestratorError):
    """A supervisor proposal does not match the strict schema."""


class PolicyViolation(OrchestratorError):
    """A permission, cost or safety rule refused the operation."""


def new_id(prefix: str) -> str:
    """A stable, collision-resistant identifier such as ``task-1a2b3c4d5e6f``."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class MessageState(str, Enum):
    RECEIVED = "received"
    NORMALIZED = "normalized"
    ROUTED_DETERMINISTIC = "routed_deterministic"
    ROUTED_REMOTE = "routed_remote"
    NEEDS_CLARIFICATION = "needs_clarification"
    INTERPRETATION_PENDING = "interpretation_pending"
    INTERPRETED = "interpreted"
    VALIDATED = "validated"
    APPLIED = "applied"
    COMPLETED = "completed"
    FAILED = "failed"


MESSAGE_TRANSITIONS: dict[MessageState, frozenset[MessageState]] = {
    MessageState.RECEIVED: frozenset({MessageState.NORMALIZED, MessageState.FAILED}),
    MessageState.NORMALIZED: frozenset(
        {
            MessageState.ROUTED_DETERMINISTIC,
            MessageState.ROUTED_REMOTE,
            MessageState.NEEDS_CLARIFICATION,
            MessageState.FAILED,
        }
    ),
    MessageState.ROUTED_DETERMINISTIC: frozenset(
        {MessageState.COMPLETED, MessageState.FAILED}
    ),
    MessageState.ROUTED_REMOTE: frozenset(
        {MessageState.INTERPRETATION_PENDING, MessageState.FAILED}
    ),
    MessageState.NEEDS_CLARIFICATION: frozenset(
        {MessageState.COMPLETED, MessageState.FAILED}
    ),
    MessageState.INTERPRETATION_PENDING: frozenset(
        {
            MessageState.INTERPRETED,
            MessageState.COMPLETED,
            MessageState.NEEDS_CLARIFICATION,
            MessageState.FAILED,
        }
    ),
    MessageState.INTERPRETED: frozenset({MessageState.VALIDATED, MessageState.FAILED}),
    MessageState.VALIDATED: frozenset({MessageState.APPLIED, MessageState.FAILED}),
    MessageState.APPLIED: frozenset({MessageState.COMPLETED, MessageState.FAILED}),
    MessageState.COMPLETED: frozenset(),
    MessageState.FAILED: frozenset(),
}


def message_can_move(current: MessageState, target: MessageState) -> bool:
    return target in MESSAGE_TRANSITIONS.get(current, frozenset())


def ensure_message_move(current: MessageState, target: MessageState) -> None:
    if not message_can_move(current, target):
        raise InvalidState(
            f"message cannot move from {current.value} to {target.value}"
        )


class TaskState(str, Enum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    DONE = "done"
    CANCELLED = "cancelled"


TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.OPEN: frozenset(
        {TaskState.IN_PROGRESS, TaskState.BLOCKED, TaskState.DONE, TaskState.CANCELLED}
    ),
    TaskState.IN_PROGRESS: frozenset(
        {TaskState.OPEN, TaskState.BLOCKED, TaskState.DONE, TaskState.CANCELLED}
    ),
    TaskState.BLOCKED: frozenset(
        {TaskState.OPEN, TaskState.IN_PROGRESS, TaskState.DONE, TaskState.CANCELLED}
    ),
    TaskState.DONE: frozenset({TaskState.OPEN}),
    TaskState.CANCELLED: frozenset({TaskState.OPEN}),
}

TASK_TERMINAL = frozenset({TaskState.DONE, TaskState.CANCELLED})


def ensure_task_move(current: TaskState, target: TaskState) -> None:
    if target == current:
        return
    if target not in TASK_TRANSITIONS.get(current, frozenset()):
        raise InvalidState(f"task cannot move from {current.value} to {target.value}")


class MissionState(str, Enum):
    CREATED = "created"
    PLANNING = "planning"
    AWAITING_USER_APPROVAL = "awaiting_user_approval"
    READY = "ready"
    SCHEDULED = "scheduled"
    RUNNING = "running"
    IMPLEMENTATION_COMPLETE = "implementation_complete"
    REVIEW_PENDING = "review_pending"
    INTEGRATION_PENDING = "integration_pending"
    ACCEPTANCE_PENDING = "acceptance_pending"
    ACCEPTED = "accepted"
    PAUSED = "paused"
    BLOCKED_PROVIDER_UNAVAILABLE = "blocked_provider_unavailable"
    BLOCKED_PERMISSION = "blocked_permission"
    BLOCKED_RESOURCE = "blocked_resource"
    NEEDS_CLARIFICATION = "needs_clarification"
    REVISION_REQUIRED = "revision_required"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


_HAPPY_PATH = (
    MissionState.CREATED,
    MissionState.PLANNING,
    MissionState.READY,
    MissionState.SCHEDULED,
    MissionState.RUNNING,
    MissionState.IMPLEMENTATION_COMPLETE,
    MissionState.REVIEW_PENDING,
    MissionState.INTEGRATION_PENDING,
    MissionState.ACCEPTANCE_PENDING,
    MissionState.ACCEPTED,
)

# Every state can pause, cancel, fail or block. The happy path only moves
# forward, one stage at a time: a mission cannot jump from RUNNING to ACCEPTED.
MISSION_TRANSITIONS: dict[MissionState, frozenset[MissionState]] = {}
for _index, _state in enumerate(_HAPPY_PATH):
    _forward: set[MissionState] = set()
    if _index + 1 < len(_HAPPY_PATH):
        _forward.add(_HAPPY_PATH[_index + 1])
    _side = {
        MissionState.PAUSED,
        MissionState.CANCELLED,
        MissionState.FAILED,
        MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
        MissionState.BLOCKED_PERMISSION,
        MissionState.BLOCKED_RESOURCE,
        MissionState.NEEDS_CLARIFICATION,
    }
    if _state in (
        MissionState.PLANNING,
        MissionState.RUNNING,
        MissionState.IMPLEMENTATION_COMPLETE,
        MissionState.REVIEW_PENDING,
        MissionState.INTEGRATION_PENDING,
        MissionState.ACCEPTANCE_PENDING,
    ):
        _side.add(MissionState.REVISION_REQUIRED)
    if _state is MissionState.AWAITING_USER_APPROVAL:
        _side.discard(MissionState.NEEDS_CLARIFICATION)
    MISSION_TRANSITIONS[_state] = frozenset(_forward | _side)

MISSION_TRANSITIONS[MissionState.AWAITING_USER_APPROVAL] = MISSION_TRANSITIONS.get(
    MissionState.AWAITING_USER_APPROVAL, frozenset()
) | {MissionState.READY, MissionState.REJECTED, MissionState.CANCELLED}
# A mission that already carries a plan can go straight to READY: PLANNING is
# only for a plan the supervisor still has to produce.
MISSION_TRANSITIONS[MissionState.CREATED] = MISSION_TRANSITIONS[
    MissionState.CREATED
] | {
    MissionState.READY,
    MissionState.PLANNING,
    MissionState.AWAITING_USER_APPROVAL,
}

# Integration and the final review can happen in either order: CIM has its own
# pre-integration review gate, and the independent reviewer reviews the
# integrated diff. Both routes end at ACCEPTANCE_PENDING and then ACCEPTED.
_EXTRA_MOVES: dict[MissionState, set[MissionState]] = {
    # READY can start work directly: a resumed or approved mission has no
    # separate scheduling step.
    MissionState.READY: {MissionState.RUNNING},
    MissionState.IMPLEMENTATION_COMPLETE: {MissionState.INTEGRATION_PENDING},
    MissionState.REVIEW_PENDING: {
        MissionState.ACCEPTANCE_PENDING,
        MissionState.INTEGRATION_PENDING,
    },
    MissionState.INTEGRATION_PENDING: {
        MissionState.REVIEW_PENDING,
        MissionState.ACCEPTANCE_PENDING,
    },
    MissionState.ACCEPTANCE_PENDING: {MissionState.REJECTED},
    MissionState.REVISION_REQUIRED: {MissionState.ACCEPTANCE_PENDING},
}
for _from, _targets in _EXTRA_MOVES.items():
    MISSION_TRANSITIONS[_from] = MISSION_TRANSITIONS.get(_from, frozenset()) | _targets
for _from in (
    MissionState.IMPLEMENTATION_COMPLETE,
    MissionState.INTEGRATION_PENDING,
    MissionState.REVIEW_PENDING,
):
    MISSION_TRANSITIONS[_from] = MISSION_TRANSITIONS.get(_from, frozenset()) | {
        MissionState.REJECTED
    }
MISSION_TRANSITIONS[MissionState.REJECTED] = frozenset({MissionState.CREATED})
# A paused or blocked mission resumes into the stage that paused it, which the
# store tracks separately; these are the legal re-entry points.
for _state in (
    MissionState.PAUSED,
    MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
    MissionState.BLOCKED_PERMISSION,
    MissionState.BLOCKED_RESOURCE,
    MissionState.NEEDS_CLARIFICATION,
    MissionState.REVISION_REQUIRED,
):
    MISSION_TRANSITIONS[_state] = frozenset(
        {
            MissionState.READY,
            MissionState.PLANNING,
            MissionState.RUNNING,
            MissionState.IMPLEMENTATION_COMPLETE,
            MissionState.REVIEW_PENDING,
            MissionState.INTEGRATION_PENDING,
            MissionState.ACCEPTANCE_PENDING,
            MissionState.CANCELLED,
            MissionState.FAILED,
        }
    )
del _index, _state, _forward, _side

MISSION_TERMINAL = frozenset(
    {MissionState.ACCEPTED, MissionState.CANCELLED, MissionState.REJECTED}
)

MISSION_BLOCKED = frozenset(
    {
        MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
        MissionState.BLOCKED_PERMISSION,
        MissionState.BLOCKED_RESOURCE,
        MissionState.NEEDS_CLARIFICATION,
    }
)


def mission_scope_digest(mission: "Mission") -> str:
    """A stable fingerprint of what the user was shown when approving."""
    import hashlib
    import json

    payload = {
        "goal": mission.goal,
        "plan": mission.plan,
        "acceptance_criteria": mission.acceptance_criteria,
        "project_path": mission.project_path,
        "priority": mission.priority,
        "risk": mission.metadata.get("risk"),
        "permissions": mission.metadata.get("permissions"),
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def ensure_mission_move(current: MissionState, target: MissionState) -> None:
    if target == current:
        return
    if target not in MISSION_TRANSITIONS.get(current, frozenset()):
        raise InvalidState(
            f"mission cannot move from {current.value} to {target.value}"
        )


class Role(str, Enum):
    SUPERVISOR = "supervisor"
    IMPLEMENTER = "implementer"
    REVIEWER = "reviewer"


class SessionState(str, Enum):
    CREATED = "created"
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LOST = "lost"


SESSION_TRANSITIONS: dict[SessionState, frozenset[SessionState]] = {
    SessionState.CREATED: frozenset(
        {
            SessionState.ACTIVE,
            SessionState.FAILED,
            SessionState.CANCELLED,
            SessionState.LOST,
        }
    ),
    SessionState.ACTIVE: frozenset(
        {
            SessionState.COMPLETED,
            SessionState.FAILED,
            SessionState.CANCELLED,
            SessionState.LOST,
        }
    ),
    SessionState.LOST: frozenset(
        {SessionState.ACTIVE, SessionState.COMPLETED, SessionState.FAILED}
    ),
    SessionState.COMPLETED: frozenset(),
    SessionState.FAILED: frozenset(),
    SessionState.CANCELLED: frozenset(),
}


class Modality(str, Enum):
    TYPED = "typed"
    SPEECH = "speech"
    SYSTEM = "system"


class Lane(str, Enum):
    """Independent execution lanes. Interactive work always wins."""

    INTERACTIVE = "interactive"
    PLANNING = "planning"
    IMPLEMENTATION = "implementation"
    REVIEW = "review"
    INTEGRATION = "integration"
    MAINTENANCE = "maintenance"


LANE_ORDER: tuple[Lane, ...] = (
    Lane.INTERACTIVE,
    Lane.PLANNING,
    Lane.REVIEW,
    Lane.INTEGRATION,
    Lane.IMPLEMENTATION,
    Lane.MAINTENANCE,
)

LANE_BASE_PRIORITY: dict[Lane, int] = {
    Lane.INTERACTIVE: 100,
    Lane.PLANNING: 70,
    Lane.REVIEW: 60,
    Lane.INTEGRATION: 50,
    Lane.IMPLEMENTATION: 30,
    Lane.MAINTENANCE: 10,
}


class ProposalOperation(str, Enum):
    CREATE_WORK_ITEM = "create_work_item"
    UPDATE_WORK_ITEM = "update_work_item"
    CANCEL_WORK_ITEM = "cancel_work_item"
    CREATE_TASK = "create_task"
    UPDATE_TASK = "update_task"
    CANCEL_TASK = "cancel_task"
    CREATE_MISSION = "create_mission"
    UPDATE_MISSION = "update_mission"
    REQUEST_CLARIFICATION = "request_clarification"
    INFORMATIONAL_RESPONSE = "informational_response"


class ChangeState(str, Enum):
    """The orchestrator's mirror of a CIM proposal, for display and gating."""

    QUEUED = "queued"
    CHECKING = "checking"
    AUTO_MERGE_READY = "auto_merge_ready"
    CONFLICTED = "conflicted"
    REVISION_REQUESTED = "revision_requested"
    REVISION_IN_PROGRESS = "revision_in_progress"
    REVALIDATING = "revalidating"
    TESTING = "testing"
    REVIEW_PENDING = "review_pending"
    INTEGRATING = "integrating"
    INTEGRATED = "integrated"
    REJECTED = "rejected"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass
class Conversation:
    conversation_id: str
    title: str = ""
    profile: str = "local"
    project_path: str = ""
    status: str = "active"
    revision: int = 0
    summary: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "title": self.title,
            "profile": self.profile,
            "project_path": self.project_path,
            "status": self.status,
            "revision": self.revision,
            "summary": self.summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class Message:
    message_id: str
    conversation_id: str
    seq: int = 0
    role: str = "user"
    content: str = ""
    modality: str = Modality.TYPED.value
    state: str = MessageState.RECEIVED.value
    request_id: str = ""
    reply_to: str = ""
    sources: list[dict[str, str]] = field(default_factory=list)
    task_ids: list[str] = field(default_factory=list)
    mission_ids: list[str] = field(default_factory=list)
    error: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def work_item_ids(self) -> list[str]:
        return list(self.task_ids)

    @property
    def run_ids(self) -> list[str]:
        return list(self.mission_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "conversation_id": self.conversation_id,
            "seq": self.seq,
            "role": self.role,
            "content": self.content,
            "modality": self.modality,
            "state": self.state,
            "request_id": self.request_id,
            "reply_to": self.reply_to,
            "sources": list(self.sources),
            "work_item_ids": list(self.task_ids),
            "run_ids": list(self.mission_ids),
            "task_ids": list(self.task_ids),
            "mission_ids": list(self.mission_ids),
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class Task:
    task_id: str
    conversation_id: str = ""
    mission_id: str = ""
    title: str = ""
    description: str = ""
    state: str = TaskState.OPEN.value
    due_at: str = ""
    timezone: str = ""
    priority: int = 0
    dependencies: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    risk: str = "low"
    permissions: list[str] = field(default_factory=list)
    worker_task_id: str = ""
    version: int = 1
    origin_message_id: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "conversation_id": self.conversation_id,
            "mission_id": self.mission_id,
            "title": self.title,
            "description": self.description,
            "state": self.state,
            "due_at": self.due_at,
            "timezone": self.timezone,
            "priority": self.priority,
            "dependencies": list(self.dependencies),
            "acceptance_criteria": list(self.acceptance_criteria),
            "risk": self.risk,
            "permissions": list(self.permissions),
            "worker_task_id": self.worker_task_id,
            "version": self.version,
            "origin_message_id": self.origin_message_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class WorkItem:
    """One unified tracked item. Only runnable items start Agent Runs."""

    work_item_id: str
    conversation_id: str = ""
    title: str = ""
    description: str = ""
    runnable: bool = False
    state: str = TaskState.OPEN.value
    due_at: str = ""
    timezone: str = ""
    priority: int = 0
    dependencies: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    risk: str = "low"
    permissions: list[str] = field(default_factory=list)
    project_path: str = ""
    version: int = 1
    origin_message_id: str = ""
    latest_run_id: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def task_id(self) -> str:
        """Compatibility alias for older callers that still read task_id."""
        return self.work_item_id

    @property
    def mission_id(self) -> str:
        return self.latest_run_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "work_item_id": self.work_item_id,
            "work_item": self.work_item_id,
            "task_id": self.work_item_id,
            "conversation_id": self.conversation_id,
            "title": self.title,
            "description": self.description,
            "runnable": bool(self.runnable),
            "state": self.state,
            "due_at": self.due_at,
            "timezone": self.timezone,
            "priority": self.priority,
            "dependencies": list(self.dependencies),
            "acceptance_criteria": list(self.acceptance_criteria),
            "risk": self.risk,
            "permissions": list(self.permissions),
            "project_path": self.project_path,
            "version": self.version,
            "origin_message_id": self.origin_message_id,
            "latest_run_id": self.latest_run_id,
            "mission_id": self.latest_run_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class Mission:
    mission_id: str
    work_item_id: str = ""
    sequence: int = 1
    conversation_id: str = ""
    project_path: str = ""
    goal: str = ""
    state: str = MissionState.CREATED.value
    plan: list[dict[str, Any]] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    priority: int = 0
    workspace_id: str = ""
    base_revision: str = ""
    revision: int = 1
    attempts: int = 0
    blocked_reason: str = ""
    resume_state: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def run_id(self) -> str:
        """Public Agent Run id; mission_id remains an internal alias."""
        return self.mission_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.mission_id,
            "mission_id": self.mission_id,
            "work_item_id": self.work_item_id,
            "sequence": self.sequence,
            "conversation_id": self.conversation_id,
            "project_path": self.project_path,
            "goal": self.goal,
            "state": self.state,
            "plan": [dict(step) for step in self.plan],
            "acceptance_criteria": list(self.acceptance_criteria),
            "priority": self.priority,
            "workspace_id": self.workspace_id,
            "base_revision": self.base_revision,
            "revision": self.revision,
            "attempts": self.attempts,
            "blocked_reason": self.blocked_reason,
            "resume_state": self.resume_state,
            "result": dict(self.result),
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @property
    def is_terminal(self) -> bool:
        return MissionState(self.state) in MISSION_TERMINAL


AgentRun = Mission


@dataclass
class AgentSession:
    session_id: str
    role: str
    mission_id: str = ""
    runtime: str = ""
    provider: str = ""
    model: str = ""
    external_id: str = ""
    workspace_id: str = ""
    state: str = SessionState.CREATED.value
    last_event: str = ""
    error: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "role": self.role,
            "run_id": self.mission_id,
            "mission_id": self.mission_id,
            "runtime": self.runtime,
            "provider": self.provider,
            "model": self.model,
            "external_id": self.external_id,
            "workspace_id": self.workspace_id,
            "state": self.state,
            "last_event": self.last_event,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class ProjectChange:
    """Grid-safe mirror of a CIM change record owned by the CIM package."""

    change_id: str
    mission_id: str = ""
    task_id: str = ""
    workspace_id: str = ""
    base_revision: str = ""
    status: str = ChangeState.QUEUED.value
    summary: str = ""
    revision_attempts: int = 0
    conflict: dict[str, Any] = field(default_factory=dict)
    integration_revision: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "run_id": self.mission_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "workspace_id": self.workspace_id,
            "base_revision": self.base_revision,
            "status": self.status,
            "summary": self.summary,
            "revision_attempts": self.revision_attempts,
            "conflict": dict(self.conflict),
            "integration_revision": self.integration_revision,
            "evidence": dict(self.evidence),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class QueueItem:
    id: str
    lane: str
    kind: str
    priority: int = 0
    mission_id: str = ""
    task_id: str = ""
    status: str = "queued"
    attempts: int = 0
    available_at: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)
    claimed_by: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "lane": self.lane,
            "kind": self.kind,
            "priority": self.priority,
            "run_id": self.mission_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "status": self.status,
            "attempts": self.attempts,
            "available_at": self.available_at,
            "payload": dict(self.payload),
            "claimed_by": self.claimed_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


__all__ = [
    "AgentRun",
    "AgentSession",
    "ChangeState",
    "Conversation",
    "InvalidProposal",
    "InvalidState",
    "LANE_BASE_PRIORITY",
    "LANE_ORDER",
    "Lane",
    "MESSAGE_TRANSITIONS",
    "MISSION_BLOCKED",
    "MISSION_TERMINAL",
    "MISSION_TRANSITIONS",
    "Message",
    "MessageState",
    "Mission",
    "MissionState",
    "Modality",
    "NotFound",
    "OrchestratorError",
    "PolicyViolation",
    "ProjectChange",
    "ProposalOperation",
    "QueueItem",
    "Role",
    "SESSION_TRANSITIONS",
    "SessionState",
    "StaleVersion",
    "TASK_TERMINAL",
    "TASK_TRANSITIONS",
    "Task",
    "TaskState",
    "WorkItem",
    "as_mapping",
    "ensure_message_move",
    "ensure_mission_move",
    "ensure_task_move",
    "message_can_move",
    "new_id",
]
