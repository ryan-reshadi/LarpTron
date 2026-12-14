"""Mission service: lifecycle controls, approvals and mission-scoped tasks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ultron.orchestrator.models import (
    MISSION_TERMINAL,
    Mission,
    MissionState,
    NotFound,
    OrchestratorError,
    Task,
    TaskState,
    ensure_mission_move,
)


@dataclass
class MissionSummary:
    mission: Mission
    tasks: list[Task]
    blockers: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mission": self.mission.to_dict(),
            "tasks": [task.to_dict() for task in self.tasks],
            "blockers": list(self.blockers),
        }


class MissionService:
    """Programmatic mission API. State changes go through the store's guard."""

    def __init__(self, store: Any, config: Any = None, *, enqueue: Any = None) -> None:
        self.store = store
        self.config = config
        self._enqueue_hook = enqueue

    # -- reads ----------------------------------------------------------
    def get(self, mission_id: str) -> Mission:
        mission = self.store.get_mission(mission_id)
        if mission is None:
            raise NotFound(f"no mission {mission_id}")
        return mission

    def list(
        self,
        *,
        state: str | None = None,
        states: Iterable[str] | None = None,
        conversation_id: str | None = None,
        limit: int = 50,
    ) -> list[Mission]:
        return self.store.list_missions(
            state=state, states=states, conversation_id=conversation_id, limit=limit
        )

    def tasks(self, mission_id: str) -> list[Task]:
        return self.store.list_tasks(mission_id=mission_id, limit=200)

    def active(self, conversation_id: str | None = None) -> list[Mission]:
        missions = self.store.list_missions(conversation_id=conversation_id, limit=100)
        return [
            mission
            for mission in missions
            if MissionState(mission.state) not in MISSION_TERMINAL
        ]

    def summary(self, mission_id: str) -> MissionSummary:
        mission = self.get(mission_id)
        tasks = self.tasks(mission_id)
        blockers: list[str] = []
        if mission.blocked_reason:
            blockers.append(mission.blocked_reason)
        pending = [
            task.task_id
            for task in tasks
            if TaskState(task.state) not in {TaskState.DONE, TaskState.CANCELLED}
        ]
        if pending:
            blockers.append(f"{len(pending)} task(s) not done")
        return MissionSummary(mission=mission, tasks=tasks, blockers=blockers)

    # -- controls -------------------------------------------------------
    def approve(self, mission_id: str) -> Mission:
        mission = self.get(mission_id)
        if MissionState(mission.state) is not MissionState.AWAITING_USER_APPROVAL:
            raise OrchestratorError(
                f"mission {mission_id} is {mission.state}; it is not waiting for "
                "approval"
            )
        approved = self.store.transition_mission(
            mission_id, MissionState.READY, reason="approved by the user"
        )
        self.store.append_audit(
            "mission_approved",
            actor="user",
            subject_type="mission",
            subject_id=mission_id,
            conversation_id=mission.conversation_id,
            mission_id=mission_id,
            message="approved",
        )
        self.enqueue_run(approved)
        return approved

    def reject(self, mission_id: str, reason: str = "rejected by the user") -> Mission:
        mission = self.get(mission_id)
        if MissionState(mission.state) is not MissionState.AWAITING_USER_APPROVAL:
            raise OrchestratorError(
                f"mission {mission_id} is {mission.state}; it is not waiting for "
                "approval"
            )
        rejected = self.store.transition_mission(
            mission_id, MissionState.REJECTED, reason=reason
        )
        self.store.append_audit(
            "mission_rejected",
            actor="user",
            subject_type="mission",
            subject_id=mission_id,
            conversation_id=mission.conversation_id,
            mission_id=mission_id,
            message=reason,
        )
        return rejected

    def pause(self, mission_id: str, reason: str = "paused") -> Mission:
        mission = self.get(mission_id)
        if MissionState(mission.state) in MISSION_TERMINAL:
            raise OrchestratorError(f"mission {mission_id} is {mission.state}")
        return self.store.transition_mission(
            mission_id, MissionState.PAUSED, reason=reason
        )

    def resume(self, mission_id: str) -> Mission:
        mission = self.get(mission_id)
        target = MissionState(mission.resume_state or MissionState.READY.value)
        if target in {MissionState.SCHEDULED, MissionState.RUNNING}:
            target = MissionState.READY
        resumed = self.store.transition_mission(mission_id, target)
        self.enqueue_run(resumed)
        return resumed

    def cancel(self, mission_id: str, reason: str = "cancelled") -> Mission:
        mission = self.get(mission_id)
        if MissionState(mission.state) in MISSION_TERMINAL:
            return mission
        return self.store.transition_mission(
            mission_id, MissionState.CANCELLED, reason=reason
        )

    def block(
        self,
        mission_id: str,
        state: MissionState,
        reason: str,
    ) -> Mission:
        if state not in {
            MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
            MissionState.BLOCKED_PERMISSION,
            MissionState.BLOCKED_RESOURCE,
            MissionState.NEEDS_CLARIFICATION,
        }:
            raise OrchestratorError(f"{state.value} is not a blocked state")
        mission = self.get(mission_id)
        if MissionState(mission.state) in MISSION_TERMINAL:
            return mission
        return self.store.transition_mission(mission_id, state, reason=reason)

    # -- dispatch -------------------------------------------------------
    def enqueue_run(
        self, mission: Mission, *, delay: float = 0.0, stage: str = "run"
    ) -> None:
        if self._enqueue_hook is not None:
            self._enqueue_hook(mission, stage, delay)
            return
        self.store.enqueue(
            lane="planning",
            kind="run_mission",
            priority=mission.priority,
            mission_id=mission.mission_id,
            payload={"stage": stage},
            available_at=0.0 if delay <= 0 else _now() + delay,
            dedupe_key=f"run:{mission.mission_id}",
        )

    # -- task helpers ---------------------------------------------------
    def set_task_state(self, task_id: str, state: TaskState) -> Task:
        return self.store.set_task_state(task_id, state)

    def complete_all_tasks(self, mission_id: str) -> list[Task]:
        done: list[Task] = []
        for task in self.tasks(mission_id):
            if TaskState(task.state) is TaskState.DONE:
                done.append(task)
                continue
            if TaskState(task.state) is TaskState.CANCELLED:
                continue
            done.append(self.store.set_task_state(task.task_id, TaskState.DONE))
        return done


def _now() -> float:
    import time

    return time.time()


def transition_is_legal(current: MissionState, target: MissionState) -> bool:
    try:
        ensure_mission_move(current, target)
        return True
    except OrchestratorError:
        return False


__all__ = [
    "MissionService",
    "MissionSummary",
    "transition_is_legal",
]
