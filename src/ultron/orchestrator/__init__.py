"""OpenUltron orchestration layer.

OpenUltron owns conversations, tasks, missions, scheduling, workspaces,
integration and acceptance. Reasoning is outsourced to a hosted model through
an agent runtime; paid and local inference are refused in code.

The Change Integration Manager lives in the separate
``change_integration_manager`` package so it can be used on its own.
"""

from __future__ import annotations

from ultron.orchestrator.actions import ApplyResult, ProposalApplier
from ultron.orchestrator.cim_adapter import (
    OrchestratorReviewer,
    ProjectRepositories,
    StoreRevisionDispatcher,
    build_cim,
    project_key,
)
from ultron.orchestrator.commands import CommandOutcome, CommandService
from ultron.orchestrator.config import ConfigError, OrchestratorConfig
from ultron.orchestrator.context import (
    ConversationContext,
    build_context,
    resolve_reference,
)
from ultron.orchestrator.conversations import ConversationManager, SubmissionResult
from ultron.orchestrator.missions import MissionService
from ultron.orchestrator.models import (
    ChangeState,
    Conversation,
    InvalidProposal,
    InvalidState,
    Lane,
    Message,
    MessageState,
    Mission,
    MissionState,
    Modality,
    NotFound,
    OrchestratorError,
    PolicyViolation,
    ProjectChange,
    ProposalOperation,
    QueueItem,
    Role,
    SessionState,
    StaleVersion,
    Task,
    TaskState,
)
from ultron.orchestrator.permissions import (
    Decision,
    Permission,
    PermissionDenied,
    PermissionPolicy,
)
from ultron.orchestrator.proposals import (
    MissionDraft,
    Proposal,
    TaskDraft,
    parse_proposal,
)
from ultron.orchestrator.providers import (
    CostDecision,
    ModelEntry,
    ModelRegistry,
    ProviderUnavailable,
    ZeroSpendPolicy,
    select_model,
)
from ultron.orchestrator.review import (
    AcceptanceCheck,
    Reviewer,
    ReviewOutcome,
    accept,
    acceptance_checks,
)
from ultron.orchestrator.roles import IMPLEMENTER, REVIEWER, SUPERVISOR
from ultron.orchestrator.router import Command, parse_command
from ultron.orchestrator.runtime import (
    AgentRuntime,
    CancellationToken,
    FakeRuntime,
    OpenCodeRuntime,
    RuntimeRequest,
    RuntimeResult,
)
from ultron.orchestrator.scheduler import JobResult, MissionScheduler
from ultron.orchestrator.service import (
    Orchestrator,
    get_orchestrator,
    reset_orchestrator,
    set_orchestrator,
)
from ultron.orchestrator.speech import SpeechIO, SpeechUnavailable
from ultron.orchestrator.store import OrchestratorStore
from ultron.orchestrator.supervisor import Supervisor, extract_json, parse_review
from ultron.orchestrator.workspace import (
    CommandRefused,
    WorkspaceError,
    WorkspaceManager,
    validate_command,
    validate_project_path,
)

__all__ = [
    "AcceptanceCheck",
    "AgentRuntime",
    "ApplyResult",
    "CancellationToken",
    "ChangeState",
    "Command",
    "CommandOutcome",
    "CommandRefused",
    "CommandService",
    "ConfigError",
    "Conversation",
    "ConversationContext",
    "Decision",
    "ConversationManager",
    "CostDecision",
    "FakeRuntime",
    "IMPLEMENTER",
    "InvalidProposal",
    "InvalidState",
    "JobResult",
    "Lane",
    "Message",
    "MessageState",
    "Mission",
    "MissionDraft",
    "MissionScheduler",
    "MissionService",
    "MissionState",
    "ModelEntry",
    "ModelRegistry",
    "Modality",
    "NotFound",
    "OpenCodeRuntime",
    "Orchestrator",
    "OrchestratorConfig",
    "OrchestratorError",
    "OrchestratorReviewer",
    "OrchestratorStore",
    "Permission",
    "PermissionDenied",
    "PermissionPolicy",
    "PolicyViolation",
    "ProjectChange",
    "ProjectRepositories",
    "Proposal",
    "ProposalApplier",
    "ProposalOperation",
    "ProviderUnavailable",
    "QueueItem",
    "REVIEWER",
    "ReviewOutcome",
    "Reviewer",
    "Role",
    "RuntimeRequest",
    "RuntimeResult",
    "SUPERVISOR",
    "SessionState",
    "SpeechIO",
    "SpeechUnavailable",
    "StaleVersion",
    "StoreRevisionDispatcher",
    "SubmissionResult",
    "Supervisor",
    "Task",
    "TaskDraft",
    "TaskState",
    "WorkspaceError",
    "WorkspaceManager",
    "ZeroSpendPolicy",
    "accept",
    "acceptance_checks",
    "build_cim",
    "build_context",
    "extract_json",
    "get_orchestrator",
    "parse_command",
    "parse_proposal",
    "parse_review",
    "project_key",
    "reset_orchestrator",
    "resolve_reference",
    "select_model",
    "set_orchestrator",
    "validate_command",
    "validate_project_path",
]
