"""Apply validated proposals to canonical state.

Every branch re-checks the target, its ownership, its expected version and its
lifecycle before writing. A model proposal is data; only this module turns it
into a durable change, and only after validation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from ultron.orchestrator.models import (
    InvalidProposal,
    InvalidState,
    Lane,
    Mission,
    MissionState,
    PolicyViolation,
    ProposalOperation,
    StaleVersion,
    Task,
    TaskState,
    new_id,
)
from ultron.orchestrator.notifications import background_acknowledgement
from ultron.orchestrator.proposals import Proposal, parse_iso


@dataclass
class ApplyResult:
    reply: str
    message_state: str = "completed"
    task_id: str = ""
    mission_id: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "message_state": self.message_state,
            "task_id": self.task_id,
            "mission_id": self.mission_id,
            "data": dict(self.data),
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_due(task: Task) -> str:
    if not task.due_at:
        return "no deadline"
    return f"due {task.due_at}"


def describe_task(task: Task) -> str:
    return (
        f"{task.task_id} ({task.state}, v{task.version}) "
        f"{task.title} — {_format_due(task)}"
    )


def describe_mission(mission: Mission) -> str:
    tasks = mission.metadata.get("task_ids") or []
    extra = f", {len(tasks)} task(s)" if tasks else ""
    return f"{mission.mission_id} [{mission.state}{extra}] {mission.goal[:160]}"


class ProposalApplier:
    """Validates and applies one proposal for one conversation message."""

    def __init__(
        self,
        store: Any,
        config: Any = None,
        *,
        enqueue: Any = None,
    ) -> None:
        self.store = store
        self.config = config
        self._enqueue = enqueue

    # -- validation helpers ---------------------------------------------
    def _project_path(self, requested: str, conversation_id: str) -> str:
        conversation = self.store.require_conversation(conversation_id)
        candidate = requested or conversation.project_path
        root = getattr(self.config, "project_root", "") if self.config else ""
        if not candidate:
            return ""
        from ultron.orchestrator.workspace import validate_project_path

        return validate_project_path(candidate, root)

    def _validate_dependencies(
        self, task_ids: Iterable[str], conversation_id: str
    ) -> None:
        seen: list[str] = []
        for task_id in task_ids:
            task = self.store.get_task(task_id)
            if task is None:
                raise InvalidProposal(f"dependency {task_id} does not exist")
            if task.conversation_id and task.conversation_id != conversation_id:
                raise InvalidProposal(
                    f"dependency {task_id} belongs to another conversation"
                )
            if task.state == TaskState.CANCELLED.value:
                raise InvalidProposal(f"dependency {task_id} was cancelled")
            if task_id in seen:
                raise InvalidProposal(f"dependency {task_id} is listed twice")
            seen.append(task_id)

    def _check_cycle(self, task_id: str, dependencies: Iterable[str]) -> None:
        """Depth-first cycle check over canonical task dependencies."""
        stack = list(dependencies)
        visited: set[str] = set()
        while stack:
            current = stack.pop()
            if current == task_id:
                raise InvalidProposal("the task dependency graph would contain a cycle")
            if current in visited:
                continue
            visited.add(current)
            task = self.store.get_task(current)
            if task is not None:
                stack.extend(task.dependencies)

    # -- entry point ----------------------------------------------------
    def apply(
        self,
        proposal: Proposal,
        *,
        conversation_id: str,
        message_id: str,
        system: bool = False,
    ) -> ApplyResult:
        if not conversation_id:
            raise InvalidProposal("a proposal needs a conversation")
        self.store.require_conversation(conversation_id)
        operation = proposal.operation
        if operation is ProposalOperation.CREATE_TASK:
            return self._create_task(proposal, conversation_id, message_id)
        if operation is ProposalOperation.UPDATE_TASK:
            return self._update_task(proposal, conversation_id)
        if operation is ProposalOperation.CANCEL_TASK:
            return self._cancel_task(proposal, conversation_id)
        if operation is ProposalOperation.CREATE_MISSION:
            return self._create_mission(proposal, conversation_id, message_id)
        if operation is ProposalOperation.UPDATE_MISSION:
            return self._update_mission(proposal, conversation_id)
        if operation is ProposalOperation.REQUEST_CLARIFICATION:
            return ApplyResult(
                reply=proposal.question,
                message_state="needs_clarification",
                data={"operation": operation.value},
            )
        return ApplyResult(
            reply=proposal.reply,
            message_state="completed",
            data={"operation": operation.value},
        )

    # -- tasks ----------------------------------------------------------
    def _create_task(
        self, proposal: Proposal, conversation_id: str, message_id: str
    ) -> ApplyResult:
        draft = proposal.task
        if draft is None:
            raise InvalidProposal("create_task needs a task object")
        self._validate_dependencies(draft.dependencies, conversation_id)
        due = parse_iso(draft.due_at)
        warnings: list[str] = []
        if due is not None and due < datetime.now(timezone.utc):
            warnings.append("the deadline is already in the past")
        task = self.store.create_task(
            title=draft.title,
            description=draft.description,
            conversation_id=conversation_id,
            due_at=draft.due_at,
            timezone=draft.timezone,
            priority=draft.priority,
            dependencies=draft.dependencies,
            acceptance_criteria=draft.acceptance_criteria,
            risk=draft.risk,
            permissions=draft.permissions,
            origin_message_id=message_id,
        )
        reply = f"Created {describe_task(task)}."
        if draft.acceptance_criteria:
            reply += " Acceptance: " + "; ".join(draft.acceptance_criteria) + "."
        if warnings:
            reply += " Note: " + "; ".join(warnings) + "."
        self.store.append_audit(
            "task_created",
            actor="openultron",
            subject_type="task",
            subject_id=task.task_id,
            conversation_id=conversation_id,
            task_id=task.task_id,
            message=task.title,
            data={"risk": task.risk, "due_at": task.due_at},
        )
        return ApplyResult(
            reply=reply,
            task_id=task.task_id,
            data={"task": task.to_dict(), "warnings": warnings},
        )

    def _require_task_for(self, task_id: str, conversation_id: str) -> Task:
        task = self.store.get_task(task_id)
        if task is None:
            raise InvalidProposal(f"task {task_id} does not exist")
        if task.conversation_id and task.conversation_id != conversation_id:
            raise PolicyViolation(f"task {task_id} belongs to another conversation")
        return task

    def _update_task(self, proposal: Proposal, conversation_id: str) -> ApplyResult:
        task = self._require_task_for(proposal.target_task_id, conversation_id)
        if task.state == TaskState.CANCELLED.value:
            raise InvalidState(f"task {task.task_id} is cancelled")
        changes = dict(proposal.task_changes)
        if "dependencies" in changes:
            self._validate_dependencies(changes["dependencies"], conversation_id)
            self._check_cycle(task.task_id, changes["dependencies"])
        changed_fields = sorted(changes)
        try:
            updated = self.store.update_task(
                task.task_id,
                changes,
                expected_version=proposal.expected_version,
            )
        except StaleVersion as exc:
            raise StaleVersion(f"{exc}; read the latest task and try again") from exc
        self.store.append_audit(
            "task_updated",
            actor="openultron",
            subject_type="task",
            subject_id=task.task_id,
            conversation_id=conversation_id,
            task_id=task.task_id,
            message=", ".join(changed_fields),
            data={"from_version": task.version, "to_version": updated.version},
        )
        return ApplyResult(
            reply=(
                f"Updated {updated.task_id} ({', '.join(changed_fields)}); "
                f"now {describe_task(updated)}."
            ),
            task_id=updated.task_id,
            data={"task": updated.to_dict(), "changed": changed_fields},
        )

    def _cancel_task(self, proposal: Proposal, conversation_id: str) -> ApplyResult:
        task = self._require_task_for(proposal.target_task_id, conversation_id)
        if task.state == TaskState.CANCELLED.value:
            return ApplyResult(
                reply=f"{task.task_id} is already cancelled.",
                task_id=task.task_id,
            )
        updated = self.store.set_task_state(task.task_id, TaskState.CANCELLED)
        self.store.append_audit(
            "task_cancelled",
            actor="openultron",
            subject_type="task",
            subject_id=task.task_id,
            conversation_id=conversation_id,
            task_id=task.task_id,
            message=proposal.reason or "cancelled on request",
        )
        return ApplyResult(
            reply=f"Cancelled {task.task_id} ({task.title}).",
            task_id=updated.task_id,
            data={"task": updated.to_dict()},
        )

    # -- missions -------------------------------------------------------
    def _create_mission(
        self, proposal: Proposal, conversation_id: str, message_id: str
    ) -> ApplyResult:
        draft = proposal.mission
        if draft is None:
            raise InvalidProposal("create_mission needs a mission object")
        project_path = self._project_path(draft.project_path, conversation_id)
        needs_approval = draft.needs_approval or draft.risk == "high"
        mission = self.store.create_mission(
            goal=draft.goal,
            conversation_id=conversation_id,
            project_path=project_path,
            plan=[step.to_dict() for step in draft.plan],
            acceptance_criteria=draft.acceptance_criteria,
            priority=draft.priority,
            metadata={
                "risk": draft.risk,
                "permissions": list(draft.permissions),
                "origin_message_id": message_id,
                "requested_by": "supervisor",
            },
        )
        task_ids: list[str] = []
        previous: list[str] = []
        for index, step in enumerate(draft.plan):
            task = self.store.create_task(
                title=step.title,
                description=step.description,
                conversation_id=conversation_id,
                mission_id=mission.mission_id,
                priority=draft.priority,
                dependencies=previous,
                acceptance_criteria=draft.acceptance_criteria
                if index == len(draft.plan) - 1
                else [],
                risk=draft.risk,
                origin_message_id=message_id,
            )
            task_ids.append(task.task_id)
            previous = [task.task_id]
        self.store.update_mission_fields(
            mission.mission_id,
            {"metadata": {**mission.metadata, "task_ids": task_ids}},
        )
        target = (
            MissionState.AWAITING_USER_APPROVAL
            if needs_approval
            else MissionState.READY
        )
        mission = self.store.transition_mission(
            mission.mission_id,
            target,
            reason="high-risk mission needs approval" if needs_approval else "",
        )
        self.store.append_audit(
            "mission_created",
            actor="openultron",
            subject_type="mission",
            subject_id=mission.mission_id,
            conversation_id=conversation_id,
            mission_id=mission.mission_id,
            message=mission.goal[:400],
            data={
                "state": mission.state,
                "risk": draft.risk,
                "tasks": len(task_ids),
                "steps": len(draft.plan),
            },
        )
        if not needs_approval:
            self._dispatch_mission(mission)
        reply = (
            f"Created mission {mission.mission_id} ({mission.state}).\n"
            f"Goal: {mission.goal}"
        )
        if draft.plan:
            reply += "\nPlan:\n" + "\n".join(
                f"{index + 1}. {step.title}" for index, step in enumerate(draft.plan)
            )
        if draft.acceptance_criteria:
            reply += "\nAcceptance: " + "; ".join(draft.acceptance_criteria)
        if needs_approval:
            reply += (
                "\nThis mission needs your approval before it starts: "
                f"POST /v1/missions/{mission.mission_id}/approve"
            )
        else:
            reply += "\n" + background_acknowledgement(mission)
        return ApplyResult(
            reply=reply,
            mission_id=mission.mission_id,
            data={
                "mission": mission.to_dict(),
                "task_ids": task_ids,
                "needs_approval": needs_approval,
            },
        )

    def _dispatch_mission(self, mission: Mission) -> None:
        enqueue = self._enqueue
        if enqueue is not None:
            enqueue(mission)
            return
        self.store.enqueue(
            lane=Lane.PLANNING.value,
            kind="run_mission",
            priority=mission.priority,
            mission_id=mission.mission_id,
            payload={"stage": "plan"},
            dedupe_key=f"run:{mission.mission_id}",
        )
        self.store.append_audit(
            "mission_scheduled",
            actor="openultron",
            subject_type="mission",
            subject_id=mission.mission_id,
            mission_id=mission.mission_id,
            message="queued for planning",
        )

    def _update_mission(self, proposal: Proposal, conversation_id: str) -> ApplyResult:
        mission = self.store.get_mission(proposal.target_mission_id)
        if mission is None:
            raise InvalidProposal(
                f"mission {proposal.target_mission_id} does not exist"
            )
        if mission.conversation_id and mission.conversation_id != conversation_id:
            raise PolicyViolation("mission belongs to another conversation")
        if MissionState(mission.state) in {
            MissionState.ACCEPTED,
            MissionState.CANCELLED,
            MissionState.REJECTED,
        }:
            raise InvalidState(f"mission {mission.mission_id} is {mission.state}")
        if (
            proposal.expected_version is not None
            and proposal.expected_version != mission.revision
        ):
            raise StaleVersion(
                f"mission {mission.mission_id} is at revision {mission.revision}, "
                f"not {proposal.expected_version}"
            )
        changes = dict(proposal.mission_changes)
        # An approval binds to the scope the user saw. Work that was already
        # approved or started cannot quietly change its goal, plan or criteria
        # and keep the approval.
        scope = {"goal", "plan", "acceptance_criteria"}
        if scope & set(changes):
            if mission.metadata.get("approval"):
                raise PolicyViolation(
                    f"mission {mission.mission_id} was approved with a different "
                    "scope; create a new mission for a changed goal or plan"
                )
            if MissionState(mission.state) not in {
                MissionState.CREATED,
                MissionState.READY,
                MissionState.PLANNING,
                MissionState.AWAITING_USER_APPROVAL,
            }:
                raise InvalidState(
                    f"mission {mission.mission_id} is {mission.state}; its scope "
                    "cannot change after the work started"
                )
        if "plan" in changes:
            changes["plan"] = [dict(item) for item in changes["plan"]]
        updated = self.store.update_mission_fields(mission.mission_id, changes)
        self.store.append_audit(
            "mission_updated",
            actor="openultron",
            subject_type="mission",
            subject_id=mission.mission_id,
            conversation_id=conversation_id,
            mission_id=mission.mission_id,
            message=", ".join(sorted(changes)),
        )
        return ApplyResult(
            reply=f"Updated {describe_mission(updated)}.",
            mission_id=updated.mission_id,
            data={"mission": updated.to_dict()},
        )


def validate_plan_steps(steps: Iterable[Mapping[str, Any]]) -> None:
    titles: list[str] = []
    for step in steps:
        title = str(step.get("title") or "").strip()
        if not title:
            raise InvalidProposal("every plan step needs a title")
        if len(title) > 300:
            raise InvalidProposal("a plan step title is longer than 300 characters")
        if title.lower() in titles:
            raise InvalidProposal(f"plan step {title!r} is listed twice")
        titles.append(title.lower())


def new_task_id() -> str:
    return new_id("task")


def new_mission_id() -> str:
    return new_id("mission")


def iso_now() -> str:
    return _now_iso()


def task_ready(task: Task, store: Any) -> bool:
    """A mission task is ready when every dependency is done."""
    for dependency in task.dependencies:
        other = store.get_task(dependency)
        if other is None or other.state != TaskState.DONE.value:
            return False
    return True


__all__ = [
    "ApplyResult",
    "ProposalApplier",
    "describe_mission",
    "describe_task",
    "iso_now",
    "new_mission_id",
    "new_task_id",
    "task_ready",
    "validate_plan_steps",
]
