"""The orchestrator facade: one object that wires every subsystem together."""

from __future__ import annotations

import logging
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ultron.orchestrator.actions import ProposalApplier
from ultron.orchestrator.cim_adapter import ProjectRepositories, build_cim
from ultron.orchestrator.commands import CommandService
from ultron.orchestrator.config import OrchestratorConfig
from ultron.orchestrator.conversations import ConversationManager
from ultron.orchestrator.local_interpretation import LocalInterpreter
from ultron.orchestrator.local_provider import (
    LocalModelProvider,
    build_local_provider,
)
from ultron.orchestrator.missions import MissionService
from ultron.orchestrator.models import OrchestratorError
from ultron.orchestrator.permissions import PermissionPolicy
from ultron.orchestrator.proposals import parse_proposal
from ultron.orchestrator.providers import (
    ModelEntry,
    ModelRegistry,
    ZeroSpendPolicy,
)
from ultron.orchestrator.review import Reviewer
from ultron.orchestrator.runtime import (
    AgentRuntime,
    FakeRuntime,
    OpenCodeRuntime,
    resolve_opencode_password,
)
from ultron.orchestrator.scheduler import MissionScheduler
from ultron.orchestrator.sessions import SessionRunner
from ultron.orchestrator.speech import SpeechIO, SpeechUnavailable
from ultron.orchestrator.store import OrchestratorStore
from ultron.orchestrator.supervisor import Supervisor
from ultron.orchestrator.workspace import WorkspaceManager

logger = logging.getLogger(__name__)

RuntimeFactory = Callable[[str, ModelEntry, str], AgentRuntime | None]


def opencode_factory(config: OrchestratorConfig) -> RuntimeFactory:
    def factory(role: str, entry: ModelEntry, workspace: str) -> AgentRuntime | None:
        # A fresh runtime per call keeps one workspace per session. When the
        # server is managed by OpenUltron, base_url stays empty so the adapter
        # starts `opencode serve` inside that workspace. Otherwise an empty
        # base_url lets the adapter discover the running OpenCode service.
        return OpenCodeRuntime(
            "" if config.opencode_start_server else config.opencode_base_url,
            password=resolve_opencode_password(),
            command=config.opencode_command,
            workspace=workspace,
            start_server=config.opencode_start_server,
            timeout=config.session_timeout,
        )

    return factory


def fake_factory(_config: OrchestratorConfig) -> RuntimeFactory:
    """Explicitly-configured deterministic runtime. Never a silent fallback."""

    def factory(_role: str, _entry: ModelEntry, _workspace: str) -> AgentRuntime:
        return FakeRuntime()

    return factory


def build_runtime_factory(config: OrchestratorConfig) -> RuntimeFactory | None:
    if config.runtime == "opencode":
        return opencode_factory(config)
    if config.runtime == "fake":
        return fake_factory(config)
    return None


class Orchestrator:
    """Owns conversations, missions, scheduling, integration and acceptance."""

    def __init__(
        self,
        config: OrchestratorConfig,
        *,
        store: OrchestratorStore | None = None,
        registry: ModelRegistry | None = None,
        runtime_factory: RuntimeFactory | None = None,
        cim: Any = None,
        projects: ProjectRepositories | None = None,
        workspaces: WorkspaceManager | None = None,
        local_provider: LocalModelProvider | None = None,
        local_interpreter: LocalInterpreter | None = None,
        start: bool = False,
    ) -> None:
        config.validate()
        self.config = config
        self.store = store or OrchestratorStore(config.db_path)
        self.registry = registry or ModelRegistry.from_file(
            config.models_path, store=self.store
        )
        self.policy = ZeroSpendPolicy(config, self.store)
        self.runtime_factory = (
            runtime_factory
            if runtime_factory is not None
            else build_runtime_factory(config)
        )
        self.sessions = SessionRunner(
            self.store,
            self.registry,
            self.policy,
            runtime_factory=self.runtime_factory,
            default_timeout=config.session_timeout,
        )
        self.workspaces = workspaces or WorkspaceManager(
            config.workspace_root,
            protected_paths=config.protected_paths,
            allowed_root=config.project_root,
        )
        self.projects = projects or ProjectRepositories(
            staging_root=str(Path(tempfile.gettempdir()) / "openultron-cim")
        )
        self.supervisor = Supervisor(
            self.store,
            self.registry,
            self.policy,
            runtime_factory=self.runtime_factory,
            max_prompt_chars=config.max_prompt_chars,
            session_timeout=config.session_timeout,
        )
        self.reviewer = Reviewer(
            self.store,
            self.registry,
            self.policy,
            runtime_factory=self.runtime_factory,
            max_prompt_chars=config.max_prompt_chars,
            session_timeout=config.session_timeout,
        )
        self.cim = cim or build_cim(
            store=self.store,
            reviewer=self.reviewer,
            projects=self.projects,
            config=config,
        )
        self.applier = ProposalApplier(self.store, config)
        provider = (
            local_provider
            if local_provider is not None
            else build_local_provider(config)
        )
        if local_interpreter is not None:
            self.local_interpreter = local_interpreter
        elif provider is not None:
            self.local_interpreter = LocalInterpreter(
                self.store,
                config,
                provider=provider,
                applier=self.applier,
            )
        else:
            self.local_interpreter = None
        self.local_provider = provider
        self.permissions = PermissionPolicy()
        self.speech = SpeechIO(config=config)
        self.missions = MissionService(self.store, config)
        # A resume needs the CIM record to choose the correct next job.
        self.missions.cim = self.cim
        self.commands = CommandService(
            self.store,
            config,
            policy_status=self.policy.status,
        )
        self.conversations = ConversationManager(
            self.store,
            config,
            supervisor=self.supervisor,
            applier=self.applier,
            commands=self.commands,
            local_interpreter=self.local_interpreter,
        )
        self.scheduler = MissionScheduler(
            store=self.store,
            config=config,
            conversations=self.conversations,
            missions=self.missions,
            supervisor=self.supervisor,
            reviewer=self.reviewer,
            sessions=self.sessions,
            workspaces=self.workspaces,
            projects=self.projects,
            cim=self.cim,
        )
        self.scheduler.permissions = self.permissions
        self.commands.control = self.scheduler.control
        self._started = False
        self.recovery_report: dict[str, Any] = {}
        self.started_at = time.time()
        if start:
            self.start()

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self.recovery_report = _recover(self.store, self.scheduler)
        self.scheduler.start()
        self._started = True
        self.store.append_audit(
            "orchestrator_started",
            actor="openultron",
            subject_type="system",
            subject_id="orchestrator",
            message="scheduler started",
            data={
                "runtime": self.config.runtime,
                "lanes": dict(self.config.lane_concurrency),
            },
        )

    def stop(self, timeout: float = 30.0) -> None:
        self.scheduler.stop(timeout=timeout)
        self._started = False
        self.store.append_audit(
            "orchestrator_stopped",
            actor="openultron",
            subject_type="system",
            subject_id="orchestrator",
            message="scheduler stopped",
        )

    def close(self) -> None:
        self.stop()
        if self.local_provider is not None:
            try:
                self.local_provider.close()
            except Exception:  # noqa: BLE001 - shutdown is best effort
                logger.debug("local provider close failed", exc_info=True)
        cim_store = getattr(self.cim, "store", None)
        if cim_store is not None:
            cim_store.close()
        self.store.close()

    stop_scheduler = stop

    # -- conversation API ----------------------------------------------
    def start_conversation(
        self, title: str = "", project_path: str = ""
    ) -> dict[str, Any]:
        return self.conversations.start(title, project_path).to_dict()

    def say(
        self,
        conversation_id: str,
        text: str,
        *,
        modality: str = "typed",
        message_id: str | None = None,
        wait: bool = False,
        timeout: float = 120.0,
        source: str = "",
    ) -> dict[str, Any]:
        result = self.conversations.submit(
            conversation_id,
            text,
            modality=modality,
            message_id=message_id or None,
            source=source,
        )
        if wait and result.queued:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                message = self.store.get_message(result.message.message_id)
                if message is None or message.state in {"completed", "failed"}:
                    break
                if self.recovery_report.get("scheduler_paused"):
                    break
                time.sleep(0.1)
                if not self._started:
                    self.scheduler.drain(limit=20)
            assistant = self.store.reply_for(result.message)
            payload = result.to_dict()
            payload["reply"] = assistant.content if assistant else ""
            if assistant:
                payload["data"]["assistant_message"] = assistant.to_dict()
            payload["state"] = message.state if message is not None else result.state
            return payload
        return result.to_dict()

    # -- speech --------------------------------------------------------
    def listen(
        self,
        conversation_id: str,
        audio: bytes,
        *,
        format: str = "wav",
        message_id: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe local audio, then feed the transcript to the pipeline."""
        transcript = self.speech.transcribe(audio, format=format)
        self.store.require_conversation(conversation_id)
        self.store.append_audit(
            "speech_transcribed",
            actor="openultron",
            subject_type="conversation",
            subject_id=conversation_id,
            conversation_id=conversation_id,
            message=transcript["backend"],
            data={
                "language": transcript["language"],
                "duration_seconds": transcript["duration_seconds"],
                "characters": len(transcript["text"]),
            },
        )
        submitted = self.conversations.submit_speech(
            conversation_id, transcript["text"], message_id=message_id
        )
        return {
            **submitted.to_dict(),
            "transcript": transcript["text"],
            "backend": transcript["backend"],
        }

    def speak(
        self, conversation_id: str, text: str = "", *, voice_id: str = ""
    ) -> dict[str, Any]:
        """Read a reply (or the last reply) with a local TTS backend."""
        if self.conversations.speech_muted(conversation_id):
            return {"state": "muted", "reason": "speech is muted in this conversation"}
        spoken = text.strip() or self.conversations.last_reply(conversation_id)
        if not spoken:
            raise SpeechUnavailable("there is no reply to speak")
        result = self.speech.speak(spoken, voice_id=voice_id)
        self.store.append_audit(
            "speech_synthesized",
            actor="openultron",
            subject_type="conversation",
            subject_id=conversation_id,
            conversation_id=conversation_id,
            message=result["backend"],
            data={"characters": len(spoken), "format": result["format"]},
        )
        return result

    # -- mission controls ---------------------------------------------
    def create_mission(
        self,
        goal: str,
        *,
        project_path: str = "",
        conversation_id: str = "",
        plan: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        risk: str = "low",
        priority: int = 0,
        run: bool = True,
    ) -> dict[str, Any]:
        """Create a mission without a supervisor round trip."""
        if not conversation_id:
            conversation_id = self.start_conversation(goal[:80], project_path)[
                "conversation_id"
            ]
        proposal = parse_proposal(
            {
                "operation": "create_mission",
                "mission": {
                    "goal": goal,
                    "plan": list(plan or []),
                    "acceptance_criteria": list(acceptance_criteria or []),
                    "project_path": project_path,
                    "risk": risk,
                    "priority": priority,
                },
            }
        )
        applied = self.applier.apply(
            proposal, conversation_id=conversation_id, message_id=""
        )
        if not applied.mission_id:
            raise OrchestratorError("the mission was not created")
        if not run:
            self.pause(applied.mission_id)
        return self.missions.get(applied.mission_id).to_dict()

    def approve(self, mission_id: str) -> dict[str, Any]:
        return self.missions.approve(mission_id).to_dict()

    def reject(self, mission_id: str, reason: str = "") -> dict[str, Any]:
        return self.missions.reject(
            mission_id, reason or "rejected by the user"
        ).to_dict()

    def pause(self, mission_id: str) -> dict[str, Any]:
        return self.missions.pause(mission_id).to_dict()

    def resume(self, mission_id: str) -> dict[str, Any]:
        return self.missions.resume(mission_id).to_dict()

    def cancel(self, mission_id: str, reason: str = "") -> dict[str, Any]:
        self.scheduler.cancel(mission_id)
        return self.missions.cancel(
            mission_id, reason or "cancelled by the user"
        ).to_dict()

    def mission_detail(self, mission_id: str) -> dict[str, Any]:
        mission = self.missions.get(mission_id)
        return {
            "mission": mission.to_dict(),
            "notifications": self.store.list_notifications(
                mission_id=mission_id, limit=20
            ),
            "tasks": [
                task.to_dict()
                for task in self.store.list_tasks(mission_id=mission_id, limit=200)
            ],
            "sessions": [
                session.to_dict()
                for session in self.store.list_sessions(mission_id=mission_id, limit=50)
            ],
            "changes": [
                change.to_dict()
                for change in self.store.list_changes(mission_id=mission_id, limit=20)
            ],
            "audit": self.store.list_audit(mission_id=mission_id, limit=100),
        }

    # -- work items -----------------------------------------------------
    def create_work_item(
        self,
        title: str,
        *,
        description: str = "",
        conversation_id: str = "",
        runnable: bool = False,
        due_at: str = "",
        timezone: str = "",
        priority: int = 0,
        acceptance_criteria: list[str] | None = None,
        dependencies: list[str] | None = None,
        risk: str = "low",
        permissions: list[str] | None = None,
        project_path: str = "",
    ) -> dict[str, Any]:
        if not conversation_id:
            conversation_id = self.start_conversation(
                title[:80], project_path
            )["conversation_id"]
        proposal = parse_proposal(
            {
                "operation": "create_work_item",
                "work_item": {
                    "title": title,
                    "runnable": bool(runnable),
                    "description": description,
                    "due_at": due_at,
                    "timezone": timezone,
                    "priority": priority,
                    "acceptance_criteria": list(acceptance_criteria or []),
                    "dependencies": list(dependencies or []),
                    "risk": risk,
                    "permissions": list(permissions or []),
                    "project_path": project_path,
                },
            }
        )
        applied = self.applier.apply(
            proposal, conversation_id=conversation_id, message_id=""
        )
        detail = self.work_item_detail(applied.work_item_id)
        detail["reply"] = applied.reply
        detail["run_id"] = applied.run_id
        return detail

    def update_work_item(
        self,
        work_item_id: str,
        changes: dict[str, Any],
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        item = self.store.require_work_item(work_item_id)
        if expected_version is None:
            expected_version = item.version
        proposal = parse_proposal(
            {
                "operation": "update_work_item",
                "target_work_item_id": work_item_id,
                "expected_version": int(expected_version),
                "changes": dict(changes),
            }
        )
        applied = self.applier.apply(
            proposal, conversation_id=item.conversation_id, message_id=""
        )
        detail = self.work_item_detail(work_item_id)
        detail["reply"] = applied.reply
        detail["run_id"] = applied.run_id
        return detail

    def cancel_work_item(
        self, work_item_id: str, reason: str = ""
    ) -> dict[str, Any]:
        item = self.store.require_work_item(work_item_id)
        proposal = parse_proposal(
            {
                "operation": "cancel_work_item",
                "target_work_item_id": work_item_id,
                "reason": reason or "cancelled by the user",
            }
        )
        applied = self.applier.apply(
            proposal, conversation_id=item.conversation_id, message_id=""
        )
        detail = self.work_item_detail(work_item_id)
        detail["reply"] = applied.reply
        detail["run_id"] = applied.run_id
        return detail

    def start_work_item_run(self, work_item_id: str) -> dict[str, Any]:
        item = self.store.require_work_item(work_item_id)
        if not item.runnable:
            raise OrchestratorError(
                f"work item {work_item_id} is not runnable; mark it runnable first"
            )
        if item.state == "cancelled":
            raise OrchestratorError(f"work item {work_item_id} is cancelled")
        active = [
            run
            for run in self.store.list_missions(
                work_item_id=work_item_id, limit=50
            )
            if run.state
            not in {
                "accepted",
                "failed",
                "cancelled",
                "rejected",
                "blocked_permission",
            }
        ]
        if active:
            return active[-1].to_dict()
        mission, _needs_approval = self.applier._start_run_for_work_item(
            item, message_id=""
        )
        return mission.to_dict()

    def work_item_detail(self, work_item_id: str) -> dict[str, Any]:
        item = self.store.require_work_item(work_item_id)
        runs = self.store.list_missions(work_item_id=work_item_id, limit=100)
        run_ids = {run.run_id for run in runs}
        notifications: list[dict[str, Any]] = []
        for run in runs:
            notifications.extend(
                self.store.list_notifications(mission_id=run.run_id, limit=20)
            )
        audit = [
            event
            for event in self.store.list_audit(
                conversation_id=item.conversation_id, limit=300
            )
            if event.get("subject_id") == work_item_id
            or event.get("mission_id") in run_ids
            or (event.get("data") or {}).get("work_item_id") == work_item_id
        ]
        return {
            "work_item": item.to_dict(),
            "runs": [run.to_dict() for run in runs],
            "notifications": notifications,
            "audit": audit[-100:],
        }

    def run_detail(self, run_id: str) -> dict[str, Any]:
        detail = self.mission_detail(run_id)
        mission = detail["mission"]
        work_item_id = mission.get("work_item_id") or ""
        if work_item_id:
            detail["work_item"] = self.store.get_work_item(work_item_id).to_dict() \
                if self.store.get_work_item(work_item_id) else None
        return detail

    # -- diagnostics ----------------------------------------------------
    def status(self) -> dict[str, Any]:
        queue = self.store.list_queue(limit=500)
        lanes: dict[str, dict[str, int]] = {
            lane: {"queued": 0, "running": 0} for lane in self.config.lane_concurrency
        }
        for item in queue:
            slot = lanes.setdefault(item.lane, {"queued": 0, "running": 0})
            if item.status in slot:
                slot[item.status] += 1
        missions = self.store.list_missions(limit=500)
        by_state: dict[str, int] = {}
        for mission in missions:
            by_state[mission.state] = by_state.get(mission.state, 0) + 1
        changes = self.store.list_changes(limit=200)
        counts = self.store.counts()
        cim_status: dict[str, Any] = {}
        for project_id in self.projects.keys():
            try:
                cim_status[project_id] = self.cim.status(project_id)
            except Exception as exc:  # noqa: BLE001 - a status must not fail
                cim_status[project_id] = {"error": str(exc)[:500]}
        return {
            "started": self._started,
            "uptime_seconds": max(0.0, time.time() - self.started_at),
            "config": self.config.to_public_dict(),
            "runtime": self.config.runtime,
            "counts": counts,
            "notifications": {
                "unread": self.store.unread_notification_count(),
                "total": counts.get("notifications", 0),
            },
            "missions_by_state": by_state,
            "changes_by_status": _count_by(changes, "status"),
            "lanes": lanes,
            "models": self.registry.snapshot(),
            "zero_spend": self.policy.status(),
            "projects": self.projects.keys(),
            "speech": self.speech.status(),
            "local_interpretation": self.local_interpretation_status(),
            "permissions": self.permissions.describe(),
            "cim": cim_status,
            "recovery": self.recovery_report,
            "schema_version": self.store.schema_version(),
        }

    def local_interpretation_status(self, *, probe: bool = False) -> dict[str, Any]:
        if self.local_interpreter is None:
            return {
                "enabled": False,
                "provider": getattr(self.config, "local_provider", "none"),
                "model": getattr(self.config, "local_model", ""),
                "base_url": getattr(self.config, "magnitude_base_url", ""),
            }
        status = self.local_interpreter.status(probe=probe)
        if not status.get("prompt_path"):
            status["prompt_path"] = str(
                getattr(self.local_interpreter, "prompt_path", "") or ""
            )
        return status

    def audit(self, **filters: Any) -> list[dict[str, Any]]:
        return self.store.list_audit(**filters)

    def providers(self) -> dict[str, Any]:
        entries = []
        for entry in self.registry.entries():
            verdict = self.policy.decide(entry)
            entries.append(
                {
                    **entry.to_dict(),
                    "availability": self.registry.state_of(entry).get(
                        "status", "unknown"
                    ),
                    "cost": verdict.to_dict(),
                }
            )
        return {
            "models": entries,
            "zero_spend": self.policy.status(),
            "runtime": self.config.runtime,
            "models_path": self.config.models_path,
        }


def _count_by(items: list[Any], attribute: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        value = str(getattr(item, attribute, "") or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return counts


def _recover(store: OrchestratorStore, scheduler: MissionScheduler) -> dict[str, Any]:
    from ultron.orchestrator.recovery import reconcile

    try:
        report = reconcile(store, scheduler)
    except Exception as exc:  # noqa: BLE001 - a boot must not fail on recovery
        logger.warning("recovery failed", exc_info=True)
        return {"error": str(exc)[:2000]}
    return report


_LOCK = threading.Lock()
_INSTANCE: Orchestrator | None = None


def get_orchestrator(
    config: OrchestratorConfig | None = None, *, start: bool = True
) -> Orchestrator:
    global _INSTANCE
    with _LOCK:
        if _INSTANCE is None:
            _INSTANCE = Orchestrator(
                config or OrchestratorConfig.from_env(), start=start
            )
        return _INSTANCE


def set_orchestrator(orchestrator: Orchestrator | None) -> None:
    global _INSTANCE
    with _LOCK:
        _INSTANCE = orchestrator


def reset_orchestrator() -> None:
    global _INSTANCE
    with _LOCK:
        instance = _INSTANCE
        _INSTANCE = None
    if instance is not None:
        try:
            instance.stop(timeout=5.0)
        except Exception:  # noqa: BLE001 - shutdown is best effort
            logger.debug("orchestrator shutdown failed", exc_info=True)
        try:
            if instance.local_provider is not None:
                instance.local_provider.close()
        except Exception:  # noqa: BLE001 - shutdown is best effort
            logger.debug("local provider shutdown failed", exc_info=True)
        instance.store.close()


__all__ = [
    "Orchestrator",
    "RuntimeFactory",
    "build_runtime_factory",
    "fake_factory",
    "get_orchestrator",
    "opencode_factory",
    "reset_orchestrator",
    "set_orchestrator",
]
