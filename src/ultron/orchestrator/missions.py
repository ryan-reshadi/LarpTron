"""Mission service: lifecycle controls, approvals and mission-scoped tasks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ultron.orchestrator.models import (
    MISSION_TERMINAL,
    MessageState,
    Mission,
    MissionState,
    NotFound,
    OrchestratorError,
    Task,
    TaskState,
    ensure_mission_move,
    mission_scope_digest,
)
from ultron.orchestrator.notifications import (
    background_acknowledgement,
    ensure_terminal_notification,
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
        # The approval binds to the exact scope the user saw. A later change to
        # the goal, plan, criteria, project or risk is refused (see
        # ``ProposalApplier._update_mission``).
        approved = self.store.transition_mission(
            mission_id,
            MissionState.READY,
            reason="approved by the user",
            metadata={
                **mission.metadata,
                "approval": {
                    "digest": mission_scope_digest(mission),
                    "mission_revision": mission.revision,
                    "approved_at": _now(),
                    "approved_by": "user",
                },
            },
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
        if approved.conversation_id and self.store.get_conversation(
            approved.conversation_id
        ) is not None:
            self.store.add_message(
                approved.conversation_id,
                role="assistant",
                content=(
                    f"Approved mission {approved.mission_id}. "
                    + background_acknowledgement(approved)
                ),
                modality="system",
                state=MessageState.COMPLETED.value,
                mission_ids=[approved.mission_id],
            )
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
        ensure_terminal_notification(self.store, mission_id)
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
            ensure_terminal_notification(self.store, mission_id)
            return mission
        cancelled = self.store.transition_mission(
            mission_id, MissionState.CANCELLED, reason=reason
        )
        ensure_terminal_notification(self.store, mission_id)
        return cancelled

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
        """Queue the job that continues this mission from its current state.

        A resumed mission must not restart from the implementer when it had
        already submitted, integrated or reviewed a change; the recorded state
        decides the lane, never a generic "run" job.
        """
        if self._enqueue_hook is not None:
            self._enqueue_hook(mission, stage, delay)
            return
        lane, kind, payload = self._continuation(mission, stage=stage)
        dedupe = f"{kind}:{mission.mission_id}"
        if payload.get("change_id"):
            dedupe += f":{payload['change_id']}"
        self.store.enqueue(
            lane=lane,
            kind=kind,
            priority=mission.priority,
            mission_id=mission.mission_id,
            payload=payload,
            available_at=0.0 if delay <= 0 else _now() + delay,
            dedupe_key=dedupe,
        )

    def _continuation(
        self, mission: Mission, *, stage: str = "run"
    ) -> tuple[str, str, dict[str, Any]]:
        bet = self._cim_change(mission)
        state = MissionState(mission.state)
        change_id = str(mission.metadata.get("last_change") or "")
        raw_status = getattr(bet, "status", None) if bet is not None else None
        status = getattr(raw_status, "value", raw_status) or ""
        if state in {MissionState.ACCEPTANCE_PENDING, MissionState.REVIEW_PENDING}:
            return (
                "review",
                "review_mission",
                {"stage": "review", "change_id": change_id},
            )
        if state is MissionState.REVISION_REQUIRED:
            request = {}
            if bet is not None:
                request = dict(
                    getattr(bet, "validation", {}).get("last_revision_request") or {}
                )
            attempt = int(
                request.get("attempt")
                or getattr(getattr(bet, "proposal", None), "revision_attempt", 0)
                or 1
            )
            return (
                "implementation",
                "revise_change",
                {
                    "stage": "revise",
                    "change_id": change_id,
                    "attempt": attempt,
                    "mode": (
                        "conflict" if status == "revision_requested" else "post_review"
                    ),
                    "instructions": str(request.get("instructions") or ""),
                },
            )
        if state in {
            MissionState.INTEGRATION_PENDING,
            MissionState.IMPLEMENTATION_COMPLETE,
        } and change_id:
            return (
                "integration",
                "integrate",
                {"stage": "integrate", "change_id": change_id},
            )
        return "planning", "run_mission", {"stage": stage}

    def _cim_change(self, mission: Mission) -> Any:
        change_id = str(mission.metadata.get("last_change") or "")
        cim = getattr(self, "cim", None)
        if not change_id or cim is None:
            return None
        try:
            return cim.get(change_id)
        except Exception:  # noqa: BLE001 - an unknown change is not resumable here
            return None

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
