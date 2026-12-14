"""Ports the Change Integration Manager depends on.

Each port is a small Protocol. A host application supplies adapters; CIM has
no import of any host type. The defaults shipped here are opt-in.
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from change_integration_manager.contracts import (
    ChangeRecord,
    PatchOutcome,
    ReviewRequest,
    ReviewVerdict,
    RevisionRequest,
    TestEvidence,
)


@runtime_checkable
class RepositoryPort(Protocol):
    """Version-control operations over a project and a temporary staging tree."""

    def head(self, project_id: str) -> str:
        """The current accepted revision of the project."""

    def is_clean(self, project_id: str) -> bool:
        """True when the accepted tree has no uncommitted changes."""

    def has_revision(self, project_id: str, revision: str) -> bool:
        """True when this commit exists in the project's history."""

    def create_staging(self, project_id: str, base_revision: str) -> str:
        """Create an isolated staging tree at ``base_revision``; return its path."""

    def apply_patch(self, staging_path: str, patch: str) -> PatchOutcome:
        """Apply a unified diff with three-way fallback."""

    def commit(self, staging_path: str, message: str) -> str:
        """Commit the staged tree; return the new revision."""

    def remove_staging(self, staging_path: str) -> None:
        """Discard a staging tree."""

    def fast_forward(self, project_id: str, revision: str) -> bool:
        """Move the accepted project to ``revision`` only if that is safe."""

    def diff(self, project_id: str, base_revision: str, revision: str) -> str:
        """The diff between two revisions, for review evidence."""

    def revert(self, project_id: str, revision: str, message: str) -> str:
        """Create a revert commit for an integrated revision."""


@runtime_checkable
class CheckRunnerPort(Protocol):
    """Runs deterministic project checks inside a staging tree."""

    def run(self, staging_path: str, commands: Sequence[str]) -> list[TestEvidence]:
        """Run each command and report pass/fail with raw output."""


@runtime_checkable
class ReviewPort(Protocol):
    """An independent review service. May be a model, a human or a policy."""

    def review(self, request: ReviewRequest) -> ReviewVerdict:
        """Return pass, revise or escalate with findings."""


@runtime_checkable
class RevisionDispatcherPort(Protocol):
    """Sends a revision request back to the originating agent."""

    def request_revision(self, request: RevisionRequest) -> bool:
        """True when the request was delivered."""


@runtime_checkable
class PersistencePort(Protocol):
    """Durable queue, records and audit. Must be safe across threads."""

    def save(self, record: ChangeRecord) -> None:
        """Insert or replace one record."""

    def load(self, change_id: str) -> ChangeRecord | None:
        """One record, or ``None``."""

    def list(
        self,
        *,
        project_id: str | None = None,
        statuses: Sequence[str] | None = None,
        limit: int = 100,
    ) -> list[ChangeRecord]:
        """Records in creation order."""

    def claim_next(self, project_id: str, *, worker_id: str) -> ChangeRecord | None:
        """Atomically move the oldest queued record to CHECKING."""

    def requeue_unfinished(self) -> list[ChangeRecord]:
        """After a restart, move unfinished claims back to QUEUED."""

    def append_audit(
        self, change_id: str, event: str, data: Mapping[str, Any] | None = None
    ) -> None:
        """Append one audit event. Never overwrites history."""

    def audit(
        self, change_id: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Audit events, newest last."""


@runtime_checkable
class PolicyPort(Protocol):
    """Authorization decisions made outside CIM."""

    def allow_change(self, record: ChangeRecord) -> tuple[bool, str]:
        """True when this change may be integrated under host policy."""


class AllowAllPolicy:
    """A policy for standalone use and tests."""

    def allow_change(self, record: ChangeRecord) -> tuple[bool, str]:
        return True, ""


class NoReview:
    """A reviewer that refuses to claim a review happened."""

    def review(self, request: ReviewRequest) -> ReviewVerdict:
        return ReviewVerdict(
            verdict="escalate",
            findings=[
                {
                    "issue": "no reviewer is configured",
                    "evidence": "ReviewPort is not supplied",
                    "severity": "high",
                    "required_change": (
                        "configure a reviewer or disable the review gate"
                    ),
                }
            ],
            summary="review required but unavailable",
        )


class NullDispatcher:
    """A dispatcher that accepts requests but records nothing."""

    def request_revision(self, request: RevisionRequest) -> bool:
        return True


__all__ = [
    "AllowAllPolicy",
    "CheckRunnerPort",
    "NoReview",
    "NullDispatcher",
    "PersistencePort",
    "PolicyPort",
    "RepositoryPort",
    "ReviewPort",
    "RevisionDispatcherPort",
]
