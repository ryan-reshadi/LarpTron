"""Deterministic control commands. No model call, no guesswork.

The router decides *that* a command was given; this service decides what it
means and changes canonical state through the guarded services.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ultron.orchestrator import router
from ultron.orchestrator.models import (
    MISSION_TERMINAL,
    TASK_TERMINAL,
    InvalidState,
    Mission,
    MissionState,
    NotFound,
    OrchestratorError,
    TaskState,
)
from ultron.orchestrator.router import Command


@dataclass
class CommandOutcome:
    text: str
    state: str = "completed"
    mission_id: str = ""
    task_id: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "state": self.state,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "data": dict(self.data),
        }


class CommandService:
    """Executes one parsed command against canonical state."""

    def __init__(
        self,
        store: Any,
        config: Any = None,
        *,
        policy_status: Any = None,
        control: Any = None,
    ) -> None:
        self.store = store
        self.config = config
        self.policy_status = policy_status
        self.control = control

    def handle(self, command: Command, conversation_id: str) -> CommandOutcome:
        handler = {
            router.STATUS: self._status,
            router.LIST_MISSIONS: self._list_missions,
            router.SHOW_MISSION: self._show_mission,
            router.LIST_TASKS: self._list_tasks,
            router.SHOW_QUEUE: self._show_queue,
            router.PAUSE_MISSION: self._pause,
            router.RESUME_MISSION: self._resume,
            router.CANCEL_MISSION: self._cancel,
            router.REPEAT: self._repeat,
            router.MUTE: self._mute,
            router.UNMUTE: self._unmute,
            router.HELP: self._help,
        }.get(command.kind)
        if handler is None:
            raise InvalidState(f"unknown command {command.kind}")
        return handler(command, conversation_id)

    # -- helpers --------------------------------------------------------
    def _resolve_mission(self, target: str, conversation_id: str) -> Mission:
        if target and target != router.LATEST:
            mission = self.store.get_mission(target)
            if mission is None:
                raise NotFound(f"no mission {target}")
            if mission.conversation_id and mission.conversation_id != conversation_id:
                raise InvalidState(f"mission {target} belongs to another conversation")
            return mission
        active = [
            mission
            for mission in self.store.list_missions(
                conversation_id=conversation_id, limit=50
            )
            if MissionState(mission.state) not in MISSION_TERMINAL
        ]
        if not active:
            raise NotFound("there is no active mission in this conversation")
        return active[0]

    def _task_lines(self, tasks: list[Any]) -> str:
        if not tasks:
            return "No tasks yet."
        return "\n".join(
            f"- {task.task_id} [{task.state}] {task.title}"
            + (f" — due {task.due_at}" if task.due_at else "")
            for task in tasks
        )

    def _mission_lines(self, missions: list[Any]) -> str:
        if not missions:
            return "No missions yet."
        return "\n".join(
            f"- {mission.mission_id} [{mission.state}] {mission.goal[:120]}"
            for mission in missions
        )

    # -- commands -------------------------------------------------------
    def _show_queue(self, command: Command, conversation_id: str) -> CommandOutcome:
        queue = self.store.work_queue(limit=3)
        groups = queue["groups"]
        if not any(group["total"] for group in groups.values()):
            return CommandOutcome(text="The work queue is empty.", data=queue)
        counts = ", ".join(
            f"{group['total']} {name.replace('_', ' ')}"
            for name, group in groups.items()
        )
        lines = [f"Work queue: {counts}."]
        rows = [row for group in groups.values() for row in group["rows"]]
        for row in rows[:3]:
            status = row["status"].replace("_", " ")
            detail = row["reason"][:160] or row["stage"]
            label = status if detail.lower() == status else f"{status}, {detail}"
            lines.append(f"{row['title'][:120]} — {label}.")
        return CommandOutcome(text="\n".join(lines), data=queue)

    def _status(self, command: Command, conversation_id: str) -> CommandOutcome:
        counts = self.store.counts()
        missions = self.store.list_missions(limit=200)
        active = [
            item
            for item in missions
            if MissionState(item.state) not in MISSION_TERMINAL
        ]
        blocked = [
            item
            for item in active
            if MissionState(item.state)
            in {
                MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
                MissionState.BLOCKED_PERMISSION,
                MissionState.BLOCKED_RESOURCE,
                MissionState.NEEDS_CLARIFICATION,
            }
        ]
        queue = self.store.list_queue(limit=200)
        lanes: dict[str, int] = {}
        for item in queue:
            if item.status == "queued":
                lanes[item.lane] = lanes.get(item.lane, 0) + 1
        tasks = self.store.list_tasks(conversation_id=conversation_id, limit=200)
        open_tasks = [
            task for task in tasks if TaskState(task.state) not in TASK_TERMINAL
        ]
        lines = [
            "OpenUltron status",
            f"Conversations: {counts['conversations']} · "
            f"missions active: {len(active)} · blocked: {len(blocked)}",
            f"Open tasks in this conversation: {len(open_tasks)}",
            "Queue: "
            + (
                ", ".join(f"{lane} {count}" for lane, count in sorted(lanes.items()))
                or "empty"
            ),
        ]
        if blocked:
            lines.append("Blocked missions:")
            lines.extend(
                f"- {item.mission_id} [{item.state}] {item.blocked_reason[:160]}"
                for item in blocked[:5]
            )
        if self.policy_status is not None:
            status = self.policy_status()
            lines.append(
                "Inference: "
                f"{status.get('default_state', 'ZERO_COST_ONLY')} · "
                f"paid {status.get('paid_inference', 'disabled')} · "
                "local reasoning "
                f"{status.get('local_inference', 'disabled_for_reasoning')}"
            )
        return CommandOutcome(
            text="\n".join(lines),
            data={"counts": counts, "active_missions": len(active), "queue": lanes},
        )

    def _list_missions(self, command: Command, conversation_id: str) -> CommandOutcome:
        missions = self.store.list_missions(conversation_id=conversation_id, limit=50)
        return CommandOutcome(
            text=self._mission_lines(missions),
            data={"missions": [item.to_dict() for item in missions]},
        )

    def _show_mission(self, command: Command, conversation_id: str) -> CommandOutcome:
        mission = self._resolve_mission(command.target, conversation_id)
        tasks = self.store.list_tasks(mission_id=mission.mission_id, limit=100)
        sessions = self.store.list_sessions(mission_id=mission.mission_id, limit=10)
        changes = self.store.list_changes(mission_id=mission.mission_id, limit=10)
        lines = [
            f"Mission {mission.mission_id} [{mission.state}]",
            f"Goal: {mission.goal}",
            f"Workspace: {mission.workspace_id or 'not created'}",
            f"Base revision: {mission.base_revision or '-'}",
            "Tasks:",
            "  " + self._task_lines(tasks).replace("\n", "\n  "),
        ]
        if changes:
            lines.append("Changes:")
            lines.extend(
                f"  {item.change_id} [{item.status}] "
                f"{item.integration_revision[:12] or '-'}"
                for item in changes
            )
        if sessions:
            lines.append("Sessions:")
            lines.extend(
                f"  {item.role} {item.state} {item.model or '-'}" for item in sessions
            )
        if mission.blocked_reason:
            lines.append(f"Blocked: {mission.blocked_reason}")
        return CommandOutcome(
            text="\n".join(lines),
            mission_id=mission.mission_id,
            data={
                "mission": mission.to_dict(),
                "tasks": [item.to_dict() for item in tasks],
                "changes": [item.to_dict() for item in changes],
            },
        )

    def _list_tasks(self, command: Command, conversation_id: str) -> CommandOutcome:
        tasks = self.store.list_tasks(conversation_id=conversation_id, limit=100)
        return CommandOutcome(
            text=self._task_lines(tasks),
            data={"tasks": [item.to_dict() for item in tasks]},
        )

    def _pause(self, command: Command, conversation_id: str) -> CommandOutcome:
        mission = self._resolve_mission(command.target, conversation_id)
        if MissionState(mission.state) is MissionState.PAUSED:
            return CommandOutcome(
                text=f"{mission.mission_id} is already paused.",
                mission_id=mission.mission_id,
            )
        updated = self.store.transition_mission(
            mission.mission_id, MissionState.PAUSED, reason="paused by command"
        )
        if self.control is not None:
            self.control("pause", mission.mission_id)
        self.store.append_audit(
            "mission_paused",
            actor="user",
            subject_type="mission",
            subject_id=mission.mission_id,
            conversation_id=conversation_id,
            mission_id=mission.mission_id,
            message="paused by command",
        )
        return CommandOutcome(
            text=(
                f"Paused {mission.mission_id}. It was {mission.state}; "
                "resume it with /resume."
            ),
            mission_id=updated.mission_id,
            data={"mission": updated.to_dict()},
        )

    def _resume(self, command: Command, conversation_id: str) -> CommandOutcome:
        mission = self._resolve_mission(command.target, conversation_id)
        state = MissionState(mission.state)
        if state not in {
            MissionState.PAUSED,
            MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
            MissionState.BLOCKED_PERMISSION,
            MissionState.BLOCKED_RESOURCE,
            MissionState.NEEDS_CLARIFICATION,
        }:
            return CommandOutcome(
                text=f"{mission.mission_id} is {mission.state}; nothing to resume.",
                mission_id=mission.mission_id,
            )
        target = MissionState(mission.resume_state or MissionState.READY.value)
        if target in {MissionState.SCHEDULED, MissionState.RUNNING}:
            target = MissionState.READY
        updated = self.store.transition_mission(mission.mission_id, target)
        self.store.enqueue(
            lane="planning",
            kind="run_mission",
            priority=mission.priority,
            mission_id=mission.mission_id,
            payload={"stage": "resume"},
            dedupe_key=f"run:{mission.mission_id}",
        )
        if self.control is not None:
            self.control("resume", mission.mission_id)
        self.store.append_audit(
            "mission_resumed",
            actor="user",
            subject_type="mission",
            subject_id=mission.mission_id,
            conversation_id=conversation_id,
            mission_id=mission.mission_id,
            message=f"resumed into {target.value}",
        )
        return CommandOutcome(
            text=f"Resumed {mission.mission_id} into {target.value}.",
            mission_id=updated.mission_id,
            data={"mission": updated.to_dict()},
        )

    def _cancel(self, command: Command, conversation_id: str) -> CommandOutcome:
        mission = self._resolve_mission(command.target, conversation_id)
        if not command.confirmed:
            return CommandOutcome(
                text=(
                    f"Cancel {mission.mission_id} ({mission.goal[:100]})? "
                    f"Say '/cancel {mission.mission_id} confirm' to cancel it. "
                    "Cancelled work is kept for diagnosis and is not integrated."
                ),
                state="needs_confirmation",
                mission_id=mission.mission_id,
                data={"mission": mission.to_dict(), "confirmation_required": True},
            )
        updated = self.store.transition_mission(
            mission.mission_id, MissionState.CANCELLED, reason="cancelled by command"
        )
        if self.control is not None:
            self.control("cancel", mission.mission_id)
        self.store.append_audit(
            "mission_cancelled",
            actor="user",
            subject_type="mission",
            subject_id=mission.mission_id,
            conversation_id=conversation_id,
            mission_id=mission.mission_id,
            message="cancelled by command",
        )
        from ultron.orchestrator.notifications import ensure_terminal_notification

        ensure_terminal_notification(self.store, mission.mission_id)
        return CommandOutcome(
            text=f"Cancelled {mission.mission_id}.",
            mission_id=updated.mission_id,
            data={"mission": updated.to_dict()},
        )

    def _repeat(self, command: Command, conversation_id: str) -> CommandOutcome:
        messages = self.store.list_messages(conversation_id, limit=10)
        for message in reversed(messages):
            if message.role == "assistant" and message.content:
                return CommandOutcome(text=message.content)
        return CommandOutcome(text="There is nothing to repeat yet.")

    def _set_mute(self, conversation_id: str, muted: bool) -> CommandOutcome:
        self.store.set_preference(conversation_id, "speech_muted", muted)
        return CommandOutcome(
            text="Speech output is muted." if muted else "Speech output is on.",
            data={"speech_muted": muted},
        )

    def _mute(self, command: Command, conversation_id: str) -> CommandOutcome:
        return self._set_mute(conversation_id, True)

    def _unmute(self, command: Command, conversation_id: str) -> CommandOutcome:
        return self._set_mute(conversation_id, False)

    def _help(self, command: Command, conversation_id: str) -> CommandOutcome:
        return CommandOutcome(
            text=(
                "Deterministic commands (handled locally, no model call):\n"
                "/status · /queue (show queue) · /missions · /mission <id> · /tasks\n"
                "/pause [mission-id] · /resume [mission-id]\n"
                "/cancel [mission-id] confirm · /repeat · /mute · /unmute · /help\n"
                "Anything else is interpreted by the supervisor."
            )
        )


def command_kinds() -> list[str]:
    return [
        router.STATUS,
        router.LIST_MISSIONS,
        router.SHOW_MISSION,
        router.LIST_TASKS,
        router.SHOW_QUEUE,
        router.PAUSE_MISSION,
        router.RESUME_MISSION,
        router.CANCEL_MISSION,
        router.REPEAT,
        router.MUTE,
        router.UNMUTE,
        router.HELP,
    ]


__all__ = ["CommandOutcome", "CommandService", "OrchestratorError", "command_kinds"]
