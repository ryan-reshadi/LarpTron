"""Change Integration Manager (CIM).

A standalone service that accepts code changes from independent agents,
integrates the compatible ones into a shared project, and returns conflicts to
the agent that made them.

CIM has no dependency on OpenUltron, on an agent runtime, or on a model
provider. Supply a ``RepositoryPort``, a ``PersistencePort`` and, as needed, a
check runner, reviewer and revision dispatcher.
"""

from __future__ import annotations

from change_integration_manager.contracts import (
    ACTIVE,
    ALLOWED_TRANSITIONS,
    CHANGE_SCHEMA,
    TERMINAL,
    ChangeProposal,
    ChangeRecord,
    ChangeStatus,
    CIMError,
    ConflictReport,
    DuplicateChange,
    IntegrationResult,
    InvalidProposal,
    InvalidTransition,
    PatchOutcome,
    ReviewRequest,
    ReviewVerdict,
    RevisionRequest,
    TestEvidence,
    UnknownChange,
    affected_paths,
    ensure_transition,
    new_change_id,
    propose_patch,
    validate_path,
)
from change_integration_manager.git_repository import (
    GitRepository,
    RepositoryError,
)
from change_integration_manager.ports import (
    AllowAllPolicy,
    CheckRunnerPort,
    NoReview,
    NullDispatcher,
    PersistencePort,
    PolicyPort,
    RepositoryPort,
    ReviewPort,
    RevisionDispatcherPort,
)
from change_integration_manager.service import (
    REVISION_INSTRUCTIONS,
    ChangeIntegrationManager,
)
from change_integration_manager.store import SqliteChangeStore

__all__ = [
    "ACTIVE",
    "ALLOWED_TRANSITIONS",
    "AllowAllPolicy",
    "CHANGE_SCHEMA",
    "CIMError",
    "ChangeIntegrationManager",
    "ChangeProposal",
    "ChangeRecord",
    "ChangeStatus",
    "CheckRunnerPort",
    "ConflictReport",
    "DuplicateChange",
    "GitRepository",
    "IntegrationResult",
    "InvalidProposal",
    "InvalidTransition",
    "NoReview",
    "NullDispatcher",
    "PatchOutcome",
    "PersistencePort",
    "PolicyPort",
    "REVISION_INSTRUCTIONS",
    "RepositoryError",
    "RepositoryPort",
    "ReviewPort",
    "ReviewRequest",
    "ReviewVerdict",
    "RevisionDispatcherPort",
    "RevisionRequest",
    "SqliteChangeStore",
    "TERMINAL",
    "TestEvidence",
    "UnknownChange",
    "affected_paths",
    "ensure_transition",
    "new_change_id",
    "propose_patch",
    "validate_path",
]
