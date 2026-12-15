"""The Change Integration Manager service.

Lifecycle: submit -> queue -> claim -> three-way apply -> checks -> review ->
re-check revision -> fast-forward -> integrated. A conflict or a stale base
returns the change to its originating agent with diagnostics. Nothing is ever
applied partially: staging is a detached worktree, and integration is a
fast-forward on a clean accepted tree.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from typing import Any, Mapping, Sequence

from change_integration_manager.contracts import (
    ACTIVE,
    ChangeProposal,
    ChangeRecord,
    ChangeStatus,
    ConflictReport,
    DuplicateChange,
    IntegrationResult,
    InvalidProposal,
    InvalidTransition,
    ReviewRequest,
    RevisionRequest,
    UnknownChange,
    new_change_id,
    summarise_queue,
)
from change_integration_manager.ports import (
    AllowAllPolicy,
    CheckRunnerPort,
    PersistencePort,
    PolicyPort,
    RepositoryPort,
    ReviewPort,
    RevisionDispatcherPort,
)

logger = logging.getLogger(__name__)

REVISION_INSTRUCTIONS = """\
Your proposed change conflicts with the latest accepted project state.
Review the updated files and the conflict diagnostics below. Revise your
implementation so it still satisfies the original task and acceptance
criteria while preserving the existing accepted behavior. Do not overwrite or
remove unrelated accepted functionality. Work from the latest canonical
revision and submit a new proposal with a new base revision and fresh test
evidence. Do not resend the same patch.
"""


def _digest(patch: str) -> str:
    return hashlib.sha256(patch.encode("utf-8", "replace")).hexdigest()


class ChangeIntegrationManager:
    """Standalone integration service. One instance per process is typical."""

    def __init__(
        self,
        repository: RepositoryPort,
        store: PersistencePort,
        *,
        checks: CheckRunnerPort | None = None,
        reviewer: ReviewPort | None = None,
        dispatcher: RevisionDispatcherPort | None = None,
        policy: PolicyPort | None = None,
        check_commands: Sequence[str] = (),
        require_checks: bool = True,
        require_review: bool = False,
        allow_unverified_checks: bool = False,
        max_revision_attempts: int = 3,
        max_integration_retries: int = 3,
        worker_id: str = "",
        clock: Any = None,
    ) -> None:
        self.repository = repository
        self.store = store
        self.checks = checks
        self.reviewer = reviewer
        self.dispatcher = dispatcher
        self.policy = policy or AllowAllPolicy()
        self.check_commands = [
            str(item) for item in check_commands if str(item).strip()
        ]
        self.require_checks = require_checks
        self.require_review = require_review
        self.allow_unverified_checks = allow_unverified_checks
        self.max_revision_attempts = max(0, int(max_revision_attempts))
        self.max_integration_retries = max(0, int(max_integration_retries))
        self.worker_id = worker_id or f"cim-{uuid.uuid4().hex[:8]}"
        self.clock = clock or time.time
        # Serialises the short read-head/ff-commit window per project. It is
        # never held across checks, review or a model call.
        self._project_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # -- public API -----------------------------------------------------
    def submit(
        self, proposal: ChangeProposal | Mapping[str, Any], *, priority: int = 0
    ) -> ChangeRecord:
        if not isinstance(proposal, ChangeProposal):
            proposal = ChangeProposal.from_mapping(proposal)
        proposal.validate()
        existing = self.store.load(proposal.change_id)
        if existing is not None:
            raise DuplicateChange(
                f"change {proposal.change_id} already exists as {existing.status.value}"
            )
        digest = _digest(proposal.patch)
        for other in self.store.list(
            project_id=proposal.project_id,
            statuses=[ChangeStatus.INTEGRATED.value],
            limit=1000,
        ):
            if _digest(other.proposal.patch) == digest:
                raise DuplicateChange(
                    f"this patch was already integrated as {other.change_id} "
                    f"at {other.integration_revision}"
                )
        record = ChangeRecord(
            proposal=proposal,
            status=ChangeStatus.QUEUED,
            priority=max(0, min(int(priority), 100)),
            validation={"patch_sha256": digest},
        )
        record.history.append(
            {
                "from": "",
                "to": ChangeStatus.QUEUED.value,
                "reason": "submitted",
                "at": self.clock(),
            }
        )
        self.store.save(record)
        self.store.append_audit(
            record.change_id,
            "submitted",
            {
                "project_id": record.project_id,
                "mission_id": record.proposal.mission_id,
                "agent_id": record.proposal.origin_agent_id,
                "files": record.proposal.changed_files,
                "base_revision": record.proposal.base_revision,
                "patch_sha256": digest,
            },
        )
        return record

    def get(self, change_id: str) -> ChangeRecord:
        record = self.store.load(change_id)
        if record is None:
            raise UnknownChange(f"no change {change_id}")
        return record

    def list(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        limit: int = 100,
    ) -> list[ChangeRecord]:
        wanted = list(statuses or [])
        if status:
            wanted.append(status)
        return self.store.list(
            project_id=project_id, statuses=wanted or None, limit=limit
        )

    def cancel(self, change_id: str) -> bool:
        record = self.get(change_id)
        if record.status in {
            ChangeStatus.INTEGRATED,
            ChangeStatus.REJECTED,
            ChangeStatus.ESCALATED,
            ChangeStatus.CANCELLED,
        }:
            return False
        record.move(ChangeStatus.CANCELLED, reason="cancelled by the caller")
        self.store.save(record)
        self.store.append_audit(change_id, "cancelled")
        return True

    def request_revision(
        self,
        change_id: str,
        diagnostics: Mapping[str, Any] | None = None,
    ) -> ChangeRecord:
        record = self.get(change_id)
        if record.status not in {
            ChangeStatus.CONFLICTED,
            ChangeStatus.REVIEW_PENDING,
        }:
            raise InvalidTransition(
                f"change {change_id} is {record.status.value}; a revision can "
                "only be requested for a conflicted or rejected review"
            )
        conflict = (
            ConflictReport.from_mapping(diagnostics)
            if isinstance(diagnostics, Mapping)
            else record.conflict
        )
        try:
            head = self.repository.head(record.project_id)
        except Exception:  # noqa: BLE001 - the diagnostic must still be recorded
            head = record.proposal.base_revision
        self._handle_revision(record, head, conflict)
        return record

    def submit_revision(
        self, change_id: str, revised: ChangeProposal | Mapping[str, Any]
    ) -> ChangeRecord:
        record = self.get(change_id)
        if record.status not in {
            ChangeStatus.REVISION_REQUESTED,
            ChangeStatus.REVISION_IN_PROGRESS,
        }:
            raise InvalidTransition(
                f"change {change_id} is {record.status.value}; no revision was "
                "requested"
            )
        proposal = (
            revised
            if isinstance(revised, ChangeProposal)
            else ChangeProposal.from_mapping(revised)
        )
        proposal.validate()
        if proposal.change_id != change_id:
            raise InvalidProposal("a revision must keep the original change_id")
        for field in ("project_id", "mission_id", "origin_agent_id", "workspace_id"):
            if getattr(proposal, field) != getattr(record.proposal, field):
                raise InvalidProposal(
                    f"a revision cannot change {field}: "
                    f"{getattr(proposal, field)!r} != "
                    f"{getattr(record.proposal, field)!r}"
                )
        head = self.repository.head(record.project_id)
        if proposal.base_revision != head:
            raise InvalidProposal(
                "a revision must be built from the latest accepted revision "
                f"{head}, not {proposal.base_revision}"
            )
        if _digest(proposal.patch) == _digest(record.proposal.patch):
            raise InvalidProposal(
                "the revised proposal contains the same patch; nothing changed"
            )
        record.move(ChangeStatus.REVISION_IN_PROGRESS, reason="revision received")
        record.proposal = proposal
        record.proposal.revision_attempt = max(
            record.proposal.revision_attempt,
            record.validation.get("revision_attempt", 0),
        )
        record.validation["patch_sha256"] = _digest(proposal.patch)
        record.validation["revision_attempt"] = record.proposal.revision_attempt
        record.conflict = ConflictReport()
        record.move(ChangeStatus.QUEUED, reason="revision queued for integration")
        self.store.save(record)
        self.store.append_audit(
            change_id,
            "revision_submitted",
            {
                "attempt": record.proposal.revision_attempt,
                "base_revision": proposal.base_revision,
            },
        )
        return record

    def recover(self) -> list[ChangeRecord]:
        recovered = self.store.requeue_unfinished()
        for record in recovered:
            self.store.append_audit(
                record.change_id, "recovered_for_retry", {"status": "queued"}
            )
        return recovered

    def process_queue(
        self,
        project_id: str,
        *,
        limit: int | None = None,
        stop_when_conflicted: bool = False,
    ) -> list[IntegrationResult]:
        """Integrate queued changes for one project, oldest first."""
        results: list[IntegrationResult] = []
        budget = limit if limit is not None else 50
        for _ in range(max(0, budget)):
            record = self.store.claim_next(project_id, worker_id=self.worker_id)
            if record is None:
                break
            try:
                result = self._process(record)
            except Exception as exc:  # noqa: BLE001 - one change cannot stop the queue
                logger.exception("change %s failed", record.change_id)
                result = self._fail(record, f"integration failed: {exc}")
            results.append(result)
            if stop_when_conflicted and result.status in {
                ChangeStatus.CONFLICTED,
                ChangeStatus.REVISION_REQUESTED,
            }:
                break
        return results

    def status(self, project_id: str) -> dict[str, Any]:
        records = self.store.list(project_id=project_id, limit=1000)
        counts = summarise_queue(records)
        conflicted = [
            {
                "change_id": item.change_id,
                "files": item.proposal.changed_files,
                "attempt": item.proposal.revision_attempt,
                "conflict": item.conflict.to_dict(),
            }
            for item in records
            if item.status in {ChangeStatus.CONFLICTED, ChangeStatus.REVISION_REQUESTED}
        ]
        queued = [
            {
                "change_id": item.change_id,
                "age": self.clock() - item.proposal.created_at,
            }
            for item in records
            if item.status is ChangeStatus.QUEUED
        ]
        head = ""
        clean: bool | None = None
        try:
            head = self.repository.head(project_id)
            clean = self.repository.is_clean(project_id)
        except Exception:  # noqa: BLE001 - status must not fail on a bad repo
            pass
        return {
            "project_id": project_id,
            "head": head,
            "clean": clean,
            "counts": counts,
            "queued": len(queued),
            "oldest_queued_seconds": max((item["age"] for item in queued), default=0.0),
            "conflicted": conflicted,
            "total": len(records),
            "active": sum(1 for item in records if item.status in ACTIVE),
        }

    def audit(
        self, change_id: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        return self.store.audit(change_id, limit)

    def new_change_id(self) -> str:
        return new_change_id()

    # -- internals ------------------------------------------------------
    def _project_lock(self, project_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._project_locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                self._project_locks[project_id] = lock
            return lock

    def _fail(self, record: ChangeRecord, reason: str) -> IntegrationResult:
        for target in (ChangeStatus.FAILED, ChangeStatus.ESCALATED):
            try:
                record.move(target, reason=reason)
                break
            except InvalidTransition:
                continue
        self.store.save(record)
        self.store.append_audit(record.change_id, "failed", {"reason": reason})
        return IntegrationResult(
            change_id=record.change_id,
            status=record.status,
            reason=reason,
            conflict=record.conflict,
        )

    def _process(self, record: ChangeRecord) -> IntegrationResult:
        project = record.project_id
        try:
            head = self.repository.head(project)
        except Exception as exc:  # noqa: BLE001 - an unreadable repo is a failure
            return self._fail(record, f"cannot read the project revision: {exc}")
        # A SHA-shaped string is not a revision. Refuse a proposal whose base
        # does not exist, so "stale" cannot silently become "applied anyway".
        checker = getattr(self.repository, "has_revision", None)
        if callable(checker):
            try:
                known = bool(checker(project, record.proposal.base_revision))
            except Exception:  # noqa: BLE001 - an unreadable repo is not a pass
                known = False
            if not known:
                return self._fail(
                    record,
                    "the base revision "
                    f"{record.proposal.base_revision[:12]} does not exist in "
                    "this project",
                )
        record.stale = head != record.proposal.base_revision
        allowed, why = self.policy.allow_change(record)
        if not allowed:
            record.move(ChangeStatus.REJECTED, reason=why or "refused by policy")
            self.store.save(record)
            self.store.append_audit(record.change_id, "rejected", {"reason": why})
            return IntegrationResult(
                change_id=record.change_id,
                status=record.status,
                reason=why,
                stale=record.stale,
            )
        try:
            clean = self.repository.is_clean(project)
        except Exception as exc:  # noqa: BLE001
            return self._fail(record, f"cannot read the project status: {exc}")
        if not clean:
            return self._fail(
                record,
                "the accepted project has uncommitted changes; integration is "
                "refused until they are committed or discarded",
            )
        record.validation["integrated_base"] = head
        self.store.save(record)

        staging = ""
        try:
            staging = self.repository.create_staging(project, head)
        except Exception as exc:  # noqa: BLE001
            return self._fail(record, f"cannot create a staging tree: {exc}")
        try:
            if record.status is ChangeStatus.CHECKING:
                record.move(
                    ChangeStatus.AUTO_MERGE_READY,
                    reason=f"three-way apply against {head[:12]}",
                )
                self.store.save(record)
            outcome = self.repository.apply_patch(staging, record.proposal.patch)
            record.validation["apply"] = outcome.to_dict()
            self.store.append_audit(
                record.change_id,
                "apply_attempt",
                {
                    "base": head,
                    "stale": record.stale,
                    "ok": outcome.ok,
                    "conflicts": outcome.conflicts,
                },
            )
            if not outcome.ok:
                conflict = ConflictReport(
                    files=outcome.files or list(record.proposal.changed_files),
                    hunks=outcome.conflicts or [outcome.detail[:1000]],
                    detail=outcome.detail[:4000],
                )
                record.move(
                    ChangeStatus.CONFLICTED,
                    reason="the change conflicts with the accepted project state",
                )
                record.conflict = conflict
                self.store.save(record)
                self._handle_revision(record, head, conflict)
                return IntegrationResult(
                    change_id=record.change_id,
                    status=record.status,
                    reason=record.reason,
                    conflict=conflict,
                    stale=record.stale,
                )

            record.move(ChangeStatus.TESTING, reason="deterministic checks")
            self.store.save(record)
            try:
                evidence = self._run_checks(staging)
            except RuntimeError as exc:
                # The runner refused to start a check, or the canonical project
                # changed under one. Both are checked failures, not crashes.
                return self._fail(record, f"a project check was stopped: {exc}")
            record.proposal.test_evidence = evidence
            record.validation["checks"] = [item.to_dict() for item in evidence]
            failed = [item for item in evidence if item.passed is False]
            if failed:
                # The summary carries "exit N" or "timed out after N s", so a
                # timeout is never reported as a generic test failure.
                details = "; ".join(
                    f"{item.command} ({item.summary})" for item in failed[:3]
                )
                return self._fail(record, f"required checks failed: {details}")
            if (
                self.require_checks
                and not evidence
                and not self.allow_unverified_checks
            ):
                return self._fail(
                    record,
                    "no checks are configured and unverified integration is "
                    "disabled (set allow_unverified_checks to override)",
                )
            self.store.save(record)
            try:
                revision = self.repository.commit(
                    staging,
                    "Integrate " + (record.proposal.summary or record.change_id),
                )
            except Exception as exc:  # noqa: BLE001
                return self._fail(record, f"cannot commit the staged change: {exc}")
            record.validation["candidate_revision"] = revision

            review = None
            if self.require_review:
                record.move(ChangeStatus.REVIEW_PENDING, reason="independent review")
                self.store.save(record)
                review = self._run_review(record, head, revision)
                record.validation["review"] = review.to_dict()
                if not review.passed:
                    self.store.save(record)
                    if review.verdict == "escalate":
                        record.move(
                            ChangeStatus.ESCALATED,
                            reason=review.summary or "the reviewer escalated",
                        )
                        self.store.save(record)
                        self.store.append_audit(
                            record.change_id, "review_escalated", review.to_dict()
                        )
                        return IntegrationResult(
                            change_id=record.change_id,
                            status=record.status,
                            reason=record.reason,
                            evidence=evidence,
                            review=review,
                            stale=record.stale,
                        )
                    conflict = ConflictReport(
                        files=list(record.proposal.changed_files),
                        hunks=[
                            str(item.get("issue") or "") for item in review.findings
                        ][:10],
                        detail=review.summary or "the reviewer requires changes",
                    )
                    record.conflict = conflict
                    self.store.save(record)
                    self._handle_revision(
                        record,
                        head,
                        conflict,
                        instructions=(
                            "The independent reviewer requires changes before "
                            "integration. Address each finding with evidence, "
                            "then submit a revised proposal.\n"
                            + "\n".join(
                                f"- {item.get('issue')} ({item.get('evidence')})"
                                for item in review.findings[:10]
                            )
                        ),
                    )
                    return IntegrationResult(
                        change_id=record.change_id,
                        status=record.status,
                        reason=record.reason,
                        evidence=evidence,
                        review=review,
                        conflict=conflict,
                        stale=record.stale,
                    )

            record.move(ChangeStatus.INTEGRATING, reason="fast-forward")
            self.store.save(record)
            with self._project_lock(project):
                current = self.repository.head(project)
                if current != head:
                    return self._requeue(
                        record,
                        f"the project moved from {head[:12]} to {current[:12]} "
                        "during validation",
                    )
                integrated = self.repository.fast_forward(project, revision)
                if not integrated:
                    return self._requeue(
                        record, "the fast-forward was refused; the project moved"
                    )
            record.integration_revision = revision
            record.move(ChangeStatus.INTEGRATED, reason="accepted")
            self.store.save(record)
            self.store.append_audit(
                record.change_id,
                "integrated",
                {
                    "revision": revision,
                    "base": head,
                    "stale": record.stale,
                    "checks": len(evidence),
                    "review": review.to_dict() if review else None,
                },
            )
            return IntegrationResult(
                change_id=record.change_id,
                status=record.status,
                revision=revision,
                evidence=evidence,
                review=review,
                stale=record.stale,
            )
        finally:
            if staging:
                try:
                    self.repository.remove_staging(staging)
                except Exception:  # noqa: BLE001 - cleanup never masks a result
                    logger.warning(
                        "could not remove staging %s", staging, exc_info=True
                    )

    def _run_checks(self, staging: str) -> list[Any]:
        if not self.check_commands:
            return []
        if self.checks is not None:
            return list(self.checks.run(staging, self.check_commands))
        runner = getattr(self.repository, "run_checks", None)
        if callable(runner):
            return list(runner(staging, self.check_commands))
        return []

    def _run_review(self, record: ChangeRecord, head: str, revision: str) -> Any:
        from change_integration_manager.contracts import ReviewVerdict

        if self.reviewer is None:
            if self.allow_unverified_checks:
                record.validation["review_skipped"] = (
                    "no reviewer configured; unverified integration allowed"
                )
                return ReviewVerdict(
                    verdict="pass",
                    summary="review unavailable; explicitly allowed unverified",
                )
            record.validation["review_skipped"] = "no reviewer configured"
            return ReviewVerdict(
                verdict="escalate",
                findings=[
                    {
                        "issue": "review is required but no reviewer is configured",
                        "evidence": "ReviewPort is None",
                        "severity": "high",
                        "required_change": "configure a reviewer",
                    }
                ],
                summary="review unavailable",
            )
        diff = ""
        try:
            diff = self.repository.diff(record.project_id, head, revision)
        except Exception:  # noqa: BLE001 - review can proceed with the patch
            diff = record.proposal.patch
        request = ReviewRequest(
            change=record,
            project_id=record.project_id,
            base_revision=head,
            candidate_revision=revision,
            diff=diff or record.proposal.patch,
            test_evidence=list(record.proposal.test_evidence),
            acceptance_criteria=list(record.proposal.acceptance_criteria),
        )
        try:
            return self.reviewer.review(request)
        except Exception as exc:  # noqa: BLE001 - a reviewer error is not a pass
            from change_integration_manager.contracts import ReviewVerdict

            return ReviewVerdict(
                verdict="escalate",
                findings=[
                    {
                        "issue": f"the reviewer failed: {exc}",
                        "evidence": "ReviewPort raised",
                        "severity": "high",
                        "required_change": "investigate the reviewer",
                    }
                ],
                summary="review failed",
            )

    def _requeue(self, record: ChangeRecord, reason: str) -> IntegrationResult:
        retries = int(record.validation.get("requeues", 0))
        if retries >= self.max_integration_retries:
            return self._fail(record, f"{reason}; retry limit reached")
        record.validation["requeues"] = retries + 1
        record.move(ChangeStatus.REVALIDATING, reason=reason)
        record.move(ChangeStatus.QUEUED, reason="revalidating against the new head")
        self.store.save(record)
        self.store.append_audit(
            record.change_id, "revalidating", {"reason": reason, "retries": retries + 1}
        )
        return IntegrationResult(
            change_id=record.change_id,
            status=record.status,
            reason=reason,
            stale=True,
        )

    def _handle_revision(
        self,
        record: ChangeRecord,
        head: str,
        conflict: ConflictReport,
        *,
        instructions: str = "",
    ) -> None:
        attempt = int(record.proposal.revision_attempt)
        if attempt >= self.max_revision_attempts:
            for target in (ChangeStatus.ESCALATED, ChangeStatus.FAILED):
                try:
                    record.move(
                        target,
                        reason=(
                            f"conflict not resolved after {attempt} revision "
                            "attempts; a person must decide"
                        ),
                    )
                    break
                except InvalidTransition:
                    continue
            self.store.save(record)
            self.store.append_audit(
                record.change_id, "escalated", {"attempts": attempt}
            )
            return
        request = RevisionRequest(
            change_id=record.change_id,
            origin_agent_id=record.proposal.origin_agent_id,
            mission_id=record.proposal.mission_id,
            workspace_id=record.proposal.workspace_id,
            attempt=attempt + 1,
            max_attempts=self.max_revision_attempts,
            base_revision=head,
            instructions=(instructions or REVISION_INSTRUCTIONS),
            conflict=conflict,
            changed_files=list(record.proposal.changed_files),
            summary=record.proposal.summary,
            acceptance_criteria=list(record.proposal.acceptance_criteria),
        )
        record.validation["last_revision_request"] = request.to_dict()
        record.proposal.revision_attempt = attempt + 1
        record.validation["revision_attempt"] = record.proposal.revision_attempt
        record.move(
            ChangeStatus.REVISION_REQUESTED,
            reason=f"revision {attempt + 1} assigned to the originating agent",
        )
        self.store.save(record)
        self.store.append_audit(
            record.change_id,
            "revision_requested",
            {
                "attempt": request.attempt,
                "base_revision": head,
                "agent": request.origin_agent_id,
                "conflict": conflict.to_dict(),
            },
        )
        delivered = False
        if self.dispatcher is not None:
            try:
                delivered = bool(self.dispatcher.request_revision(request))
            except Exception:  # noqa: BLE001 - delivery failure is escalated
                logger.warning(
                    "revision dispatch failed for %s", record.change_id, exc_info=True
                )
                delivered = False
        if not delivered:
            reason = (
                "no revision dispatcher accepted the request"
                if self.dispatcher is not None
                else "no revision dispatcher is configured"
            )
            self._fail_revision_delivery(record, reason)

    def _fail_revision_delivery(self, record: ChangeRecord, reason: str) -> None:
        try:
            record.move(ChangeStatus.ESCALATED, reason=reason)
        except InvalidTransition:
            pass
        self.store.save(record)
        self.store.append_audit(
            record.change_id, "revision_undelivered", {"reason": reason}
        )


StrAny = Mapping[str, Any]

__all__ = ["ChangeIntegrationManager", "REVISION_INSTRUCTIONS"]
