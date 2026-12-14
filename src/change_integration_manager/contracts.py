"""Data contracts for the Change Integration Manager.

This module has no dependency on OpenUltron, on a model provider, or on a
database. A consumer supplies identifiers and a unified diff; CIM validates
them against a closed contract before it queues anything.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

CHANGE_SCHEMA = "cim.change.v1"
MAX_PATCH_CHARS = 2_000_000
MAX_SUMMARY = 4000
MAX_ITEMS = 100

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")
_COMMIT_RE = re.compile(r"^\S{4,80}$")
_DIFF_HEADER = re.compile(r"^(?:diff --git a/(\S+) b/(\S+)|(?:---|\+\+\+) (\S+))$")

PROTECTED_NAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        ".netrc",
        ".pgpass",
        "credentials.json",
        "cloud-keys.env",
        "secrets.env",
        ".npmrc",
        ".pypirc",
    }
)
PROTECTED_DIRS = (
    ".git/",
    ".ssh/",
    ".aws/",
    ".gnupg/",
    "node_modules/",
    ".venv/",
)


class CIMError(RuntimeError):
    """Base class for a refused or failed CIM operation."""


class InvalidProposal(CIMError):
    """The proposal does not match the contract."""


class UnknownChange(CIMError):
    """No change with this id."""


class InvalidTransition(CIMError):
    """The requested status change is not part of the lifecycle."""


class DuplicateChange(CIMError):
    """A change with this id was already submitted."""


class ChangeStatus(str, Enum):
    QUEUED = "queued"
    CHECKING = "checking"
    AUTO_MERGE_READY = "auto_merge_ready"
    CONFLICTED = "conflicted"
    REVISION_REQUESTED = "revision_requested"
    REVISION_IN_PROGRESS = "revision_in_progress"
    REVALIDATING = "revalidating"
    TESTING = "testing"
    REVIEW_PENDING = "review_pending"
    INTEGRATING = "integrating"
    INTEGRATED = "integrated"
    REJECTED = "rejected"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"
    FAILED = "failed"


ALLOWED_TRANSITIONS: dict[ChangeStatus, frozenset[ChangeStatus]] = {
    ChangeStatus.QUEUED: frozenset(
        {
            ChangeStatus.CHECKING,
            ChangeStatus.CANCELLED,
            ChangeStatus.REJECTED,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.CHECKING: frozenset(
        {
            ChangeStatus.QUEUED,
            ChangeStatus.AUTO_MERGE_READY,
            ChangeStatus.CONFLICTED,
            ChangeStatus.REVALIDATING,
            ChangeStatus.CANCELLED,
            ChangeStatus.REJECTED,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.AUTO_MERGE_READY: frozenset(
        {
            ChangeStatus.TESTING,
            ChangeStatus.CHECKING,
            ChangeStatus.CONFLICTED,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.TESTING: frozenset(
        {
            ChangeStatus.REVIEW_PENDING,
            ChangeStatus.AUTO_MERGE_READY,
            ChangeStatus.REVISION_REQUESTED,
            ChangeStatus.REVALIDATING,
            ChangeStatus.INTEGRATING,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.REVIEW_PENDING: frozenset(
        {
            ChangeStatus.INTEGRATING,
            ChangeStatus.REVISION_REQUESTED,
            ChangeStatus.ESCALATED,
            ChangeStatus.REJECTED,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.INTEGRATING: frozenset(
        {
            ChangeStatus.INTEGRATED,
            ChangeStatus.REVALIDATING,
            ChangeStatus.QUEUED,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.REVALIDATING: frozenset(
        {ChangeStatus.QUEUED, ChangeStatus.CHECKING, ChangeStatus.FAILED}
    ),
    ChangeStatus.CONFLICTED: frozenset(
        {
            ChangeStatus.REVISION_REQUESTED,
            ChangeStatus.REVALIDATING,
            ChangeStatus.ESCALATED,
            ChangeStatus.CANCELLED,
            ChangeStatus.REJECTED,
        }
    ),
    ChangeStatus.REVISION_REQUESTED: frozenset(
        {
            ChangeStatus.REVISION_IN_PROGRESS,
            ChangeStatus.ESCALATED,
            ChangeStatus.CANCELLED,
            ChangeStatus.QUEUED,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.REVISION_IN_PROGRESS: frozenset(
        {
            ChangeStatus.REVALIDATING,
            ChangeStatus.QUEUED,
            ChangeStatus.ESCALATED,
            ChangeStatus.CANCELLED,
            ChangeStatus.FAILED,
        }
    ),
    ChangeStatus.INTEGRATED: frozenset(),
    ChangeStatus.REJECTED: frozenset(),
    ChangeStatus.ESCALATED: frozenset(),
    ChangeStatus.CANCELLED: frozenset(),
    ChangeStatus.FAILED: frozenset({ChangeStatus.QUEUED}),
}

TERMINAL: frozenset[ChangeStatus] = frozenset(
    {
        ChangeStatus.INTEGRATED,
        ChangeStatus.REJECTED,
        ChangeStatus.ESCALATED,
        ChangeStatus.CANCELLED,
    }
)

# A change in one of these states still holds work in the queue.
ACTIVE: frozenset[ChangeStatus] = frozenset(
    status for status in ChangeStatus if status not in TERMINAL
)


def new_change_id() -> str:
    return f"change-{uuid.uuid4().hex[:12]}"


def ensure_transition(current: ChangeStatus, target: ChangeStatus) -> None:
    if current is target:
        return
    if target not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(
            f"change cannot move from {current.value} to {target.value}"
        )


def _text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise InvalidProposal(f"{name} must be text")
    cleaned = value.strip()
    if not cleaned:
        raise InvalidProposal(f"{name} cannot be empty")
    if len(cleaned) > limit:
        raise InvalidProposal(f"{name} is longer than {limit} characters")
    return cleaned


def _optional_text(value: Any, name: str, limit: int) -> str:
    if value in (None, ""):
        return ""
    return _text(value, name, limit)


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value.strip()):
        raise InvalidProposal(f"{name} must be a stable identifier")
    return value.strip()


def _string_list(value: Any, name: str, limit: int = MAX_ITEMS) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, (list, tuple)) or len(value) > limit:
        raise InvalidProposal(f"{name} must be a list of at most {limit} strings")
    return [_text(item, f"{name}[]", 2000) for item in value]


def validate_path(path: str) -> str:
    """A project-relative path that cannot escape or name a secret."""
    if not isinstance(path, str):
        raise InvalidProposal("changed file paths must be text")
    cleaned = path.strip()
    if not cleaned:
        raise InvalidProposal("a changed file path cannot be empty")
    if len(cleaned) > 400:
        raise InvalidProposal(f"path {cleaned[:40]!r} is longer than 400 characters")
    if cleaned.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", cleaned):
        raise InvalidProposal(f"path {cleaned!r} must be relative to the project")
    if "\\" in cleaned:
        raise InvalidProposal(f"path {cleaned!r} must use forward slashes")
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    if not parts:
        raise InvalidProposal(f"path {cleaned!r} does not name a file")
    if any(part == ".." for part in parts):
        raise InvalidProposal(f"path {cleaned!r} escapes the project")
    lowered = [part.lower() for part in parts]
    if lowered[-1] in PROTECTED_NAMES:
        raise InvalidProposal(f"path {cleaned!r} is a protected file")
    joined = "/".join(lowered) + ("/" if cleaned.endswith("/") else "")
    for directory in PROTECTED_DIRS:
        if joined.startswith(directory) or f"/{directory}" in f"/{joined}":
            raise InvalidProposal(f"path {cleaned!r} is inside a protected directory")
    return "/".join(parts)


def affected_paths(patch: str) -> list[str]:
    """Every path a unified diff touches, from its headers."""
    if not isinstance(patch, str) or not patch.strip():
        raise InvalidProposal("patch cannot be empty")
    if len(patch) > MAX_PATCH_CHARS:
        raise InvalidProposal(f"patch is larger than {MAX_PATCH_CHARS} characters")
    found: list[str] = []
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if (
                len(parts) >= 4
                and parts[2].startswith("a/")
                and parts[3].startswith("b/")
            ):
                path = parts[3][2:]
                if path not in found:
                    found.append(path)
            continue
        if line.startswith("+++ ") or line.startswith("--- "):
            raw = line[4:].strip()
            if raw in {"/dev/null", ""}:
                continue
            if raw.startswith("a/") or raw.startswith("b/"):
                raw = raw[2:]
            if raw not in found:
                found.append(raw)
    if not found:
        raise InvalidProposal("patch contains no file changes")
    for path in found:
        validate_path(path)
    return found


@dataclass
class TestEvidence:
    command: str
    passed: bool | None = None
    summary: str = ""
    output: str = ""
    duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "passed": self.passed,
            "summary": self.summary,
            "output": self.output,
            "duration_seconds": self.duration_seconds,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "TestEvidence":
        return cls(
            command=str(data.get("command") or "")[:400],
            passed=data.get("passed"),
            summary=str(data.get("summary") or "")[:2000],
            output=str(data.get("output") or "")[:20000],
            duration_seconds=float(data.get("duration_seconds") or 0.0),
        )


@dataclass
class ChangeProposal:
    """What an agent submits. Generic ids only; no OpenUltron types."""

    change_id: str
    project_id: str
    mission_id: str
    task_id: str
    origin_agent_id: str
    workspace_id: str
    base_revision: str
    changed_files: list[str]
    patch: str
    summary: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)
    test_evidence: list[TestEvidence] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    revision_attempt: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    schema: str = CHANGE_SCHEMA

    def validate(self) -> "ChangeProposal":
        if self.schema != CHANGE_SCHEMA:
            raise InvalidProposal(f"unsupported change schema {self.schema!r}")
        self.change_id = _identifier(self.change_id, "change_id")
        self.project_id = _identifier(self.project_id, "project_id")
        self.mission_id = _identifier(self.mission_id, "mission_id")
        self.task_id = _optional_text(self.task_id, "task_id", 200)
        self.origin_agent_id = _identifier(self.origin_agent_id, "origin_agent_id")
        self.workspace_id = _identifier(self.workspace_id, "workspace_id")
        base = _text(self.base_revision, "base_revision", 200)
        if not _COMMIT_RE.match(base):
            raise InvalidProposal(
                "base_revision must be the version-control revision the change "
                "was made from"
            )
        self.base_revision = base
        declared = [validate_path(path) for path in self.changed_files]
        if not declared:
            raise InvalidProposal("changed_files cannot be empty")
        if len(declared) > MAX_ITEMS:
            raise InvalidProposal(f"changed_files has more than {MAX_ITEMS} paths")
        if len(set(declared)) != len(declared):
            raise InvalidProposal("changed_files lists a path twice")
        touched = affected_paths(self.patch)
        missing = [path for path in touched if path not in declared]
        if missing:
            raise InvalidProposal(
                "the patch touches paths that are not declared: "
                + ", ".join(sorted(missing)[:5])
            )
        undeclared = [path for path in declared if path not in touched]
        if undeclared:
            raise InvalidProposal(
                "changed_files names paths the patch does not change: "
                + ", ".join(sorted(undeclared)[:5])
            )
        self.changed_files = declared
        self.summary = _optional_text(self.summary, "summary", MAX_SUMMARY)
        self.acceptance_criteria = _string_list(
            self.acceptance_criteria, "acceptance_criteria"
        )
        if self.revision_attempt < 0 or self.revision_attempt > 100:
            raise InvalidProposal("revision_attempt must be from 0 to 100")
        if not isinstance(self.metadata, Mapping):
            raise InvalidProposal("metadata must be an object")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "change_id": self.change_id,
            "project_id": self.project_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "origin_agent_id": self.origin_agent_id,
            "workspace_id": self.workspace_id,
            "base_revision": self.base_revision,
            "changed_files": list(self.changed_files),
            "patch": self.patch,
            "summary": self.summary,
            "acceptance_criteria": list(self.acceptance_criteria),
            "test_evidence": [item.to_dict() for item in self.test_evidence],
            "created_at": self.created_at,
            "revision_attempt": self.revision_attempt,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "ChangeProposal":
        if not isinstance(data, Mapping):
            raise InvalidProposal("a proposal must be an object")
        evidence_raw = data.get("test_evidence") or []
        if not isinstance(evidence_raw, list) or len(evidence_raw) > MAX_ITEMS:
            raise InvalidProposal("test_evidence must be a list")
        evidence = [
            TestEvidence.from_mapping(item)
            for item in evidence_raw
            if isinstance(item, Mapping)
        ]
        proposal = cls(
            change_id=data.get("change_id") or new_change_id(),
            project_id=str(data.get("project_id") or ""),
            mission_id=str(data.get("mission_id") or ""),
            task_id=str(data.get("task_id") or ""),
            origin_agent_id=str(data.get("origin_agent_id") or ""),
            workspace_id=str(data.get("workspace_id") or ""),
            base_revision=str(data.get("base_revision") or ""),
            changed_files=list(data.get("changed_files") or []),
            patch=str(data.get("patch") or ""),
            summary=str(data.get("summary") or ""),
            acceptance_criteria=list(data.get("acceptance_criteria") or []),
            test_evidence=evidence,
            created_at=float(data.get("created_at") or time.time()),
            revision_attempt=int(data.get("revision_attempt") or 0),
            metadata=dict(data.get("metadata") or {}),
            schema=str(data.get("schema") or CHANGE_SCHEMA),
        )
        return proposal.validate()


@dataclass
class ConflictReport:
    files: list[str] = field(default_factory=list)
    hunks: list[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "files": list(self.files),
            "hunks": list(self.hunks),
            "detail": self.detail,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "ConflictReport":
        return cls(
            files=[str(item) for item in data.get("files") or []],
            hunks=[str(item) for item in data.get("hunks") or []],
            detail=str(data.get("detail") or ""),
        )


@dataclass
class ChangeRecord:
    proposal: ChangeProposal
    status: ChangeStatus = ChangeStatus.QUEUED
    attempts: int = 0
    priority: int = 0
    conflict: ConflictReport = field(default_factory=ConflictReport)
    validation: dict[str, Any] = field(default_factory=dict)
    integration_revision: str = ""
    reason: str = ""
    stale: bool = False
    history: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)

    @property
    def change_id(self) -> str:
        return self.proposal.change_id

    @property
    def project_id(self) -> str:
        return self.proposal.project_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "project_id": self.project_id,
            "mission_id": self.proposal.mission_id,
            "task_id": self.proposal.task_id,
            "origin_agent_id": self.proposal.origin_agent_id,
            "workspace_id": self.proposal.workspace_id,
            "base_revision": self.proposal.base_revision,
            "status": self.status.value,
            "summary": self.proposal.summary,
            "acceptance_criteria": list(self.proposal.acceptance_criteria),
            "changed_files": list(self.proposal.changed_files),
            "attempts": self.attempts,
            "revision_attempt": self.proposal.revision_attempt,
            "priority": self.priority,
            "conflict": self.conflict.to_dict(),
            "validation": dict(self.validation),
            "integration_revision": self.integration_revision,
            "reason": self.reason,
            "stale": self.stale,
            "test_evidence": [item.to_dict() for item in self.proposal.test_evidence],
            "metadata": dict(self.proposal.metadata),
            "revision": self.proposal.revision_attempt,
            "created_at": self.proposal.created_at,
            "updated_at": self.updated_at,
            "history": [dict(item) for item in self.history],
            "patch_chars": len(self.proposal.patch),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ChangeRecord":
        proposal = ChangeProposal.from_mapping(
            {
                **dict(data),
                "schema": CHANGE_SCHEMA,
                "changed_files": data.get("changed_files") or [],
                "patch": data.get("patch") or "",
            }
        )
        return cls(
            proposal=proposal,
            status=ChangeStatus(str(data.get("status") or ChangeStatus.QUEUED.value)),
            attempts=int(data.get("attempts") or 0),
            priority=int(data.get("priority") or 0),
            conflict=ConflictReport.from_mapping(data.get("conflict") or {}),
            validation=dict(data.get("validation") or {}),
            integration_revision=str(data.get("integration_revision") or ""),
            reason=str(data.get("reason") or ""),
            stale=bool(data.get("stale")),
            history=list(data.get("history") or []),
            updated_at=float(data.get("updated_at") or time.time()),
        )

    def move(self, target: ChangeStatus, *, reason: str = "") -> None:
        ensure_transition(self.status, target)
        self.history.append(
            {
                "from": self.status.value,
                "to": target.value,
                "reason": reason[:2000],
                "at": time.time(),
            }
        )
        self.status = target
        if reason:
            self.reason = reason[:2000]
        self.updated_at = time.time()


@dataclass
class PatchOutcome:
    ok: bool
    conflicts: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "conflicts": list(self.conflicts),
            "files": list(self.files),
            "detail": self.detail,
        }


@dataclass
class ReviewVerdict:
    verdict: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    reviewer: str = ""

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "findings": [dict(item) for item in self.findings],
            "summary": self.summary,
            "reviewer": self.reviewer,
        }


@dataclass
class ReviewRequest:
    change: ChangeRecord
    project_id: str
    base_revision: str
    candidate_revision: str
    diff: str
    test_evidence: list[TestEvidence] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)


@dataclass
class RevisionRequest:
    change_id: str
    origin_agent_id: str
    mission_id: str
    workspace_id: str
    attempt: int
    max_attempts: int
    base_revision: str
    instructions: str
    conflict: ConflictReport
    changed_files: list[str]
    summary: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "origin_agent_id": self.origin_agent_id,
            "mission_id": self.mission_id,
            "workspace_id": self.workspace_id,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "base_revision": self.base_revision,
            "instructions": self.instructions,
            "conflict": self.conflict.to_dict(),
            "changed_files": list(self.changed_files),
            "summary": self.summary,
            "acceptance_criteria": list(self.acceptance_criteria),
        }


@dataclass
class IntegrationResult:
    change_id: str
    status: ChangeStatus
    revision: str = ""
    reason: str = ""
    conflict: ConflictReport = field(default_factory=ConflictReport)
    evidence: list[TestEvidence] = field(default_factory=list)
    review: ReviewVerdict | None = None
    stale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "status": self.status.value,
            "revision": self.revision,
            "reason": self.reason,
            "conflict": self.conflict.to_dict(),
            "evidence": [item.to_dict() for item in self.evidence],
            "review": self.review.to_dict() if self.review else None,
            "stale": self.stale,
        }


def propose_patch(
    *,
    change_id: str,
    project_id: str,
    mission_id: str,
    agent_id: str,
    workspace_id: str,
    base_revision: str,
    path: str,
    old: str,
    new: str,
    summary: str = "",
) -> ChangeProposal:
    """Helper for tests and simple callers: build a one-file unified diff."""
    import difflib

    safe = validate_path(path)
    diff = "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{safe}",
            tofile=f"b/{safe}",
            n=3,
        )
    )
    return ChangeProposal(
        change_id=change_id,
        project_id=project_id,
        mission_id=mission_id,
        task_id="",
        origin_agent_id=agent_id,
        workspace_id=workspace_id,
        base_revision=base_revision,
        changed_files=[safe],
        patch=(
            f"diff --git a/{safe} b/{safe}\n"
            + (diff if diff else f"--- a/{safe}\n+++ b/{safe}\n")
        ),
        summary=summary,
    ).validate()


def status_set(values: Iterable[str]) -> set[ChangeStatus]:
    return {ChangeStatus(value) for value in values}


def summarise_queue(records: Sequence[ChangeRecord]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        counts[record.status.value] = counts.get(record.status.value, 0) + 1
    return counts


__all__ = [
    "ACTIVE",
    "ALLOWED_TRANSITIONS",
    "CHANGE_SCHEMA",
    "CIMError",
    "ChangeProposal",
    "ChangeRecord",
    "ChangeStatus",
    "ConflictReport",
    "DuplicateChange",
    "InvalidProposal",
    "InvalidTransition",
    "IntegrationResult",
    "MAX_PATCH_CHARS",
    "PROTECTED_DIRS",
    "PROTECTED_NAMES",
    "PatchOutcome",
    "ReviewRequest",
    "ReviewVerdict",
    "RevisionRequest",
    "TERMINAL",
    "TestEvidence",
    "UnknownChange",
    "affected_paths",
    "ensure_transition",
    "new_change_id",
    "propose_patch",
    "status_set",
    "summarise_queue",
    "validate_path",
]
