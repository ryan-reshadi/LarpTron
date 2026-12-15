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
    OrchestratorError,
    PolicyViolation,
    ProposalOperation,
    StaleVersion,
    Task,
    TaskState,
    new_id,
)
from ultron.orchestrator.notifications import (
    background_acknowledgement,
    ensure_terminal_notification,
)
from ultron.orchestrator.proposals import Proposal, parse_iso


@dataclass
class ApplyResult:
    reply: str
    message_state: str = "completed"
    task_id: str = ""
    mission_id: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def work_item_id(self) -> str:
        return self.task_id

    @property
    def run_id(self) -> str:
        return self.mission_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "message_state": self.message_state,
            "work_item_id": self.task_id,
            "run_id": self.mission_id,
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


def describe_work_item(work_item: Any) -> str:
    kind = "runnable" if work_item.runnable else "to-do"
    return (
        f"{work_item.work_item_id} ({work_item.state}, {kind}, "
        f"v{work_item.version}) {work_item.title}"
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
    def _project_path(
        self,
        requested: str,
        conversation_id: str,
        *,
        require_git: bool = False,
        required: bool = True,
    ) -> str:
        conversation = self.store.require_conversation(conversation_id)
        candidate = (requested or "").strip() or conversation.project_path.strip()
        root = getattr(self.config, "project_root", "") if self.config else ""
        if not candidate:
            from ultron.orchestrator.workspace import default_project_path

            candidate = default_project_path(root)
        if not candidate:
            if not required:
                return ""
            raise InvalidProposal(
                "a runnable work item needs a project_path (a Git repository "
                "under the allowed project root); set ULTRON_DEFAULT_PROJECT or "
                "give the project path"
            )
        from ultron.orchestrator.workspace import (
            is_git_repository,
            validate_project_path,
        )

        resolved = validate_project_path(candidate, root)
        if require_git and not is_git_repository(resolved):
            raise InvalidProposal(
                f"project path {resolved} is not a Git repository"
            )
        return resolved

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
        if operation is ProposalOperation.CREATE_WORK_ITEM:
            return self._create_work_item(proposal, conversation_id, message_id)
        if operation is ProposalOperation.UPDATE_WORK_ITEM:
            return self._update_work_item(proposal, conversation_id, message_id)
        if operation is ProposalOperation.CANCEL_WORK_ITEM:
            return self._cancel_work_item(proposal, conversation_id)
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

    # -- unified work items ---------------------------------------------
    def _validate_work_dependencies(
        self, work_item_ids: Iterable[str], conversation_id: str
    ) -> None:
        seen: list[str] = []
        for work_item_id in work_item_ids:
            item = self.store.get_work_item(work_item_id)
            if item is None:
                raise InvalidProposal(f"dependency {work_item_id} does not exist")
            if item.conversation_id and item.conversation_id != conversation_id:
                raise InvalidProposal(
                    f"dependency {work_item_id} belongs to another conversation"
                )
            if item.state == TaskState.CANCELLED.value:
                raise InvalidProposal(f"dependency {work_item_id} was cancelled")
            if work_item_id in seen:
                raise InvalidProposal(f"dependency {work_item_id} is listed twice")
            seen.append(work_item_id)

    def _check_work_cycle(
        self, work_item_id: str, dependencies: Iterable[str]
    ) -> None:
        stack = list(dependencies)
        visited: set[str] = set()
        while stack:
            current = stack.pop()
            if current == work_item_id:
                raise InvalidProposal(
                    "the work item dependency graph would contain a cycle"
                )
            if current in visited:
                continue
            visited.add(current)
            item = self.store.get_work_item(current)
            if item is not None:
                stack.extend(item.dependencies)

    def _require_work_item_for(
        self, work_item_id: str, conversation_id: str
    ) -> Any:
        from ultron.orchestrator.models import WorkItem

        item: WorkItem | None = self.store.get_work_item(work_item_id)
        if item is None:
            raise InvalidProposal(f"work item {work_item_id} does not exist")
        if item.conversation_id and item.conversation_id != conversation_id:
            raise PolicyViolation(
                f"work item {work_item_id} belongs to another conversation"
            )
        return item

    def _start_run_for_work_item(
        self,
        work_item: Any,
        *,
        message_id: str = "",
        actor: str = "local",
    ) -> tuple[Mission, bool]:
        resolved_path = self._project_path(
            work_item.project_path,
            work_item.conversation_id,
            require_git=True,
        )
        if resolved_path != work_item.project_path:
            work_item = self.store.update_work_item(
                work_item.work_item_id, {"project_path": resolved_path}
            )
        goal = work_item.title + (
            "\n\n" + work_item.description if work_item.description else ""
        )
        needs_approval = work_item.risk == "high"
        mission = self.store.create_mission(
            goal=goal,
            conversation_id=work_item.conversation_id,
            project_path=work_item.project_path,
            plan=[],
            acceptance_criteria=work_item.acceptance_criteria,
            priority=work_item.priority,
            work_item_id=work_item.work_item_id,
            metadata={
                "risk": work_item.risk,
                "permissions": list(work_item.permissions),
                "origin_message_id": message_id or work_item.origin_message_id,
                "requested_by": actor,
            },
        )
        target = (
            MissionState.AWAITING_USER_APPROVAL
            if needs_approval
            else MissionState.READY
        )
        mission = self.store.transition_mission(
            mission.mission_id,
            target,
            reason="high-risk work item needs approval" if needs_approval else "",
        )
        self.store.append_audit(
            "run_created",
            actor=actor,
            subject_type="agent_run",
            subject_id=mission.mission_id,
            conversation_id=work_item.conversation_id,
            mission_id=mission.mission_id,
            message=work_item.title,
            data={
                "work_item_id": work_item.work_item_id,
                "run_id": mission.mission_id,
                "sequence": mission.sequence,
                "needs_approval": needs_approval,
            },
        )
        if not needs_approval:
            self._dispatch_mission(mission)
        return mission, needs_approval

    def _create_work_item(
        self, proposal: Proposal, conversation_id: str, message_id: str
    ) -> ApplyResult:
        draft = proposal.work_item
        if draft is None:
            raise InvalidProposal("create_work_item needs a work_item object")
        self._validate_work_dependencies(draft.dependencies, conversation_id)
        due = parse_iso(draft.due_at)
        warnings: list[str] = []
        if due is not None and due < datetime.now(timezone.utc):
            warnings.append("the deadline is already in the past")
        if draft.project_path.strip():
            project_path = self._project_path(
                draft.project_path,
                conversation_id,
                require_git=draft.runnable,
            )
        elif draft.runnable:
            project_path = self._project_path(
                "", conversation_id, require_git=True
            )
        else:
            project_path = ""
        work_item = self.store.create_work_item(
            title=draft.title,
            description=draft.description,
            conversation_id=conversation_id,
            runnable=draft.runnable,
            due_at=draft.due_at,
            timezone=draft.timezone,
            priority=draft.priority,
            dependencies=draft.dependencies,
            acceptance_criteria=draft.acceptance_criteria,
            risk=draft.risk,
            permissions=draft.permissions,
            project_path=project_path,
            origin_message_id=message_id,
        )
        self.store.append_audit(
            "work_item_created",
            actor="openultron",
            subject_type="work_item",
            subject_id=work_item.work_item_id,
            conversation_id=conversation_id,
            task_id=work_item.work_item_id,
            message=work_item.title,
            data={
                "runnable": work_item.runnable,
                "risk": work_item.risk,
                "due_at": work_item.due_at,
            },
        )
        if not work_item.runnable:
            reply = (
                f"Saved work item {work_item.work_item_id} as a to-do: "
                f"{work_item.title}."
            )
            if work_item.due_at:
                reply += f" Due {work_item.due_at}."
            if warnings:
                reply += " Note: " + "; ".join(warnings) + "."
            return ApplyResult(
                reply=reply,
                task_id=work_item.work_item_id,
                data={
                    "work_item": work_item.to_dict(),
                    "run": None,
                    "runnable": False,
                    "warnings": warnings,
                },
            )
        mission, needs_approval = self._start_run_for_work_item(
            work_item, message_id=message_id
        )
        refreshed = self.store.require_work_item(work_item.work_item_id)
        if needs_approval:
            reply = (
                f"Created work item {work_item.work_item_id} and run "
                f"{mission.run_id}, but it needs your approval before it starts. "
                f"Use the Dashboard approve button or POST /api/runs/"
                f"{mission.run_id}/approve."
            )
        else:
            reply = (
                f"Started work item {work_item.work_item_id} ({work_item.title}). "
                + background_acknowledgement(mission)
            )
        if warnings:
            reply += " Note: " + "; ".join(warnings) + "."
        return ApplyResult(
            reply=reply,
            task_id=refreshed.work_item_id,
            mission_id=mission.run_id,
            data={
                "work_item": refreshed.to_dict(),
                "run": mission.to_dict(),
                "runnable": True,
                "needs_approval": needs_approval,
                "warnings": warnings,
            },
        )

    def _update_work_item(
        self, proposal: Proposal, conversation_id: str, message_id: str = ""
    ) -> ApplyResult:
        item = self._require_work_item_for(
            proposal.target_work_item_id, conversation_id
        )
        if item.state == TaskState.CANCELLED.value:
            raise InvalidState(f"work item {item.work_item_id} is cancelled")
        changes = dict(proposal.work_item_changes)
        if not changes:
            raise InvalidProposal("update_work_item needs at least one change")
        scope_fields = {
            "title",
            "description",
            "acceptance_criteria",
            "runnable",
        }
        latest_run = (
            self.store.get_mission(item.latest_run_id)
            if item.latest_run_id
            else None
        )
        if latest_run is not None:
            state = MissionState(latest_run.state)
            if scope_fields & set(changes):
                raise PolicyViolation(
                    f"work item {item.work_item_id} already has run "
                    f"{latest_run.mission_id}; its scope is locked. Cancel it "
                    "and create a new work item for a changed scope"
                )
            if "project_path" in changes:
                recoverable = state in {
                    MissionState.BLOCKED_PERMISSION,
                    MissionState.FAILED,
                } and not latest_run.metadata.get("approval")
                if not recoverable:
                    raise PolicyViolation(
                        f"work item {item.work_item_id} already has run "
                        f"{latest_run.mission_id}; its scope is locked. Cancel "
                        "it and create a new work item for a changed scope"
                    )
        if "dependencies" in changes:
            self._validate_work_dependencies(changes["dependencies"], conversation_id)
            self._check_work_cycle(item.work_item_id, changes["dependencies"])
        wants_runnable = bool(changes.get("runnable", item.runnable))
        if "project_path" in changes:
            raw_path = str(changes.get("project_path") or "").strip()
            if raw_path:
                changes["project_path"] = self._project_path(
                    raw_path, conversation_id, require_git=wants_runnable
                )
            elif wants_runnable:
                changes["project_path"] = self._project_path(
                    "", conversation_id, require_git=True
                )
            else:
                changes["project_path"] = ""
        elif "runnable" in changes and wants_runnable:
            resolved = self._project_path(
                item.project_path, conversation_id, require_git=True
            )
            if resolved != item.project_path:
                changes["project_path"] = resolved
        changed_fields = sorted(changes)
        try:
            updated = self.store.update_work_item(
                item.work_item_id,
                changes,
                expected_version=proposal.expected_version,
            )
        except StaleVersion as exc:
            raise StaleVersion(
                f"{exc}; read the latest work item and try again"
            ) from exc
        self.store.append_audit(
            "work_item_updated",
            actor="openultron",
            subject_type="work_item",
            subject_id=item.work_item_id,
            conversation_id=conversation_id,
            task_id=item.work_item_id,
            message=", ".join(changed_fields),
            data={
                "from_version": item.version,
                "to_version": updated.version,
                "changed": changed_fields,
            },
        )
        if (
            latest_run is not None
            and "project_path" in changes
            and not latest_run.metadata.get("approval")
            and MissionState(latest_run.state)
            in {MissionState.BLOCKED_PERMISSION, MissionState.FAILED}
        ):
            # Keep a recoverable blocked/failed run aligned with the corrected
            # project path before the next retry or resume.
            self.store.update_mission_fields(
                latest_run.mission_id, {"project_path": updated.project_path}
            )
        run_payload: Any = None
        reply = (
            f"Updated work item {updated.work_item_id} "
            f"({', '.join(changed_fields)})."
        )
        if changes.get("runnable") is True and not item.runnable:
            mission, needs_approval = self._start_run_for_work_item(
                updated, message_id=message_id
            )
            updated = self.store.require_work_item(updated.work_item_id)
            run_payload = mission.to_dict()
            if needs_approval:
                reply += f" Run {mission.run_id} needs your approval."
            else:
                reply += (
                    f" Started run {mission.run_id}. "
                    + background_acknowledgement(mission)
                )
        if changes.get("state") == TaskState.CANCELLED.value:
            self._cancel_work_item_runs(
                updated.work_item_id, proposal.reason or "cancelled with the work item"
            )
        return ApplyResult(
            reply=reply,
            task_id=updated.work_item_id,
            mission_id=(run_payload or {}).get("run_id", updated.latest_run_id),
            data={
                "work_item": updated.to_dict(),
                "run": run_payload,
                "changed": changed_fields,
            },
        )

    def _cancel_work_item_runs(self, work_item_id: str, reason: str) -> None:
        for run in self.store.list_missions(work_item_id=work_item_id, limit=50):
            if MissionState(run.state) in {
                MissionState.ACCEPTED,
                MissionState.CANCELLED,
                MissionState.FAILED,
                MissionState.REJECTED,
            }:
                continue
            try:
                self.store.transition_mission(
                    run.mission_id, MissionState.CANCELLED, reason=reason
                )
            except OrchestratorError:
                continue
            ensure_terminal_notification(self.store, run.mission_id)

    def _cancel_work_item(
        self, proposal: Proposal, conversation_id: str
    ) -> ApplyResult:
        item = self._require_work_item_for(
            proposal.target_work_item_id, conversation_id
        )
        if item.state == TaskState.CANCELLED.value:
            return ApplyResult(
                reply=f"Work item {item.work_item_id} is already cancelled.",
                task_id=item.work_item_id,
                mission_id=item.latest_run_id,
                data={"work_item": item.to_dict()},
            )
        updated = self.store.update_work_item(
            item.work_item_id, {"state": TaskState.CANCELLED.value}
        )
        self._cancel_work_item_runs(
            item.work_item_id, proposal.reason or "cancelled on request"
        )
        self.store.append_audit(
            "work_item_cancelled",
            actor="openultron",
            subject_type="work_item",
            subject_id=item.work_item_id,
            conversation_id=conversation_id,
            task_id=item.work_item_id,
            message=proposal.reason or "cancelled on request",
        )
        return ApplyResult(
            reply=f"Cancelled work item {item.work_item_id} ({item.title}).",
            task_id=updated.work_item_id,
            mission_id=updated.latest_run_id,
            data={"work_item": updated.to_dict()},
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
        # Legacy supervisor mission proposals may omit a path; the scheduler
        # parks them as blocked_permission instead of guessing a project.
        project_path = self._project_path(
            draft.project_path, conversation_id, required=False
        )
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
    "describe_work_item",
    "iso_now",
    "new_mission_id",
    "new_task_id",
    "task_ready",
    "validate_plan_steps",
]
