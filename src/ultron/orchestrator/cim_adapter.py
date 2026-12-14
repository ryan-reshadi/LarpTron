"""Adapters that connect OpenUltron to the standalone CIM.

CIM knows nothing about OpenUltron. These adapters supply the repository, the
reviewer and the revision dispatcher, and mirror change status into the
orchestrator store so one screen can show the whole mission.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from change_integration_manager import (
    ChangeIntegrationManager,
    ChangeStatus,
    GitRepository,
    ReviewRequest,
    ReviewVerdict,
    RevisionRequest,
    SqliteChangeStore,
)
from change_integration_manager.contracts import PatchOutcome, TestEvidence
from ultron.orchestrator.models import MissionState, OrchestratorError
from ultron.orchestrator.providers import ProviderUnavailable

logger = logging.getLogger(__name__)


def project_key(path: str) -> str:
    """A stable CIM project id for a filesystem path."""
    resolved = str(Path(path).expanduser().resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
    return f"proj-{digest}"


class ProjectRepositories:
    """Maps CIM project ids to paths and builds a repository per call."""

    def __init__(
        self,
        staging_root: str = "",
        *,
        check_timeout: float = 900.0,
        check_env_passthrough: tuple[str, ...] = (),
    ) -> None:
        self.staging_root = staging_root
        # Applied to every check the CIM runs for this process.
        self.check_timeout = float(check_timeout)
        self.check_env_passthrough = tuple(check_env_passthrough)
        self._paths: dict[str, str] = {}
        self._lock = threading.RLock()

    def register(self, path: str) -> str:
        resolved = str(Path(path).expanduser().resolve())
        key = project_key(resolved)
        with self._lock:
            self._paths[key] = resolved
        return key

    def path_of(self, project_id: str) -> str:
        with self._lock:
            path = self._paths.get(project_id)
        if path is None:
            raise OrchestratorError(f"unknown CIM project {project_id}")
        return path

    def keys(self) -> dict[str, str]:
        with self._lock:
            return dict(self._paths)


class DynamicRepository:
    """RepositoryPort that resolves the path from the project id on each call."""

    def __init__(self, projects: ProjectRepositories) -> None:
        self.projects = projects

    def _repo(self, project_id: str) -> GitRepository:
        return GitRepository(
            roots={project_id: self.projects.path_of(project_id)},
            staging_root=self.projects.staging_root,
            check_timeout=self.projects.check_timeout,
            check_env_passthrough=self.projects.check_env_passthrough,
        )

    def head(self, project_id: str) -> str:
        return self._repo(project_id).head(project_id)

    def is_clean(self, project_id: str) -> bool:
        return self._repo(project_id).is_clean(project_id)

    def has_revision(self, project_id: str, revision: str) -> bool:
        return self._repo(project_id).has_revision(project_id, revision)

    def create_staging(self, project_id: str, base_revision: str) -> str:
        return self._repo(project_id).create_staging(project_id, base_revision)

    def apply_patch(self, staging_path: str, patch: str) -> PatchOutcome:
        repo = GitRepository(staging_root=self.projects.staging_root)
        return repo.apply_patch(staging_path, patch)

    def commit(self, staging_path: str, message: str) -> str:
        repo = GitRepository(staging_root=self.projects.staging_root)
        return repo.commit(staging_path, message)

    def remove_staging(self, staging_path: str) -> None:
        repo = GitRepository(staging_root=self.projects.staging_root)
        repo.remove_staging(staging_path)

    def fast_forward(self, project_id: str, revision: str) -> bool:
        return self._repo(project_id).fast_forward(project_id, revision)

    def diff(self, project_id: str, base_revision: str, revision: str) -> str:
        return self._repo(project_id).diff(project_id, base_revision, revision)

    def revert(self, project_id: str, revision: str, message: str) -> str:
        return self._repo(project_id).revert(project_id, revision, message)

    def run_checks(self, staging_path: str, commands: list[str]) -> list[TestEvidence]:
        repo = GitRepository(
            staging_root=self.projects.staging_root,
            check_timeout=self.projects.check_timeout,
            check_env_passthrough=self.projects.check_env_passthrough,
        )
        return repo.run_checks(staging_path, commands)


class OrchestratorReviewer:
    """ReviewPort that runs an independent reviewer session for the mission."""

    def __init__(self, store: Any, reviewer: Any) -> None:
        self.store = store
        self.reviewer = reviewer

    def review(self, request: ReviewRequest) -> ReviewVerdict:
        mission_id = request.change.proposal.mission_id
        mission = self.store.get_mission(mission_id)
        if mission is None:
            return ReviewVerdict(
                verdict="escalate",
                findings=[
                    {
                        "issue": f"mission {mission_id} is unknown",
                        "evidence": "orchestrator store",
                        "severity": "high",
                        "required_change": "investigate the change proposal",
                    }
                ],
                summary="the change names a mission that does not exist",
            )
        evidence = [item.to_dict() for item in request.test_evidence]
        try:
            outcome = self.reviewer.review(
                mission=mission,
                diff=request.diff,
                evidence=evidence,
                change_summary=request.change.proposal.summary,
            )
        except ProviderUnavailable as exc:
            return ReviewVerdict(
                verdict="escalate",
                findings=[
                    {
                        "issue": f"the reviewer could not run: {exc}",
                        "evidence": "reviewer session unavailable",
                        "severity": "high",
                        "required_change": "review the change by hand or retry later",
                    }
                ],
                summary="review unavailable",
            )
        except OrchestratorError as exc:
            return ReviewVerdict(
                verdict="escalate",
                findings=[
                    {
                        "issue": f"the review failed: {exc}",
                        "evidence": "reviewer error",
                        "severity": "high",
                        "required_change": "investigate the reviewer output",
                    }
                ],
                summary="review failed",
            )
        return ReviewVerdict(
            verdict=outcome.verdict,
            findings=list(outcome.findings),
            summary=outcome.summary,
            reviewer=outcome.model,
        )


class StoreRevisionDispatcher:
    """Delivery of a revision request: an audit record plus a queued job."""

    def __init__(self, store: Any, *, enqueue: bool = True) -> None:
        self.store = store
        self.enqueue = enqueue
        self.requests: list[RevisionRequest] = []

    def request_revision(self, request: RevisionRequest) -> bool:
        mission = self.store.get_mission(request.mission_id)
        if mission is None:
            self.store.append_audit(
                "revision_undeliverable",
                actor="cim",
                subject_type="change",
                subject_id=request.change_id,
                message=f"mission {request.mission_id} is unknown",
            )
            return False
        self.requests.append(request)
        self.store.append_audit(
            "revision_requested",
            actor="cim",
            subject_type="change",
            subject_id=request.change_id,
            conversation_id=mission.conversation_id,
            mission_id=mission.mission_id,
            message=f"revision attempt {request.attempt}",
            data=request.to_dict(),
        )
        if self.enqueue:
            self.store.enqueue(
                lane="implementation",
                kind="revise_change",
                priority=mission.priority,
                mission_id=mission.mission_id,
                payload={
                    "change_id": request.change_id,
                    "attempt": request.attempt,
                    "base_revision": request.base_revision,
                    "instructions": request.instructions,
                    "conflict": request.conflict.to_dict(),
                },
                dedupe_key=f"revise:{request.change_id}:{request.attempt}",
            )
        return True


def build_cim(
    *,
    store: Any,
    reviewer: Any,
    projects: ProjectRepositories,
    config: Any,
    repository: Any = None,
) -> ChangeIntegrationManager:
    cim_db = str(Path(config.db_path).with_name("cim.db"))
    persistence = SqliteChangeStore(cim_db)
    projects.check_timeout = float(getattr(config, "check_timeout", 900.0) or 900.0)
    projects.check_env_passthrough = tuple(
        getattr(config, "check_env_passthrough", ()) or ()
    )
    # The scheduler reviews the integrated diff. The CIM gate is optional so a
    # change is not reviewed twice by default.
    pre_review = reviewer if getattr(config, "cim_pre_review", False) else None
    return ChangeIntegrationManager(
        repository or DynamicRepository(projects),
        persistence,
        reviewer=OrchestratorReviewer(store, pre_review) if pre_review else None,
        dispatcher=StoreRevisionDispatcher(store),
        check_commands=list(getattr(config, "project_checks", []) or []),
        require_checks=True,
        require_review=bool(pre_review)
        and bool(getattr(config, "require_review", True)),
        allow_unverified_checks=bool(getattr(config, "allow_unverified_checks", False)),
        max_revision_attempts=int(getattr(config, "max_conflict_revisions", 3)),
    )


def mirror_change(store: Any, record: Any) -> None:
    """Copy one CIM record into the orchestrator's read model."""
    existing = store.get_change(record.change_id)
    values = {
        "status": record.status.value
        if isinstance(record.status, ChangeStatus)
        else str(record.status),
        "conflict": record.conflict.to_dict(),
        "integration_revision": record.integration_revision,
        "evidence": {
            "validation": dict(record.validation),
            "tests": [item.to_dict() for item in record.proposal.test_evidence],
            "reason": record.reason,
        },
        "revision_attempts": record.proposal.revision_attempt,
    }
    if existing is None:
        store.record_change(
            change_id=record.change_id,
            mission_id=record.proposal.mission_id,
            task_id=record.proposal.task_id,
            workspace_id=record.proposal.workspace_id,
            base_revision=record.proposal.base_revision,
            status=values["status"],
            summary=record.proposal.summary,
        )
        existing = store.get_change(record.change_id)
    if existing is not None:
        store.update_change(record.change_id, **values)


def change_result_status(record: Any) -> MissionState:
    status = (
        record.status
        if isinstance(record.status, ChangeStatus)
        else (ChangeStatus(str(record.status)))
    )
    if status is ChangeStatus.INTEGRATED:
        return MissionState.ACCEPTANCE_PENDING
    if status in {ChangeStatus.CONFLICTED, ChangeStatus.REVISION_REQUESTED}:
        return MissionState.REVISION_REQUIRED
    if status in {ChangeStatus.ESCALATED, ChangeStatus.REJECTED}:
        return MissionState.REJECTED
    if status is ChangeStatus.FAILED:
        return MissionState.FAILED
    return MissionState.INTEGRATION_PENDING


def age_of(timestamp: float) -> float:
    return max(0.0, time.time() - float(timestamp or 0.0))


def summarise_validation(record: Any) -> Mapping[str, Any]:
    return {
        "status": record.status.value
        if isinstance(record.status, ChangeStatus)
        else str(record.status),
        "revision": record.integration_revision,
        "reason": record.reason,
        "stale": record.stale,
        "tests": [
            {"command": item.command, "passed": item.passed, "summary": item.summary}
            for item in record.proposal.test_evidence
        ],
    }


__all__ = [
    "DynamicRepository",
    "OrchestratorReviewer",
    "ProjectRepositories",
    "StoreRevisionDispatcher",
    "age_of",
    "build_cim",
    "change_result_status",
    "mirror_change",
    "project_key",
    "summarise_validation",
]
