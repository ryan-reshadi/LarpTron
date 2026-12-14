"""Service broker for OpenUltron.

One broker instance serves every caller: worker protocol messages, future
workflow steps, the HUD and an optional MCP adapter. All of them pass the same
policy, approval, idempotency, rate-limit and audit checks.
"""

from __future__ import annotations

import threading
from typing import Any

from ultron.broker.base import (
    Access,
    Approval,
    ApprovalInvalid,
    ApprovalRequired,
    BrokerError,
    BrokerResult,
    DuplicateOperation,
    ExternalServiceError,
    IdempotencyConflict,
    IntegrationUnavailable,
    InvalidParameters,
    Operation,
    OperationDenied,
    OperationOutcomeUncertain,
    OperationTimeout,
    Parameter,
    PayloadTooLarge,
    RateLimited,
    UnknownOperation,
    UnknownService,
    VerificationFailed,
    payload_hash,
    redact,
)
from ultron.broker.core import BrokerPolicy, Integration, ServiceBroker
from ultron.broker.integrations import GitHubIntegration, NotionIntegration
from ultron.broker.store import BrokerStore
from ultron.broker.workspace import WorkspaceIntegration

_LOCK = threading.Lock()
_BROKER: ServiceBroker | None = None


def build_broker(
    *,
    policy: BrokerPolicy | None = None,
    store: BrokerStore | None = None,
    approvals: Any = None,
    notion: NotionIntegration | None = None,
    github: GitHubIntegration | None = None,
    workspace: WorkspaceIntegration | None = None,
) -> ServiceBroker:
    """Build a broker with the integrations that ship today.

    Nothing is enabled until ``ULTRON_BROKER_SERVICES`` names a service, and no
    write is allowed until ``ULTRON_BROKER_ALLOW_WRITES=1``.
    """
    if approvals is None:
        from ultron.tools.approval_store import ApprovalStore

        approvals = ApprovalStore()
    broker = ServiceBroker(
        policy=policy or BrokerPolicy(),
        store=store or BrokerStore(),
        approvals=approvals,
    )
    broker.register(notion or NotionIntegration())
    broker.register(github or GitHubIntegration())
    broker.register(workspace or WorkspaceIntegration())
    return broker


def get_broker() -> ServiceBroker:
    """Process-wide broker used by routes and the worker protocol."""
    global _BROKER
    with _LOCK:
        if _BROKER is None:
            _BROKER = build_broker()
        return _BROKER


def set_broker(broker: ServiceBroker | None) -> None:
    global _BROKER
    with _LOCK:
        _BROKER = broker


def reset_broker() -> None:
    global _BROKER
    with _LOCK:
        broker = _BROKER
        _BROKER = None
    if broker is not None:
        broker.close()


__all__ = [
    "Access",
    "Approval",
    "ApprovalInvalid",
    "ApprovalRequired",
    "BrokerError",
    "BrokerPolicy",
    "BrokerResult",
    "BrokerStore",
    "DuplicateOperation",
    "ExternalServiceError",
    "GitHubIntegration",
    "IdempotencyConflict",
    "Integration",
    "IntegrationUnavailable",
    "InvalidParameters",
    "NotionIntegration",
    "Operation",
    "OperationDenied",
    "OperationOutcomeUncertain",
    "OperationTimeout",
    "Parameter",
    "PayloadTooLarge",
    "RateLimited",
    "ServiceBroker",
    "UnknownOperation",
    "UnknownService",
    "VerificationFailed",
    "WorkspaceIntegration",
    "build_broker",
    "get_broker",
    "payload_hash",
    "redact",
    "reset_broker",
    "set_broker",
]
