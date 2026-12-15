"""Strict schema for supervisor output.

A model may propose; it may not command. Every proposal is parsed here against
a closed schema with required identifiers, expected versions and insulated
field lengths. Unknown fields are rejected so a future model cannot smuggle a
new operation past validation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from ultron.orchestrator.models import (
    InvalidProposal,
    ProposalOperation,
    TaskState,
)

SCHEMA = "openultron.proposal.v1"
MAX_TITLE = 300
MAX_TEXT = 20000
MAX_ITEMS = 20

_OPERATION_FIELDS: dict[ProposalOperation, frozenset[str]] = {
    ProposalOperation.CREATE_WORK_ITEM: frozenset({"work_item"}),
    ProposalOperation.UPDATE_WORK_ITEM: frozenset(
        {"target_work_item_id", "expected_version", "changes"}
    ),
    ProposalOperation.CANCEL_WORK_ITEM: frozenset(
        {"target_work_item_id", "reason"}
    ),
    ProposalOperation.CREATE_TASK: frozenset({"task"}),
    ProposalOperation.UPDATE_TASK: frozenset(
        {"target_task_id", "expected_version", "changes"}
    ),
    ProposalOperation.CANCEL_TASK: frozenset({"target_task_id", "reason"}),
    ProposalOperation.CREATE_MISSION: frozenset({"mission"}),
    ProposalOperation.UPDATE_MISSION: frozenset(
        {"target_mission_id", "changes", "expected_version"}
    ),
    ProposalOperation.REQUEST_CLARIFICATION: frozenset({"question"}),
    ProposalOperation.INFORMATIONAL_RESPONSE: frozenset({"reply"}),
}

_ENVELOPE_FIELDS = frozenset({"schema", "operation", "notes"})
_TASK_FIELDS = frozenset(
    {
        "title",
        "description",
        "due_at",
        "timezone",
        "priority",
        "acceptance_criteria",
        "dependencies",
        "risk",
        "permissions",
    }
)
_TASK_CHANGE_FIELDS = frozenset(
    {
        "title",
        "description",
        "due_at",
        "timezone",
        "priority",
        "state",
        "acceptance_criteria",
        "dependencies",
    }
)
_MISSION_FIELDS = frozenset(
    {
        "goal",
        "plan",
        "acceptance_criteria",
        "project_path",
        "priority",
        "risk",
        "permissions",
        "needs_approval",
    }
)
_MISSION_CHANGE_FIELDS = frozenset({"goal", "plan", "acceptance_criteria", "priority"})
_WORK_ITEM_FIELDS = frozenset(
    {
        "title",
        "description",
        "runnable",
        "due_at",
        "timezone",
        "priority",
        "acceptance_criteria",
        "dependencies",
        "risk",
        "permissions",
        "project_path",
    }
)
_WORK_ITEM_CHANGE_FIELDS = frozenset(
    {
        "title",
        "description",
        "runnable",
        "due_at",
        "timezone",
        "priority",
        "state",
        "acceptance_criteria",
        "dependencies",
        "project_path",
    }
)
_RISK_LEVELS = frozenset({"low", "medium", "high"})

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")


def _text(value: Any, field_name: str, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str):
        raise InvalidProposal(f"{field_name} must be text")
    cleaned = value.strip()
    if not cleaned:
        raise InvalidProposal(f"{field_name} cannot be empty")
    if len(cleaned) > limit:
        raise InvalidProposal(f"{field_name} is longer than {limit} characters")
    return cleaned


def _optional_text(value: Any, field_name: str, limit: int = MAX_TEXT) -> str:
    if value in (None, ""):
        return ""
    return _text(value, field_name, limit)


def _identifier(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value.strip()):
        raise InvalidProposal(f"{field_name} must be a stable identifier")
    return value.strip()


def _version(value: Any, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise InvalidProposal(f"{field_name} must be a positive whole number")
    return value


def _list_of_text(value: Any, field_name: str, limit: int = MAX_ITEMS) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes, Mapping)):
        raise InvalidProposal(f"{field_name} must be a list of strings")
    items = [_text(item, f"{field_name}[]", 1000) for item in value]
    if len(items) > limit:
        raise InvalidProposal(f"{field_name} has more than {limit} items")
    return items


def _priority(value: Any) -> int:
    if value in (None, ""):
        return 0
    if not isinstance(value, int) or isinstance(value, bool):
        raise InvalidProposal("priority must be a whole number from 0 to 100")
    if value < 0 or value > 100:
        raise InvalidProposal("priority must be from 0 to 100")
    return value


def normalise_due_at(value: Any, timezone_name: str = "") -> str:
    """Return an ISO-8601 timestamp with an offset, or raise.

    A naive timestamp is refused: an ambiguous deadline is a wrong deadline.
    A date-only value is also refused for the same reason.
    """
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise InvalidProposal("due_at must be an ISO-8601 string")
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise InvalidProposal(
            f"due_at {value!r} is not ISO-8601; use e.g. 2026-12-14T15:00:00-08:00"
        ) from exc
    if parsed.tzinfo is None:
        raise InvalidProposal(
            "due_at needs a UTC offset so the deadline is unambiguous"
        )
    return parsed.isoformat()


def parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass
class WorkItemDraft:
    title: str
    runnable: bool = False
    description: str = ""
    due_at: str = ""
    timezone: str = ""
    priority: int = 0
    acceptance_criteria: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    risk: str = "low"
    permissions: list[str] = field(default_factory=list)
    project_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "runnable": bool(self.runnable),
            "description": self.description,
            "due_at": self.due_at,
            "timezone": self.timezone,
            "priority": self.priority,
            "acceptance_criteria": list(self.acceptance_criteria),
            "dependencies": list(self.dependencies),
            "risk": self.risk,
            "permissions": list(self.permissions),
            "project_path": self.project_path,
        }


@dataclass
class TaskDraft:
    title: str
    description: str = ""
    due_at: str = ""
    timezone: str = ""
    priority: int = 0
    acceptance_criteria: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    risk: str = "low"
    permissions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "description": self.description,
            "due_at": self.due_at,
            "timezone": self.timezone,
            "priority": self.priority,
            "acceptance_criteria": list(self.acceptance_criteria),
            "dependencies": list(self.dependencies),
            "risk": self.risk,
            "permissions": list(self.permissions),
        }


@dataclass
class MissionStep:
    title: str
    description: str = ""
    task_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "description": self.description,
            "task_id": self.task_id,
        }


@dataclass
class MissionDraft:
    goal: str
    plan: list[MissionStep] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    project_path: str = ""
    priority: int = 0
    risk: str = "low"
    permissions: list[str] = field(default_factory=list)
    needs_approval: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "plan": [step.to_dict() for step in self.plan],
            "acceptance_criteria": list(self.acceptance_criteria),
            "project_path": self.project_path,
            "priority": self.priority,
            "risk": self.risk,
            "permissions": list(self.permissions),
            "needs_approval": self.needs_approval,
        }


@dataclass
class Proposal:
    operation: ProposalOperation
    notes: str = ""
    work_item: WorkItemDraft | None = None
    work_item_changes: dict[str, Any] = field(default_factory=dict)
    target_work_item_id: str = ""
    task: TaskDraft | None = None
    task_changes: dict[str, Any] = field(default_factory=dict)
    target_task_id: str = ""
    expected_version: int | None = None
    mission: MissionDraft | None = None
    mission_changes: dict[str, Any] = field(default_factory=dict)
    target_mission_id: str = ""
    question: str = ""
    reply: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": SCHEMA,
            "operation": self.operation.value,
            "notes": self.notes,
        }
        if self.work_item is not None:
            payload["work_item"] = self.work_item.to_dict()
        if self.work_item_changes:
            payload["changes"] = dict(self.work_item_changes)
            payload["target_work_item_id"] = self.target_work_item_id
            if self.expected_version is not None:
                payload["expected_version"] = self.expected_version
        if self.target_work_item_id and not self.work_item_changes:
            payload["target_work_item_id"] = self.target_work_item_id
        if self.task is not None:
            payload["task"] = self.task.to_dict()
        if self.mission is not None:
            payload["mission"] = self.mission.to_dict()
        if self.task_changes:
            payload["changes"] = dict(self.task_changes)
            payload["target_task_id"] = self.target_task_id
            if self.expected_version is not None:
                payload["expected_version"] = self.expected_version
        if self.mission_changes:
            payload["changes"] = dict(self.mission_changes)
            payload["target_mission_id"] = self.target_mission_id
        if self.target_task_id and not self.task_changes:
            payload["target_task_id"] = self.target_task_id
        if self.target_mission_id and not self.mission_changes:
            payload["target_mission_id"] = self.target_mission_id
        if self.question:
            payload["question"] = self.question
        if self.reply:
            payload["reply"] = self.reply
        if self.reason:
            payload["reason"] = self.reason
        return payload


def _parse_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise InvalidProposal(f"{field_name} must be a boolean")
    return value


def _parse_work_item(data: Any) -> WorkItemDraft:
    if not isinstance(data, Mapping):
        raise InvalidProposal("work_item must be an object")
    unknown = set(data) - _WORK_ITEM_FIELDS
    if unknown:
        raise InvalidProposal(f"work_item has unknown fields: {sorted(unknown)}")
    timezone_name = _optional_text(
        data.get("timezone"), "work_item.timezone", 64
    )
    risk = str(data.get("risk") or "low").lower()
    if risk not in _RISK_LEVELS:
        raise InvalidProposal("work_item.risk must be low, medium or high")
    return WorkItemDraft(
        title=_text(data.get("title"), "work_item.title", MAX_TITLE),
        runnable=_parse_bool(data.get("runnable"), "work_item.runnable"),
        description=_optional_text(
            data.get("description"), "work_item.description"
        ),
        due_at=normalise_due_at(data.get("due_at"), timezone_name),
        timezone=timezone_name,
        priority=_priority(data.get("priority")),
        acceptance_criteria=_list_of_text(
            data.get("acceptance_criteria"), "work_item.acceptance_criteria"
        ),
        dependencies=[
            _identifier(item, "work_item.dependencies[]")
            for item in _list_of_text(
                data.get("dependencies"), "work_item.dependencies"
            )
        ],
        risk=risk,
        permissions=_list_of_text(
            data.get("permissions"), "work_item.permissions", 10
        ),
        project_path=_optional_text(
            data.get("project_path"), "work_item.project_path", 2048
        ),
    )


def _parse_task(data: Any) -> TaskDraft:
    if not isinstance(data, Mapping):
        raise InvalidProposal("task must be an object")
    unknown = set(data) - _TASK_FIELDS
    if unknown:
        raise InvalidProposal(f"task has unknown fields: {sorted(unknown)}")
    timezone_name = _optional_text(data.get("timezone"), "task.timezone", 64)
    risk = str(data.get("risk") or "low").lower()
    if risk not in _RISK_LEVELS:
        raise InvalidProposal("task.risk must be low, medium or high")
    return TaskDraft(
        title=_text(data.get("title"), "task.title", MAX_TITLE),
        description=_optional_text(data.get("description"), "task.description"),
        due_at=normalise_due_at(data.get("due_at"), timezone_name),
        timezone=timezone_name,
        priority=_priority(data.get("priority")),
        acceptance_criteria=_list_of_text(
            data.get("acceptance_criteria"), "task.acceptance_criteria"
        ),
        dependencies=[
            _identifier(item, "task.dependencies[]")
            for item in _list_of_text(data.get("dependencies"), "task.dependencies")
        ],
        risk=risk,
        permissions=_list_of_text(data.get("permissions"), "task.permissions", 10),
    )


def _parse_mission(data: Any) -> MissionDraft:
    if not isinstance(data, Mapping):
        raise InvalidProposal("mission must be an object")
    unknown = set(data) - _MISSION_FIELDS
    if unknown:
        raise InvalidProposal(f"mission has unknown fields: {sorted(unknown)}")
    plan_raw = data.get("plan") or []
    if not isinstance(plan_raw, list) or len(plan_raw) > 50:
        raise InvalidProposal("mission.plan must be a list of at most 50 steps")
    plan: list[MissionStep] = []
    for index, step in enumerate(plan_raw):
        if isinstance(step, str):
            plan.append(MissionStep(title=_text(step, f"mission.plan[{index}]", 300)))
            continue
        if not isinstance(step, Mapping):
            raise InvalidProposal(f"mission.plan[{index}] must be an object")
        unknown_step = set(step) - {"title", "description", "task_id"}
        if unknown_step:
            raise InvalidProposal(
                f"mission.plan[{index}] has unknown fields: {sorted(unknown_step)}"
            )
        plan.append(
            MissionStep(
                title=_text(step.get("title"), f"mission.plan[{index}].title", 300),
                description=_optional_text(
                    step.get("description"), f"mission.plan[{index}].description"
                ),
                task_id=_optional_text(step.get("task_id"), "plan.task_id", 200),
            )
        )
    risk = str(data.get("risk") or "low").lower()
    if risk not in _RISK_LEVELS:
        raise InvalidProposal("mission.risk must be low, medium or high")
    return MissionDraft(
        goal=_text(data.get("goal"), "mission.goal"),
        plan=plan,
        acceptance_criteria=_list_of_text(
            data.get("acceptance_criteria"), "mission.acceptance_criteria"
        ),
        project_path=_optional_text(
            data.get("project_path"), "mission.project_path", 2048
        ),
        priority=_priority(data.get("priority")),
        risk=risk,
        permissions=_list_of_text(data.get("permissions"), "mission.permissions", 10),
        needs_approval=bool(data.get("needs_approval")),
    )


def parse_proposal(payload: Any) -> Proposal:
    """Validate one supervisor proposal. Raises InvalidProposal on any doubt."""
    if not isinstance(payload, Mapping):
        raise InvalidProposal("a proposal must be a JSON object")
    schema = payload.get("schema", SCHEMA)
    if schema not in {SCHEMA, "v1", None}:
        raise InvalidProposal(f"unsupported proposal schema {schema!r}")
    operation_raw = payload.get("operation")
    try:
        operation = ProposalOperation(str(operation_raw))
    except ValueError as exc:
        raise InvalidProposal(
            f"unknown operation {operation_raw!r}; allowed: "
            + ", ".join(item.value for item in ProposalOperation)
        ) from exc
    allowed = _OPERATION_FIELDS[operation] | _ENVELOPE_FIELDS
    unknown = set(payload) - allowed
    if unknown:
        raise InvalidProposal(
            f"a {operation.value} proposal cannot carry {sorted(unknown)}"
        )
    proposal = Proposal(
        operation=operation,
        notes=_optional_text(payload.get("notes"), "notes", 2000),
    )
    if operation is ProposalOperation.CREATE_WORK_ITEM:
        proposal.work_item = _parse_work_item(payload.get("work_item"))
    elif operation is ProposalOperation.UPDATE_WORK_ITEM:
        proposal.target_work_item_id = _identifier(
            payload.get("target_work_item_id"), "target_work_item_id"
        )
        proposal.expected_version = _version(
            payload.get("expected_version"), "expected_version"
        )
        changes = payload.get("changes")
        if not isinstance(changes, Mapping) or not changes:
            raise InvalidProposal("changes must be a non-empty object")
        unknown_changes = set(changes) - _WORK_ITEM_CHANGE_FIELDS
        if unknown_changes:
            raise InvalidProposal(
                f"update_work_item cannot change {sorted(unknown_changes)}"
            )
        parsed_work_changes: dict[str, Any] = {}
        for name, value in changes.items():
            if name == "state":
                try:
                    parsed_work_changes[name] = TaskState(str(value)).value
                except ValueError as exc:
                    raise InvalidProposal(
                        f"work item state {value!r} is not one of "
                        + ", ".join(item.value for item in TaskState)
                    ) from exc
            elif name == "runnable":
                parsed_work_changes[name] = _parse_bool(value, "changes.runnable")
            elif name == "due_at":
                parsed_work_changes[name] = normalise_due_at(value)
            elif name == "priority":
                parsed_work_changes[name] = _priority(value)
            elif name in {"acceptance_criteria", "dependencies"}:
                parsed_work_changes[name] = _list_of_text(value, f"changes.{name}")
            elif name in {"timezone", "project_path"}:
                parsed_work_changes[name] = _optional_text(
                    value, f"changes.{name}", 2048 if name == "project_path" else 64
                )
            else:
                parsed_work_changes[name] = _optional_text(
                    value,
                    f"changes.{name}",
                    MAX_TITLE if name == "title" else MAX_TEXT,
                )
        proposal.work_item_changes = parsed_work_changes
    elif operation is ProposalOperation.CANCEL_WORK_ITEM:
        proposal.target_work_item_id = _identifier(
            payload.get("target_work_item_id"), "target_work_item_id"
        )
        proposal.reason = _optional_text(payload.get("reason"), "reason", 2000)
    elif operation is ProposalOperation.CREATE_TASK:
        proposal.task = _parse_task(payload.get("task"))
    elif operation is ProposalOperation.UPDATE_TASK:
        proposal.target_task_id = _identifier(
            payload.get("target_task_id"), "target_task_id"
        )
        proposal.expected_version = _version(
            payload.get("expected_version"), "expected_version"
        )
        changes = payload.get("changes")
        if not isinstance(changes, Mapping) or not changes:
            raise InvalidProposal("changes must be a non-empty object")
        unknown_changes = set(changes) - _TASK_CHANGE_FIELDS
        if unknown_changes:
            raise InvalidProposal(
                f"update_task cannot change {sorted(unknown_changes)}"
            )
        parsed_changes: dict[str, Any] = {}
        for name, value in changes.items():
            if name == "state":
                try:
                    parsed_changes[name] = TaskState(str(value)).value
                except ValueError as exc:
                    raise InvalidProposal(
                        f"task state {value!r} is not one of "
                        + ", ".join(item.value for item in TaskState)
                    ) from exc
            elif name == "due_at":
                parsed_changes[name] = normalise_due_at(value)
            elif name == "priority":
                parsed_changes[name] = _priority(value)
            elif name in {"acceptance_criteria", "dependencies"}:
                parsed_changes[name] = _list_of_text(value, f"changes.{name}")
            elif name == "timezone":
                parsed_changes[name] = _optional_text(value, "changes.timezone", 64)
            else:
                parsed_changes[name] = _optional_text(
                    value,
                    f"changes.{name}",
                    MAX_TITLE if name == "title" else MAX_TEXT,
                )
        proposal.task_changes = parsed_changes
    elif operation is ProposalOperation.CANCEL_TASK:
        proposal.target_task_id = _identifier(
            payload.get("target_task_id"), "target_task_id"
        )
        proposal.reason = _optional_text(payload.get("reason"), "reason", 2000)
    elif operation is ProposalOperation.CREATE_MISSION:
        proposal.mission = _parse_mission(payload.get("mission"))
    elif operation is ProposalOperation.UPDATE_MISSION:
        proposal.target_mission_id = _identifier(
            payload.get("target_mission_id"), "target_mission_id"
        )
        version = payload.get("expected_version")
        proposal.expected_version = (
            _version(version, "expected_version") if version else None
        )
        changes = payload.get("changes")
        if not isinstance(changes, Mapping) or not changes:
            raise InvalidProposal("changes must be a non-empty object")
        unknown_changes = set(changes) - _MISSION_CHANGE_FIELDS
        if unknown_changes:
            raise InvalidProposal(
                f"update_mission cannot change {sorted(unknown_changes)}"
            )
        parsed_mission_changes: dict[str, Any] = {}
        for name, value in changes.items():
            if name == "plan":
                parsed_mission_changes[name] = _parse_mission(
                    {"goal": "placeholder", "plan": value}
                ).plan
                parsed_mission_changes[name] = [
                    step.to_dict() for step in parsed_mission_changes[name]
                ]
            elif name == "acceptance_criteria":
                parsed_mission_changes[name] = _list_of_text(
                    value, "changes.acceptance_criteria"
                )
            elif name == "priority":
                parsed_mission_changes[name] = _priority(value)
            else:
                parsed_mission_changes[name] = _optional_text(value, f"changes.{name}")
        proposal.mission_changes = parsed_mission_changes
    elif operation is ProposalOperation.REQUEST_CLARIFICATION:
        proposal.question = _text(payload.get("question"), "question", 2000)
    else:
        proposal.reply = _text(payload.get("reply"), "reply")
    return proposal


def empty_proposal(operation: ProposalOperation, **kwargs: Any) -> Proposal:
    """Build a proposal in code (tests, deterministic router replies)."""
    return Proposal(operation=operation, **kwargs)


__all__ = [
    "MAX_ITEMS",
    "MAX_TEXT",
    "MAX_TITLE",
    "MissionDraft",
    "MissionStep",
    "Proposal",
    "WorkItemDraft",
    "SCHEMA",
    "TaskDraft",
    "empty_proposal",
    "normalise_due_at",
    "parse_iso",
    "parse_proposal",
]
