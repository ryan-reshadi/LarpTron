"""Mission scheduler: lanes, concurrency, cancellation and the mission pipeline.

Six independent lanes run at once. Interactive work is never queued behind an
implementation mission. Each mission has its own workspace, cancellation token,
sessions and change proposals. The pipeline is:

    plan -> workspace -> implementer -> CIM submit -> integrate -> review -> accept

Every stage is a durable queue item, so a restart can resume or reconcile it.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from change_integration_manager import ChangeProposal, ChangeStatus, DuplicateChange
from change_integration_manager import InvalidProposal as CimInvalidProposal
from change_integration_manager import InvalidTransition as CimInvalidTransition
from ultron.orchestrator.cim_adapter import (
    ProjectRepositories,
    mirror_change,
)
from ultron.orchestrator.models import (
    LANE_BASE_PRIORITY,
    MISSION_BLOCKED,
    MISSION_TERMINAL,
    Lane,
    Mission,
    MissionState,
    OrchestratorError,
    PolicyViolation,
    QueueItem,
    TaskState,
    new_id,
)
from ultron.orchestrator.notifications import ensure_terminal_notification
from ultron.orchestrator.permissions import Permission
from ultron.orchestrator.proposals import Proposal, ProposalOperation
from ultron.orchestrator.providers import ProviderUnavailable
from ultron.orchestrator.review import (
    Reviewer,
    ReviewOutcome,
    accept,
    acceptance_checks,
)
from ultron.orchestrator.roles import IMPLEMENTER, REVIEWER, system_prompt
from ultron.orchestrator.runtime import CancellationToken, Cancelled
from ultron.orchestrator.sessions import SessionRunner
from ultron.orchestrator.workspace import WorkspaceError, WorkspaceManager

logger = logging.getLogger(__name__)

MAX_PROVIDER_BACKOFF = 900.0
PROVIDER_BACKOFF_STEP = 60.0
INTEGRATION_POLL = 5.0


@dataclass
class JobResult:
    handled: bool = True
    status: str = "done"
    detail: str = ""
    requeue_in: float | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    mission_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "handled": self.handled,
            "status": self.status,
            "detail": self.detail,
            "requeue_in": self.requeue_in,
            "mission_id": self.mission_id,
        }


class MissionScheduler:
    def __init__(
        self,
        *,
        store: Any,
        config: Any,
        conversations: Any,
        missions: Any,
        supervisor: Any,
        reviewer: Reviewer,
        sessions: SessionRunner,
        workspaces: WorkspaceManager,
        projects: ProjectRepositories,
        cim: Any,
    ) -> None:
        self.store = store
        self.config = config
        self.conversations = conversations
        self.missions = missions
        self.supervisor = supervisor
        self.reviewer = reviewer
        self.sessions = sessions
        self.workspaces = workspaces
        self.projects = projects
        self.cim = cim
        self.worker_id = f"sched-{new_id('w').split('-', 1)[1]}"
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._tokens: dict[str, CancellationToken] = {}
        self._lock = threading.RLock()
        self._started = False

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop.clear()
            for lane in Lane:
                count = int(self.config.lane_concurrency.get(lane.value, 1))
                for index in range(max(1, count)):
                    thread = threading.Thread(
                        target=self._lane_loop,
                        args=(lane,),
                        name=f"orchestrator-{lane.value}-{index}",
                        daemon=True,
                    )
                    thread.start()
                    self._threads.append(thread)

    def stop(self, timeout: float = 30.0) -> None:
        with self._lock:
            self._stop.set()
            threads, self._threads = self._threads, []
            self._started = False
        deadline = time.monotonic() + max(0.0, timeout)
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)

    @property
    def started(self) -> bool:
        return self._started

    def token_for(self, mission_id: str) -> CancellationToken:
        with self._lock:
            token = self._tokens.get(mission_id)
            if token is None:
                token = CancellationToken()
                self._tokens[mission_id] = token
            return token

    def cancel(self, mission_id: str) -> None:
        self.token_for(mission_id).cancel()
        self.store.append_audit(
            "mission_cancel_signal",
            actor="user",
            subject_type="mission",
            subject_id=mission_id,
            mission_id=mission_id,
            message="cancellation requested; no new tool or command will start",
        )

    def control(self, action: str, mission_id: str) -> None:
        """Hook used by the deterministic command service."""
        if action == "cancel":
            self.cancel(mission_id)
        elif action == "resume":
            with self._lock:
                token = self._tokens.pop(mission_id, None)
            if token is not None:
                token.cancel()
                # A fresh token is created on the next job.
                with self._lock:
                    self._tokens.pop(mission_id, None)

    # -- synchronous draining (tests, CLI) ------------------------------
    def drain(
        self,
        *,
        lanes: list[str] | None = None,
        limit: int = 500,
        run_kinds: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        wanted = lanes or [
            Lane.INTERACTIVE.value,
            Lane.PLANNING.value,
            Lane.IMPLEMENTATION.value,
            Lane.REVIEW.value,
            Lane.INTEGRATION.value,
            Lane.MAINTENANCE.value,
        ]
        processed: list[dict[str, Any]] = []
        for _ in range(max(1, limit)):
            item = self._claim_any(wanted)
            if item is None:
                break
            if run_kinds and item.kind not in run_kinds:
                self.store.finish_queue_item(item.id, status="queued")
                break
            processed.append(self._execute(item))
        return processed

    def _claim_any(self, lanes: list[str]) -> QueueItem | None:
        ready = [
            item for item in self.store.list_queue(limit=200) if item.status == "queued"
        ]
        ready.sort(key=lambda item: (-item.priority, item.created_at))
        for item in ready:
            if item.lane in lanes and item.available_at <= time.time():
                claimed = self.store.claim_next(item.lane, self.worker_id)
                if claimed is not None:
                    return claimed
        return None

    # -- worker loop ----------------------------------------------------
    def _lane_loop(self, lane: Lane) -> None:
        poll = float(getattr(self.config, "lane_poll_seconds", 0.25))
        while not self._stop.is_set():
            try:
                item = self.store.claim_next(lane.value, self.worker_id)
            except Exception:  # noqa: BLE001 - a closed store ends the loop
                logger.debug("lane %s cannot claim work", lane.value, exc_info=True)
                return
            if item is None:
                self._stop.wait(poll)
                continue
            self._execute(item)

    def _execute(self, item: QueueItem) -> dict[str, Any]:
        started = time.monotonic()
        try:
            result = self._dispatch(item)
        except Exception as exc:  # noqa: BLE001 - one job never kills a lane
            logger.exception("job %s (%s) failed", item.id, item.kind)
            result = JobResult(
                status="failed", detail=f"{type(exc).__name__}: {exc}"[:2000]
            )
        try:
            if isinstance(result, dict):
                result = JobResult(
                    status=str(result.get("status") or "done"),
                    detail=str(result.get("detail") or result.get("reason") or "")[
                        :2000
                    ],
                    requeue_in=result.get("requeue_in"),
                    payload=dict(result.get("payload") or {}),
                )
        except Exception:  # noqa: BLE001
            result = JobResult(status="done")
        if result.requeue_in is not None:
            self._requeue(item, result, started)
        else:
            self.store.finish_queue_item(
                item.id,
                status="done" if result.status not in {"failed", "error"} else "failed",
                error=result.detail,
            )
            if result.status in {"failed", "error"}:
                self.store.append_audit(
                    "job_failed",
                    actor="openultron",
                    subject_type="queue",
                    subject_id=item.id,
                    mission_id=item.mission_id,
                    message=result.detail[:2000],
                    data={"kind": item.kind, "lane": item.lane},
                )
        return {
            "job": item.id,
            "kind": item.kind,
            "lane": item.lane,
            "status": result.status,
            "detail": result.detail,
            "elapsed": time.monotonic() - started,
        }

    def _requeue(self, item: QueueItem, result: JobResult, started: float) -> None:
        self.store.finish_queue_item(item.id, status="done")
        delay = max(0.05, float(result.requeue_in or 1.0))
        payload = {**dict(item.payload), **dict(result.payload), "auto_retry": True}
        self.store.enqueue(
            lane=item.lane,
            kind=item.kind,
            priority=item.priority,
            mission_id=item.mission_id,
            task_id=item.task_id,
            payload=payload,
            available_at=time.time() + delay,
            dedupe_key=item.id,
        )
        self.store.append_audit(
            "job_requeued",
            actor="openultron",
            subject_type="queue",
            subject_id=item.id,
            mission_id=item.mission_id,
            message=result.detail[:1500] or "requeued",
            data={"retry_in": delay, "elapsed": time.monotonic() - started},
        )

    # -- dispatch -------------------------------------------------------
    def _dispatch(self, item: QueueItem) -> JobResult:
        if item.kind == "interpret_message":
            raw = self.conversations.process_job(item)
            if not isinstance(raw, dict):
                return JobResult()
            return JobResult(
                status=str(raw.get("status") or "done"),
                detail=str(raw.get("reason") or raw.get("error") or ""),
                requeue_in=raw.get("requeue_in"),
            )
        if item.kind == "run_mission":
            return self._run_mission(item)
        if item.kind == "integrate":
            return self._integrate(item)
        if item.kind == "review_mission":
            return self._review(item)
        if item.kind == "revise_change":
            return self._revise(item)
        return JobResult(handled=False, status="skipped", detail="unknown job kind")

    # -- helpers --------------------------------------------------------
    def _mission_of(self, item: QueueItem) -> Mission | None:
        mission_id = item.mission_id or str(item.payload.get("mission_id") or "")
        if not mission_id:
            return None
        return self.store.get_mission(mission_id)

    def _skippable(self, mission: Mission, *, allow_blocked_retry: bool = True) -> str:
        state = MissionState(mission.state)
        if state in MISSION_TERMINAL:
            return f"mission is {mission.state}"
        if state is MissionState.PAUSED:
            return "mission is paused"
        if state is MissionState.AWAITING_USER_APPROVAL:
            return "mission waits for approval"
        if state in MISSION_BLOCKED:
            return "mission is blocked"
        return ""

    def _block_provider(
        self, mission: Mission, item: QueueItem, reason: str
    ) -> JobResult:
        attempt = int(item.payload.get("provider_attempt") or 0)
        delay = min(PROVIDER_BACKOFF_STEP * (attempt + 1), MAX_PROVIDER_BACKOFF)
        if MissionState(mission.state) not in MISSION_BLOCKED:
            try:
                self.store.transition_mission(
                    mission.mission_id,
                    MissionState.BLOCKED_PROVIDER_UNAVAILABLE,
                    reason=reason[:2000],
                )
            except OrchestratorError:
                pass
        self.store.append_audit(
            "provider_blocked",
            actor="policy",
            subject_type="mission",
            subject_id=mission.mission_id,
            conversation_id=mission.conversation_id,
            mission_id=mission.mission_id,
            message=reason[:2000],
            data={"retry_in": delay, "attempt": attempt + 1},
        )
        return JobResult(
            status="blocked_provider_unavailable",
            detail=reason,
            requeue_in=delay,
            payload={"provider_attempt": attempt + 1},
        )

    def _resume_blocked(self, mission: Mission) -> Mission:
        """A queued retry may continue a mission that was blocked on a provider."""
        if MissionState(mission.state) is not MissionState.BLOCKED_PROVIDER_UNAVAILABLE:
            return mission
        target = MissionState(mission.resume_state or MissionState.READY.value)
        if target in {MissionState.SCHEDULED, MissionState.RUNNING}:
            target = MissionState.READY
        try:
            return self.store.transition_mission(mission.mission_id, target)
        except OrchestratorError:
            return mission

    def _enqueue(
        self,
        mission: Mission,
        *,
        lane: str,
        kind: str,
        stage: str = "",
        delay: float = 0.0,
        payload: Mapping[str, Any] | None = None,
        key_suffix: str = "",
    ) -> None:
        body = {"stage": stage or kind, **dict(payload or {})}
        dedupe = f"{kind}:{mission.mission_id}{key_suffix}"
        self.store.enqueue(
            lane=lane,
            kind=kind,
            priority=max(LANE_BASE_PRIORITY.get(Lane(lane), 0), mission.priority),
            mission_id=mission.mission_id,
            payload=body,
            available_at=time.time() + delay if delay else 0.0,
            dedupe_key=dedupe,
        )

    def _project_key(self, mission: Mission) -> str:
        return self.projects.register(mission.project_path)

    # -- plan -> workspace -> implementer -------------------------------
    def _run_mission(self, item: QueueItem) -> JobResult:
        mission = self._mission_of(item)
        if mission is None:
            return JobResult(status="skipped", detail="no mission")
        state = MissionState(mission.state)
        if state in MISSION_BLOCKED and item.payload.get("auto_retry"):
            mission = self._resume_blocked(mission)
            state = MissionState(mission.state)
        reason = self._skippable(mission)
        if reason:
            return JobResult(status="skipped", detail=reason)
        if state in {
            MissionState.IMPLEMENTATION_COMPLETE,
            MissionState.INTEGRATION_PENDING,
        }:
            self._enqueue(mission, lane="integration", kind="integrate")
            return JobResult(status="redispatched", detail="already implemented")
        if state in {MissionState.ACCEPTANCE_PENDING, MissionState.REVIEW_PENDING}:
            change_id = self._change_id_of(mission, item)
            if change_id:
                self._enqueue(
                    mission,
                    lane="review",
                    kind="review_mission",
                    payload={"change_id": change_id},
                    key_suffix=f":{change_id}",
                )
                return JobResult(
                    status="redispatched", detail="already integrated; review continues"
                )
        # A crash between submission and integration must not run the
        # implementer again: the change already exists, so integration resumes.
        submitted = self._already_submitted(mission)
        if submitted is not None and state in {
            MissionState.READY,
            MissionState.SCHEDULED,
            MissionState.RUNNING,
            MissionState.PLANNING,
        }:
            try:
                mission = self.store.transition_mission(
                    mission.mission_id,
                    MissionState.IMPLEMENTATION_COMPLETE,
                    reason="a submitted change was recovered",
                )
            except OrchestratorError:
                mission = self.store.require_mission(mission.mission_id)
            self._enqueue(
                mission,
                lane="integration",
                kind="integrate",
                payload={"change_id": submitted.change_id},
                key_suffix=f":{submitted.change_id}",
            )
            self.store.append_audit(
                "mission_resumed_before_integration",
                actor="openultron",
                subject_type="mission",
                subject_id=mission.mission_id,
                mission_id=mission.mission_id,
                message=f"change {submitted.change_id} already submitted",
            )
            return JobResult(
                status="redispatched",
                detail="a submitted change already exists; integration continues",
            )
        token = self.token_for(mission.mission_id)
        if token.cancelled:
            return JobResult(status="skipped", detail="cancelled")
        if not mission.project_path:
            self.store.transition_mission(
                mission.mission_id,
                MissionState.BLOCKED_PERMISSION,
                reason="the mission has no project path",
            )
            return JobResult(status="blocked_permission", detail="no project path")

        if not mission.plan:
            planned = self._plan(mission, item, token)
            if planned is not None:
                return planned
            mission = self.store.require_mission(mission.mission_id)
            token = self.token_for(mission.mission_id)

        workspace = self._ensure_workspace(mission)
        if isinstance(workspace, JobResult):
            return workspace
        if state in {MissionState.READY, MissionState.PLANNING}:
            mission = self.store.transition_mission(
                mission.mission_id, MissionState.SCHEDULED
            )
        if MissionState(mission.state) in {MissionState.SCHEDULED, MissionState.READY}:
            mission = self.store.transition_mission(
                mission.mission_id, MissionState.RUNNING
            )
        if MissionState(mission.state) is not MissionState.RUNNING:
            return JobResult(status="skipped", detail=f"mission is {mission.state}")
        self.store.record_checkpoint(
            mission.mission_id,
            "workspace_ready",
            {"workspace": workspace, "base_revision": mission.base_revision},
        )
        self._require(mission, IMPLEMENTER, Permission.WRITE_WORKSPACE)
        self._set_tasks(mission, TaskState.IN_PROGRESS)
        prompt = self._implementer_prompt(mission)
        try:
            run = self.sessions.run(
                IMPLEMENTER,
                prompt=prompt,
                system=system_prompt(IMPLEMENTER),
                mission_id=mission.mission_id,
                conversation_id=mission.conversation_id,
                workspace=workspace,
                token=token,
                purpose="implementer.implementation",
            )
        except Cancelled:
            return JobResult(status="skipped", detail="cancelled")
        except ProviderUnavailable as exc:
            return self._block_provider(mission, item, str(exc))
        if token.cancelled:
            return JobResult(status="skipped", detail="cancelled after the run")
        return self._submit_change(mission, workspace, run.text, run.session_id)

    def _plan(
        self, mission: Mission, item: QueueItem, token: CancellationToken
    ) -> JobResult | None:
        if self.supervisor is None:
            return self._block_provider(
                mission, item, "no supervisor is configured to plan the mission"
            )
        try:
            mission = self.store.transition_mission(
                mission.mission_id, MissionState.PLANNING
            )
        except OrchestratorError:
            pass
        try:
            result = self.supervisor.plan(
                mission.goal,
                mission_id=mission.mission_id,
                conversation_id=mission.conversation_id,
                token=token,
            )
        except ProviderUnavailable as exc:
            return self._block_provider(mission, item, str(exc))
        except OrchestratorError as exc:
            self.store.transition_mission(
                mission.mission_id, MissionState.FAILED, reason=str(exc)[:2000]
            )
            self._notify_terminal(mission.mission_id)
            return JobResult(status="failed", detail=str(exc))
        proposal: Proposal = result.proposal
        if proposal.operation is not ProposalOperation.CREATE_MISSION:
            self.store.transition_mission(
                mission.mission_id,
                MissionState.FAILED,
                reason="the planning reply did not propose a mission plan",
            )
            self._notify_terminal(mission.mission_id)
            return JobResult(
                status="failed", detail="planning reply was not a mission plan"
            )
        draft = proposal.mission
        if draft is None:
            return JobResult(status="failed", detail="planning reply had no mission")
        plan = [step.to_dict() for step in draft.plan]
        self.store.update_mission_fields(
            mission.mission_id,
            {
                "plan": plan,
                "acceptance_criteria": draft.acceptance_criteria
                or mission.acceptance_criteria,
            },
        )
        previous: list[str] = []
        for step in draft.plan:
            task = self.store.create_task(
                title=step.title,
                description=step.description,
                conversation_id=mission.conversation_id,
                mission_id=mission.mission_id,
                priority=mission.priority,
                dependencies=previous,
            )
            previous = [task.task_id]
        self.store.transition_mission(mission.mission_id, MissionState.READY)
        self.store.append_audit(
            "mission_planned",
            actor=f"model:{result.model}",
            subject_type="mission",
            subject_id=mission.mission_id,
            mission_id=mission.mission_id,
            message=f"{len(draft.plan)} step(s)",
        )
        return None

    def _ensure_workspace(self, mission: Mission) -> str | JobResult:
        if mission.workspace_id and self.workspaces.exists(mission.workspace_id):
            return mission.workspace_id
        if not mission.project_path:
            return JobResult(status="blocked_permission", detail="no project path")
        try:
            info = self.workspaces.create(mission.mission_id, mission.project_path)
        except PolicyViolation as exc:
            self.store.transition_mission(
                mission.mission_id,
                MissionState.BLOCKED_PERMISSION,
                reason=str(exc)[:2000],
            )
            return JobResult(status="blocked_permission", detail=str(exc))
        except WorkspaceError as exc:
            self.store.transition_mission(
                mission.mission_id,
                MissionState.FAILED,
                reason=str(exc)[:2000],
            )
            self._notify_terminal(mission.mission_id)
            return JobResult(status="failed", detail=str(exc))
        history = list(mission.metadata.get("workspaces") or [])
        history.append(info.to_dict())
        self.store.update_mission_fields(
            mission.mission_id,
            {
                "workspace_id": info.path,
                "base_revision": info.base_revision,
            },
        )
        self._merge_metadata(mission.mission_id, {"workspaces": history})
        self.store.append_audit(
            "workspace_created",
            actor="openultron",
            subject_type="workspace",
            subject_id=info.workspace_id,
            mission_id=mission.mission_id,
            message=info.path,
            data={"base_revision": info.base_revision, "branch": info.branch},
        )
        return info.path

    def _merge_metadata(self, mission_id: str, updates: dict[str, Any]) -> Mission:
        """Merge mission metadata on a fresh read so concurrent writers are kept."""
        current = self.store.require_mission(mission_id)
        return self.store.update_mission_fields(
            mission_id, {"metadata": {**current.metadata, **updates}}
        )

    def _require(self, mission: Mission, role: str, permission: Permission) -> None:
        """Refuse a role action outside its permission tier, and record it."""
        policy = getattr(self, "permissions", None)
        if policy is None:
            return
        decision = policy.decide(role, permission)
        self.store.append_audit(
            "permission_checked",
            actor="openultron",
            subject_type="mission",
            subject_id=mission.mission_id,
            mission_id=mission.mission_id,
            message=decision.reason,
            data=decision.to_dict(),
        )
        if not decision.allowed:
            raise PolicyViolation(decision.reason)

    def _set_tasks(self, mission: Mission, state: TaskState) -> None:
        for task in self.store.list_tasks(mission_id=mission.mission_id, limit=200):
            if TaskState(task.state) in {TaskState.DONE, TaskState.CANCELLED}:
                continue
            if task.state == state.value:
                continue
            try:
                self.store.set_task_state(task.task_id, state)
            except OrchestratorError:
                continue

    def _implementer_prompt(
        self, mission: Mission, *, revision_instructions: str = ""
    ) -> str:
        tasks = self.store.list_tasks(mission_id=mission.mission_id, limit=100)
        task_lines = (
            "\n".join(
                f"- {task.task_id} ({task.state}): {task.title}"
                + (f" — {task.description}" if task.description else "")
                for task in tasks
            )
            or "(no separate tasks)"
        )
        steps = (
            "\n".join(
                f"{index + 1}. {step.get('title', '')}"
                + (f" — {step.get('description')}" if step.get("description") else "")
                for index, step in enumerate(mission.plan)
            )
            or "(the plan is the goal itself)"
        )
        checks = (
            "\n".join(
                f"- {command}" for command in getattr(self.config, "project_checks", [])
            )
            or "(no project check command is configured)"
        )
        parts = [
            f"Mission {mission.mission_id} in an isolated Git worktree.",
            f"Goal: {mission.goal}",
            "",
            "Plan:",
            steps,
            "",
            "Mission tasks:",
            task_lines,
            "",
            "Acceptance criteria:",
            "\n".join(f"- {item}" for item in mission.acceptance_criteria)
            or "(none recorded)",
            "",
            "Project checks (run these before you finish):",
            checks,
            "",
            f"Work only inside {mission.workspace_id}.",
            "The canonical project is at "
            f"{mission.project_path} and must not be edited from here.",
        ]
        if revision_instructions:
            parts.extend(
                [
                    "",
                    "Revision request (the previous proposal was not accepted):",
                    revision_instructions,
                    "",
                    "Work from the current accepted revision. Produce a fresh, "
                    "different change that keeps accepted behavior intact.",
                ]
            )
        return "\n".join(parts)[: int(getattr(self.config, "max_prompt_chars", 24000))]

    def _submit_change(
        self,
        mission: Mission,
        workspace: str,
        summary: Any,
        session_id: str,
        *,
        change_id: str = "",
        mode: str = "submit",
    ) -> JobResult:
        base = mission.base_revision or ""
        summary = str(summary)
        try:
            files = self.workspaces.changed_files(workspace, base)
            if not files:
                return self._fail_mission(
                    mission, "the implementer made no change in the workspace"
                )
            patch = self.workspaces.diff(workspace, base)
        except WorkspaceError as exc:
            return self._fail_mission(mission, str(exc))
        project = self._project_key(mission)
        attempt = int(mission.metadata.get("change_attempt") or 0) + 1
        change_id = change_id or f"change-{mission.mission_id}-{attempt}"
        tasks = self.store.list_tasks(mission_id=mission.mission_id, limit=50)
        proposal = ChangeProposal.from_mapping(
            {
                "change_id": change_id,
                "project_id": project,
                "mission_id": mission.mission_id,
                "task_id": tasks[0].task_id if tasks else "",
                "origin_agent_id": f"implementer-{mission.mission_id}",
                "workspace_id": f"ws-{mission.mission_id}",
                "base_revision": base,
                "changed_files": files,
                "patch": patch,
                "summary": summary[-4000:],
                "acceptance_criteria": list(mission.acceptance_criteria),
                "metadata": {
                    "session_id": session_id,
                    "workspace_path": workspace,
                    "mode": mode,
                },
            }
        )
        try:
            if mode == "revision":
                record = self.cim.submit_revision(change_id, proposal)
            else:
                record = self.cim.submit(proposal)
        except DuplicateChange:
            # Either this change id is already known, or the same patch was
            # integrated under another id after a crash. Resume that record
            # instead of failing the mission or integrating twice.
            record = self._change_by_patch(project, patch, change_id)
            if record is None:
                return self._fail_mission(
                    mission,
                    f"change {change_id} was refused as a duplicate and no "
                    "matching change exists to resume",
                )
            self.store.append_audit(
                "change_deduplicated",
                actor="openultron",
                subject_type="change",
                subject_id=record.change_id,
                mission_id=mission.mission_id,
                message="an identical patch already exists; resuming it",
            )
            change_id = record.change_id
        except (CimInvalidProposal, CimInvalidTransition) as exc:
            return self._fail_mission(
                mission, f"the change proposal was refused: {exc}"
            )
        mirror_change(self.store, record)
        self.store.update_mission_fields(
            mission.mission_id,
            {},
        )
        self._merge_metadata(
            mission.mission_id,
            {
                "change_attempt": attempt,
                "change_ids": [
                    *[
                        item
                        for item in mission.metadata.get("change_ids") or []
                        if item != change_id
                    ],
                    change_id,
                ],
                "last_change": change_id,
            },
        )
        current = self.store.require_mission(mission.mission_id)
        if MissionState(current.state) is MissionState.RUNNING:
            current = self.store.transition_mission(
                mission.mission_id, MissionState.IMPLEMENTATION_COMPLETE
            )
        if MissionState(current.state) in {
            MissionState.IMPLEMENTATION_COMPLETE,
            MissionState.REVISION_REQUIRED,
            MissionState.ACCEPTANCE_PENDING,
            MissionState.REVIEW_PENDING,
        }:
            try:
                current = self.store.transition_mission(
                    mission.mission_id, MissionState.INTEGRATION_PENDING
                )
            except OrchestratorError:
                current = self.store.require_mission(mission.mission_id)
        self.store.append_audit(
            "change_submitted",
            actor="openultron",
            subject_type="change",
            subject_id=change_id,
            mission_id=mission.mission_id,
            message=f"{len(files)} file(s)",
            data={"files": files, "base_revision": base},
        )
        self.store.record_checkpoint(
            mission.mission_id,
            "change_submitted",
            {"change_id": change_id, "files": files},
        )
        self._enqueue(
            current,
            lane="integration",
            kind="integrate",
            payload={"change_id": change_id},
            key_suffix=f":{change_id}",
        )
        return JobResult(
            status="submitted", detail=change_id, mission_id=mission.mission_id
        )

    def _notify_terminal(self, mission_id: str) -> None:
        try:
            ensure_terminal_notification(self.store, mission_id)
        except Exception:  # noqa: BLE001 - a notice never kills a job
            logger.exception(
                "could not publish completion notification for %s", mission_id
            )

    def _fail_mission(self, mission: Mission, reason: str) -> JobResult:
        try:
            self.store.transition_mission(
                mission.mission_id, MissionState.FAILED, reason=reason[:2000]
            )
        except OrchestratorError:
            pass
        self.store.append_audit(
            "mission_failed",
            actor="openultron",
            subject_type="mission",
            subject_id=mission.mission_id,
            mission_id=mission.mission_id,
            message=reason[:2000],
        )
        self._notify_terminal(mission.mission_id)
        return JobResult(status="failed", detail=reason, mission_id=mission.mission_id)

    # -- integration ----------------------------------------------------
    def _change_by_patch(
        self, project: str, patch: str, change_id: str
    ) -> Any:
        """Find a change that already carries this patch, or this change id."""
        try:
            return self.cim.get(change_id)
        except Exception:  # noqa: BLE001 - the id may be new after a restart
            pass
        digest = hashlib.sha256(patch.encode("utf-8", "replace")).hexdigest()
        try:
            candidates = self.cim.list(
                project_id=project,
                statuses=[ChangeStatus.INTEGRATED.value],
                limit=500,
            )
        except Exception:  # noqa: BLE001 - no readable history means no resume
            return None
        for candidate in candidates:
            candidate_digest = hashlib.sha256(
                candidate.proposal.patch.encode("utf-8", "replace")
            ).hexdigest()
            if candidate_digest == digest:
                return candidate
        return None

    def _already_submitted(self, mission: Mission) -> Any:
        """The change this mission already handed to the CIM, if still usable."""
        change_id = str(mission.metadata.get("last_change") or "")
        if not change_id:
            return None
        try:
            record = self.cim.get(change_id)
        except Exception:  # noqa: BLE001
            return None
        if record.status in {
            ChangeStatus.FAILED,
            ChangeStatus.REJECTED,
            ChangeStatus.CANCELLED,
            ChangeStatus.ESCALATED,
            ChangeStatus.REVISION_REQUESTED,
            ChangeStatus.REVISION_IN_PROGRESS,
        }:
            return None
        return record

    def _change_id_of(self, mission: Mission, item: QueueItem) -> str:
        direct = str(item.payload.get("change_id") or "")
        if direct:
            return direct
        changes = self.store.list_changes(mission_id=mission.mission_id, limit=10)
        if changes:
            return changes[0].change_id
        return str(mission.metadata.get("last_change") or "")

    def _integrate(self, item: QueueItem) -> JobResult:
        mission = self._mission_of(item)
        if mission is None:
            return JobResult(status="skipped", detail="no mission")
        reason = self._skippable(mission)
        if reason:
            return JobResult(status="skipped", detail=reason)
        if MissionState(mission.state) is MissionState.BLOCKED_PROVIDER_UNAVAILABLE:
            if item.payload.get("auto_retry"):
                mission = self._resume_blocked(mission)
            else:
                return JobResult(status="skipped", detail="mission is blocked")
        change_id = self._change_id_of(mission, item)
        if not change_id:
            return self._fail_mission(mission, "the mission has no change proposal")
        project = self._project_key(mission)
        try:
            record = self.cim.get(change_id)
        except Exception:  # noqa: BLE001 - an unknown change is a real failure
            return self._fail_mission(
                mission, f"change {change_id} is not known to the CIM"
            )
        if record.status in {
            ChangeStatus.QUEUED,
            ChangeStatus.REVALIDATING,
            ChangeStatus.CHECKING,
            ChangeStatus.TESTING,
            ChangeStatus.REVIEW_PENDING,
            ChangeStatus.INTEGRATING,
        }:
            try:
                self.cim.process_queue(project, limit=1)
            except Exception as exc:  # noqa: BLE001
                return JobResult(
                    status="error",
                    detail=f"integration failed: {exc}",
                    requeue_in=INTEGRATION_POLL,
                )
            record = self.cim.get(change_id)
        mirror_change(self.store, record)
        mission = self.store.require_mission(mission.mission_id)
        status = record.status
        if (
            status is ChangeStatus.INTEGRATED
            and MissionState(mission.state) is MissionState.REVISION_REQUIRED
        ):
            # The integrated change was reverted after a failed review; review
            # it again would inspect work that is no longer accepted.
            review = dict(mission.result.get("review") or {})
            findings = "\n".join(
                f"- {item.get('issue')}: {item.get('required_change')}"
                for item in review.get("findings") or []
            ) or str(review.get("summary") or "the reviewer requires changes")
            attempt = int(mission.metadata.get("review_revisions") or 1)
            self.store.enqueue(
                lane="implementation",
                kind="revise_change",
                priority=mission.priority,
                mission_id=mission.mission_id,
                payload={
                    "mode": "post_review",
                    "change_id": change_id,
                    "attempt": attempt,
                    "instructions": findings,
                },
                dedupe_key=f"revise_change:{mission.mission_id}:review:{attempt}",
            )
            return JobResult(
                status="revision_required",
                detail="the change was reverted; a revision is expected",
                mission_id=mission.mission_id,
            )
        if (
            status is ChangeStatus.REVISION_REQUESTED
            and MissionState(mission.state) is MissionState.REVISION_REQUIRED
        ):
            request = dict(record.validation.get("last_revision_request") or {})
            attempt = int(
                request.get("attempt") or record.proposal.revision_attempt or 1
            )
            self.store.enqueue(
                lane="implementation",
                kind="revise_change",
                priority=mission.priority,
                mission_id=mission.mission_id,
                payload={
                    "mode": "conflict",
                    "change_id": change_id,
                    "attempt": attempt,
                    "instructions": str(request.get("instructions") or ""),
                },
                dedupe_key=f"revise:{change_id}:{attempt}",
            )
            return JobResult(
                status="revision_required",
                detail="the change still needs a revision",
                mission_id=mission.mission_id,
            )
        if status is ChangeStatus.INTEGRATED:
            self.store.append_audit(
                "change_integrated",
                actor="cim",
                subject_type="change",
                subject_id=change_id,
                mission_id=mission.mission_id,
                message=record.integration_revision[:12],
                data={"revision": record.integration_revision},
            )
            self.store.record_checkpoint(
                mission.mission_id,
                "integrated",
                {
                    "change_id": change_id,
                    "revision": record.integration_revision,
                },
            )
            if MissionState(mission.state) is MissionState.INTEGRATION_PENDING:
                self.store.transition_mission(
                    mission.mission_id, MissionState.ACCEPTANCE_PENDING
                )
            mission = self.store.require_mission(mission.mission_id)
            self._enqueue(
                mission,
                lane="review",
                kind="review_mission",
                payload={"change_id": change_id},
                key_suffix=f":{change_id}",
            )
            return JobResult(
                status="integrated", detail=change_id, mission_id=mission.mission_id
            )
        if status in {ChangeStatus.CONFLICTED, ChangeStatus.REVISION_REQUESTED}:
            if MissionState(mission.state) is MissionState.INTEGRATION_PENDING:
                self.store.transition_mission(
                    mission.mission_id,
                    MissionState.REVISION_REQUIRED,
                    reason=record.reason or "the change conflicts with accepted state",
                )
            self.store.append_audit(
                "change_conflicted",
                actor="cim",
                subject_type="change",
                subject_id=change_id,
                mission_id=mission.mission_id,
                message=record.conflict.detail[:1500],
                data=record.conflict.to_dict(),
            )
            return JobResult(status="conflicted", detail=change_id)
        if status in {ChangeStatus.ESCALATED, ChangeStatus.REJECTED}:
            self.store.transition_mission(
                mission.mission_id,
                MissionState.REJECTED,
                reason=record.reason or f"the change was {status.value}",
            )
            self._notify_terminal(mission.mission_id)
            return JobResult(status=status.value, detail=change_id)
        if status is ChangeStatus.FAILED:
            return self._fail_mission(
                mission, record.reason or "the change failed integration"
            )
        if status is ChangeStatus.CANCELLED:
            self.store.transition_mission(
                mission.mission_id, MissionState.CANCELLED, reason="change cancelled"
            )
            self._notify_terminal(mission.mission_id)
            return JobResult(status="cancelled", detail=change_id)
        return JobResult(
            status="waiting", detail=status.value, requeue_in=INTEGRATION_POLL
        )

    # -- review and acceptance ------------------------------------------
    def _integrated_diff(self, mission: Mission, record: Any) -> str:
        base = str(record.validation.get("integrated_base") or "") or (
            record.proposal.base_revision
        )
        revision = record.integration_revision
        if not base or not revision:
            return record.proposal.patch
        try:
            return self.cim.repository.diff(self._project_key(mission), base, revision)
        except Exception:  # noqa: BLE001 - the patch is still evidence
            return record.proposal.patch

    def _review(self, item: QueueItem) -> JobResult:
        mission = self._mission_of(item)
        if mission is None:
            return JobResult(status="skipped", detail="no mission")
        if MissionState(
            mission.state
        ) is MissionState.BLOCKED_PROVIDER_UNAVAILABLE and item.payload.get(
            "auto_retry"
        ):
            mission = self._resume_blocked(mission)
        reason = self._skippable(mission)
        if reason:
            return JobResult(status="skipped", detail=reason)
        change_id = self._change_id_of(mission, item)
        try:
            record = self.cim.get(change_id)
        except Exception:  # noqa: BLE001
            return self._fail_mission(mission, f"change {change_id} is unknown")
        if record.status is not ChangeStatus.INTEGRATED:
            self._enqueue(
                mission,
                lane="integration",
                kind="integrate",
                payload={"change_id": change_id},
                key_suffix=f":{change_id}",
            )
            return JobResult(status="redispatched", detail=record.status.value)
        if MissionState(mission.state) is not MissionState.ACCEPTANCE_PENDING:
            if MissionState(mission.state) in {
                MissionState.INTEGRATION_PENDING,
                MissionState.IMPLEMENTATION_COMPLETE,
                MissionState.REVIEW_PENDING,
            }:
                try:
                    mission = self.store.transition_mission(
                        mission.mission_id, MissionState.ACCEPTANCE_PENDING
                    )
                except OrchestratorError:
                    mission = self.store.require_mission(mission.mission_id)
            else:
                return JobResult(status="skipped", detail=f"mission is {mission.state}")
        self._require(mission, REVIEWER, Permission.READ_PROJECT)
        evidence = [item.to_dict() for item in record.proposal.test_evidence]
        try:
            review = self.reviewer.review(
                mission=mission,
                diff=self._integrated_diff(mission, record),
                evidence=evidence,
                change_summary=record.proposal.summary,
                token=self.token_for(mission.mission_id),
            )
        except Cancelled:
            return JobResult(status="skipped", detail="cancelled")
        except ProviderUnavailable as exc:
            return self._block_provider(mission, item, str(exc))
        self.store.append_audit(
            "review_completed",
            actor=f"model:{review.model}",
            subject_type="mission",
            subject_id=mission.mission_id,
            mission_id=mission.mission_id,
            message=review.verdict,
            data=review.to_dict(),
        )
        self.store.update_mission_fields(
            mission.mission_id,
            {"result": {**mission.result, "review": review.to_dict()}},
        )
        if review.passed:
            return self._accept(mission, record, review)
        if review.verdict == "revise":
            return self._post_review_revision(mission, record, review)
        self.store.transition_mission(
            mission.mission_id,
            MissionState.REJECTED,
            reason=review.summary or "the reviewer escalated the change",
        )
        self._notify_terminal(mission.mission_id)
        return JobResult(
            status="escalated", detail=review.summary, mission_id=mission.mission_id
        )

    def _accept(
        self, mission: Mission, record: Any, review: ReviewOutcome
    ) -> JobResult:
        self._set_tasks(mission, TaskState.DONE)
        checks = acceptance_checks(
            self.store,
            self.store.require_mission(mission.mission_id),
            change=record,
            review=review,
            require_review=bool(getattr(self.config, "require_review", True)),
        )
        passed = [check for check in checks if check.passed]
        self.store.append_audit(
            "acceptance_checked",
            actor="openultron",
            subject_type="mission",
            subject_id=mission.mission_id,
            mission_id=mission.mission_id,
            message=f"{len(passed)}/{len(checks)} checks passed",
            data={"checks": [check.to_dict() for check in checks]},
        )
        failed = [check for check in checks if not check.passed]
        if failed:
            reason = "; ".join(f"{check.name}: {check.detail}" for check in failed)
            return self._fail_mission(mission, f"acceptance blocked: {reason}")
        try:
            accepted = accept(
                self.store,
                self.store.require_mission(mission.mission_id),
                checks=checks,
                change=record,
                review=review,
            )
        except OrchestratorError as exc:
            return self._fail_mission(mission, str(exc))
        self.store.record_checkpoint(
            accepted.mission_id,
            "accepted",
            {"change_id": getattr(record, "change_id", "")},
        )
        return JobResult(
            status="accepted",
            detail=accepted.mission_id,
            mission_id=accepted.mission_id,
        )

    def _post_review_revision(
        self, mission: Mission, record: Any, review: ReviewOutcome
    ) -> JobResult:
        revisions = int(mission.metadata.get("review_revisions") or 0)
        limit = int(getattr(self.config, "max_conflict_revisions", 3))
        findings = (
            "\n".join(
                f"- {item.get('issue')}: {item.get('required_change')} "
                f"({item.get('evidence')})"
                for item in review.findings
            )
            or review.summary
        )
        if revisions >= limit:
            self.store.transition_mission(
                mission.mission_id,
                MissionState.REJECTED,
                reason="the reviewer still requires changes after "
                f"{revisions} revision(s): {findings[:800]}",
            )
            self._notify_terminal(mission.mission_id)
            return JobResult(
                status="rejected",
                detail="review revision limit reached",
                mission_id=mission.mission_id,
            )
        project = self._project_key(mission)
        rolled_back = ""
        try:
            rolled_back = self.cim.repository.revert(
                project,
                record.integration_revision,
                f"Revert {record.change_id} after a failed review",
            )
        except Exception as exc:  # noqa: BLE001 - keep the evidence
            self.store.append_audit(
                "revert_failed",
                actor="openultron",
                subject_type="change",
                subject_id=record.change_id,
                mission_id=mission.mission_id,
                message=str(exc)[:1500],
            )
            return self._fail_mission(
                mission,
                "the integrated change failed review and could not be reverted "
                f"automatically: {exc}",
            )
        self.store.append_audit(
            "change_reverted",
            actor="openultron",
            subject_type="change",
            subject_id=record.change_id,
            mission_id=mission.mission_id,
            message=f"reverted into {rolled_back[:12]}",
            data={"revision": rolled_back, "review": review.to_dict()},
        )
        self.store.update_mission_fields(
            mission.mission_id,
            {},
        )
        self._merge_metadata(mission.mission_id, {"review_revisions": revisions + 1})
        self.store.transition_mission(
            mission.mission_id,
            MissionState.REVISION_REQUIRED,
            reason="the reviewer requires changes",
        )
        self._enqueue(
            self.store.require_mission(mission.mission_id),
            lane="implementation",
            kind="revise_change",
            payload={
                "mode": "post_review",
                "change_id": record.change_id,
                "attempt": revisions + 1,
                "instructions": (
                    "An independent review found problems in the integrated "
                    "change. The change was reverted. Address each finding:\n"
                    + findings
                ),
            },
            key_suffix=f":review:{revisions + 1}",
        )
        return JobResult(
            status="revision_required",
            detail="post-integration review requested a revision",
            mission_id=mission.mission_id,
        )

    # -- revision -------------------------------------------------------
    def _revise(self, item: QueueItem) -> JobResult:
        mission = self._mission_of(item)
        if mission is None:
            return JobResult(status="skipped", detail="no mission")
        reason = self._skippable(mission)
        if reason:
            return JobResult(status="skipped", detail=reason)
        mode = str(item.payload.get("mode") or "conflict")
        change_id = str(item.payload.get("change_id") or "")
        instructions = str(item.payload.get("instructions") or "")
        attempt = int(item.payload.get("attempt") or 1)
        if not mission.project_path:
            return self._fail_mission(mission, "the mission has no project path")
        token = self.token_for(mission.mission_id)
        if token.cancelled:
            return JobResult(status="skipped", detail="cancelled")
        try:
            head = self.workspaces_repository_head(mission)
        except (WorkspaceError, OrchestratorError) as exc:
            return self._fail_mission(mission, f"cannot read the project: {exc}")
        workspace_id = f"{mission.mission_id}-r{attempt}"
        try:
            info = self.workspaces.create(workspace_id, mission.project_path)
        except (WorkspaceError, PolicyViolation) as exc:
            return self._fail_mission(
                mission, f"cannot create a revision workspace: {exc}"
            )
        history = list(mission.metadata.get("workspaces") or [])
        history.append(info.to_dict())
        self.store.update_mission_fields(
            mission.mission_id,
            {"workspace_id": info.path, "base_revision": head},
        )
        self._merge_metadata(mission.mission_id, {"workspaces": history})
        mission = self.store.require_mission(mission.mission_id)
        try:
            mission = self.store.transition_mission(
                mission.mission_id, MissionState.RUNNING, reason=f"revision {attempt}"
            )
        except OrchestratorError:
            mission = self.store.require_mission(mission.mission_id)
        self._set_tasks(mission, TaskState.IN_PROGRESS)
        try:
            run = self.sessions.run(
                IMPLEMENTER,
                prompt=self._implementer_prompt(
                    mission, revision_instructions=instructions
                ),
                system=system_prompt(IMPLEMENTER),
                mission_id=mission.mission_id,
                conversation_id=mission.conversation_id,
                workspace=info.path,
                token=token,
                purpose="implementer.revision",
            )
        except Cancelled:
            return JobResult(status="skipped", detail="cancelled")
        except ProviderUnavailable as exc:
            return self._block_provider(mission, item, str(exc))
        submit_mode = "submit" if mode == "post_review" else "revision"
        new_change_id = change_id
        if submit_mode == "submit":
            new_change_id = ""
        result = self._submit_change(
            mission,
            info.path,
            run.text,
            run.session_id,
            change_id=new_change_id,
            mode=submit_mode,
        )
        return result

    def workspaces_repository_head(self, mission: Mission) -> str:
        from ultron.orchestrator.workspace import git_head

        return git_head(mission.project_path)

    # -- maintenance ----------------------------------------------------
    def recover(self) -> dict[str, Any]:
        """Reconcile durable state after a restart. Nothing is guessed."""
        from ultron.orchestrator.recovery import reconcile

        return reconcile(self.store, self)


def default_job_kinds() -> dict[str, str]:
    return {
        "interpret_message": Lane.INTERACTIVE.value,
        "run_mission": Lane.PLANNING.value,
        "revise_change": Lane.IMPLEMENTATION.value,
        "integrate": Lane.INTEGRATION.value,
        "review_mission": Lane.REVIEW.value,
    }


__all__ = ["JobResult", "MissionScheduler", "default_job_kinds"]
