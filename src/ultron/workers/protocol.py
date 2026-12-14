"""Structured worker communication protocol, version 1.

A reasoning worker may ask for information, request an action, report
progress, propose a decomposition, ask for approval, send a final report or
report an error. Every message is strict JSON with a bounded size and a known
shape. OpenUltron validates it, records it, applies policy, executes permitted
broker operations and returns a correlated response.

The worker never gains permission by claiming it. ``required_permissions`` and
``approval`` in a message are recorded as claims and ignored for policy.
"""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

from ultron.broker.base import (
    ApprovalRequired,
    BrokerError,
    OperationDenied,
    redact,
)
from ultron.broker.core import ServiceBroker
from ultron.workers.base import TaskNotFound, TaskStatus, WorkerError
from ultron.workers.store import TaskRecord, WorkerStore

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "1"

#: Whole-message cap. It is larger than the string cap so one maximum-length
#: string still fits inside an otherwise valid envelope.
MAX_MESSAGE_BYTES = 96 * 1024
MAX_STRING = 60 * 1024
MAX_DEPTH = 8
MAX_NODES = 512
MAX_KEYS = 64
MAX_KEY_LENGTH = 64
MAX_IDENTIFIER = 128
MAX_PERMISSIONS = 16
MAX_SUBTASKS = 6
MAX_ARTIFACTS = 20

_IDENTIFIER_CHARS = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-"
)

DEFAULT_MAX_MESSAGES = 40
DEFAULT_MAX_INFORMATION_REQUESTS = 12
DEFAULT_MAX_ACTION_REQUESTS = 12
DEFAULT_MAX_DECOMPOSITIONS = 2


class MessageType(str, Enum):
    INFORMATION_REQUEST = "information_request"
    ACTION_REQUEST = "action_request"
    TASK_DECOMPOSITION = "task_decomposition"
    PROGRESS_UPDATE = "progress_update"
    APPROVAL_REQUEST = "approval_request"
    FINAL_REPORT = "final_report"
    ERROR = "error"


class ProtocolError(WorkerError):
    """A protocol message was refused. The code is stable and safe to show."""

    code = "protocol_error"


class UnsupportedVersion(ProtocolError):
    code = "unsupported_protocol_version"


class UnknownMessageType(ProtocolError):
    code = "unknown_message_type"


class MalformedMessage(ProtocolError):
    code = "malformed_message"


class MessageTooLarge(ProtocolError):
    code = "message_too_large"


class CorrelationError(ProtocolError):
    code = "correlation_error"


class RoundLimitExceeded(ProtocolError):
    code = "round_limit_exceeded"


class NotPermitted(ProtocolError):
    code = "not_permitted"


class DuplicateMessage(ProtocolError):
    code = "duplicate_message"


_ALLOWED_KEYS = frozenset(
    {
        "protocol_version",
        "type",
        "workflow_id",
        "request_id",
        "worker_id",
        "created_at",
        "response_to",
        "service",
        "operation",
        "parameters",
        "required_permissions",
        "approval",
        "timeout_seconds",
        "idempotency_key",
        "approval_id",
        "message",
        "progress",
        "phase",
        "summary",
        "subtasks",
        "artifacts",
        "warnings",
        "error",
        "code",
    }
)

_REQUIRED = {
    MessageType.INFORMATION_REQUEST: {"service", "operation"},
    MessageType.ACTION_REQUEST: {"service", "operation"},
    MessageType.APPROVAL_REQUEST: {"service", "operation"},
    MessageType.TASK_DECOMPOSITION: {"subtasks"},
    MessageType.PROGRESS_UPDATE: set(),
    MessageType.FINAL_REPORT: {"summary"},
    MessageType.ERROR: {"error"},
}


@dataclass(frozen=True)
class Envelope:
    type: MessageType
    workflow_id: str
    request_id: str
    worker_id: str
    service: str = ""
    operation: str = ""
    parameters: Mapping[str, Any] = field(default_factory=dict)
    response_to: str = ""
    approval_id: str = ""
    idempotency_key: str = ""
    message: str = ""
    progress: float | None = None
    phase: str = ""
    summary: str = ""
    subtasks: tuple[Mapping[str, Any], ...] = ()
    artifacts: tuple[Mapping[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()
    error: str = ""
    error_code: str = ""
    claimed_permissions: tuple[str, ...] = ()
    claimed_approval: str = ""
    claimed_timeout: float | None = None
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": PROTOCOL_VERSION,
            "type": self.type.value,
            "workflow_id": self.workflow_id,
            "request_id": self.request_id,
            "worker_id": self.worker_id,
            "created_at": self.created_at,
            "response_to": self.response_to or None,
            "service": self.service or None,
            "operation": self.operation or None,
            "parameters": dict(self.parameters),
            "required_permissions": list(self.claimed_permissions),
            "approval": self.claimed_approval or None,
            "timeout_seconds": self.claimed_timeout,
            "idempotency_key": self.idempotency_key or None,
            "approval_id": self.approval_id or None,
            "message": self.message,
            "progress": self.progress,
            "phase": self.phase,
            "summary": self.summary,
            "subtasks": [dict(item) for item in self.subtasks],
            "artifacts": [dict(item) for item in self.artifacts],
            "warnings": list(self.warnings),
            "error": self.error,
            "code": self.error_code,
        }


def parse_message(payload: Any) -> Envelope:
    """Validate one inbound message. Raises a typed protocol error."""
    data = _as_mapping(payload)
    for key in data:
        if key not in _ALLOWED_KEYS:
            raise MalformedMessage(f"unknown message field {key!r}")
    version = str(data.get("protocol_version") or "").strip()
    if version != PROTOCOL_VERSION:
        raise UnsupportedVersion(
            f"protocol version {version or 'missing'!r} is not supported; "
            f"this server speaks version {PROTOCOL_VERSION}"
        )
    raw_type = str(data.get("type") or "").strip().lower()
    try:
        kind = MessageType(raw_type)
    except ValueError as exc:
        raise UnknownMessageType(f"unknown message type {raw_type!r}") from exc
    workflow_id = _identifier(data.get("workflow_id"), "workflow_id")
    request_id = _identifier(data.get("request_id"), "request_id")
    worker_id = _text(data.get("worker_id"), "worker_id", 128, required=True)
    missing = sorted(
        name for name in _REQUIRED[kind] if data.get(name) in (None, "")
    )
    if missing:
        raise MalformedMessage(
            f"{kind.value} is missing: {', '.join(missing)}"
        )
    response_to = _identifier(data.get("response_to"), "response_to", required=False)
    if response_to and not response_to.startswith("resp-"):
        raise CorrelationError(
            "response_to must be the id of an OpenUltron response (resp-...)"
        )
    parameters = data.get("parameters") or {}
    if not isinstance(parameters, Mapping):
        raise MalformedMessage("parameters must be an object")
    permissions: list[str] = []
    raw_permissions = data.get("required_permissions") or []
    if not isinstance(raw_permissions, (list, tuple)):
        raise MalformedMessage("required_permissions must be a list")
    if len(raw_permissions) > MAX_PERMISSIONS:
        raise MalformedMessage("too many required_permissions")
    for item in raw_permissions:
        permissions.append(_text(item, "required_permissions item", 64, True))
    approval = str(data.get("approval") or "").strip().lower()
    if approval and approval not in {"required", "never"}:
        raise MalformedMessage("approval must be 'required' or 'never'")
    progress = data.get("progress")
    if progress is not None:
        if isinstance(progress, bool) or not isinstance(progress, (int, float)):
            raise MalformedMessage("progress must be a number")
        progress = float(progress)
        if not math.isfinite(progress) or progress < 0 or progress > 100:
            raise MalformedMessage("progress must be between 0 and 100")
    timeout = data.get("timeout_seconds")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise MalformedMessage("timeout_seconds must be a number")
        timeout = float(timeout)
        if not math.isfinite(timeout) or timeout <= 0 or timeout > 3600:
            raise MalformedMessage("timeout_seconds must be in (0, 3600]")
    subtasks = _subtasks(data.get("subtasks"))
    artifacts = _artifacts(data.get("artifacts"))
    warnings = _strings(data.get("warnings"), "warnings", 20, 500)
    created = data.get("created_at")
    created_at = 0.0
    if created is not None:
        if isinstance(created, bool) or not isinstance(created, (int, float)):
            raise MalformedMessage("created_at must be a Unix timestamp")
        created_at = float(created)
        if not math.isfinite(created_at) or created_at < 0:
            raise MalformedMessage("created_at must be a Unix timestamp")
    return Envelope(
        type=kind,
        workflow_id=workflow_id,
        request_id=request_id,
        worker_id=worker_id,
        service=_text(data.get("service"), "service", 64, False).lower(),
        operation=_text(data.get("operation"), "operation", 64, False),
        parameters=_bounded(parameters),
        response_to=response_to,
        approval_id=_text(data.get("approval_id"), "approval_id", 128, False),
        idempotency_key=_text(
            data.get("idempotency_key"), "idempotency_key", 128, False
        ),
        message=_text(data.get("message"), "message", MAX_STRING, False),
        progress=progress,
        phase=_text(data.get("phase"), "phase", 128, False),
        summary=_text(data.get("summary"), "summary", MAX_STRING, False),
        subtasks=subtasks,
        artifacts=artifacts,
        warnings=warnings,
        error=_text(data.get("error"), "error", MAX_STRING, False),
        error_code=_text(data.get("code"), "code", 64, False),
        claimed_permissions=tuple(permissions),
        claimed_approval=approval,
        claimed_timeout=timeout,
        created_at=created_at,
    )


class WorkerProtocol:
    """Validates, records and dispatches worker messages for one task."""

    def __init__(
        self,
        store: WorkerStore,
        broker: ServiceBroker,
        approvals: Any = None,
        *,
        max_messages: int = DEFAULT_MAX_MESSAGES,
        max_information_requests: int = DEFAULT_MAX_INFORMATION_REQUESTS,
        max_action_requests: int = DEFAULT_MAX_ACTION_REQUESTS,
        max_decompositions: int = DEFAULT_MAX_DECOMPOSITIONS,
        stale_after: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.broker = broker
        self.approvals = approvals
        self.max_messages = max(1, int(max_messages))
        self.max_information_requests = max(1, int(max_information_requests))
        self.max_action_requests = max(1, int(max_action_requests))
        self.max_decompositions = max(0, int(max_decompositions))
        self.stale_after = max(30.0, float(stale_after))
        self._clock = clock

    # -- entry point -----------------------------------------------------
    def handle(
        self,
        task_id: str,
        payload: Any,
        *,
        spawn: Callable[[Mapping[str, Any], str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        envelope = parse_message(payload)
        if envelope.workflow_id != task_id:
            raise CorrelationError(
                "the message workflow_id does not match the task it was "
                "delivered for"
            )
        try:
            task = self.store.require_task(task_id)
        except TaskNotFound:
            raise
        self._check_correlation(task_id, envelope)
        if task.status in {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.INTERRUPTED,
        }:
            raise ProtocolError(
                f"task {task_id} is {task.status.value}; it cannot take messages"
            )
        raw = envelope.to_dict()
        # The durable log must not become a secret store. The handler uses the
        # in-memory envelope; only redacted parameters are persisted.
        raw["parameters"] = redact(dict(envelope.parameters))
        existing = self.store.reserve_worker_message(
            task_id,
            request_id=envelope.request_id,
            message_type=envelope.type.value,
            worker_id=envelope.worker_id,
            payload=raw,
        )
        if existing is not None:
            if existing.get("status") == "pending":
                age = self._clock() - float(existing.get("updated_at") or 0)
                if age < self.stale_after:
                    raise DuplicateMessage(
                        "a message with this request_id is still being handled"
                    )
                # The handler died or the process stopped mid-call. The action
                # may have run. Never repeat it: record uncertainty instead.
                response = self._response(
                    envelope,
                    kind=_response_kind(envelope.type),
                    status="error",
                    error={
                        "code": "message_outcome_uncertain",
                        "message": (
                            "an earlier delivery of this request was not "
                            "finished; its outcome is unknown. Check the "
                            "service before sending a new request."
                        ),
                    },
                )
                self.store.complete_worker_message(
                    task_id,
                    envelope.request_id,
                    status="uncertain",
                    response=response,
                    summary="the earlier delivery did not finish",
                )
                self.store.append_event(
                    task_id,
                    "protocol_message_uncertain",
                    message="a worker message did not finish; its outcome is unknown",
                    data={"request_id": envelope.request_id},
                )
                return response
            response = dict(existing.get("response") or {})
            response["replayed"] = True
            return response
        try:
            self._check_rounds(task_id, envelope)
            response = self._dispatch(task_id, task, envelope, spawn=spawn)
        except ProtocolError as exc:
            rejection = self._response(
                envelope,
                kind="protocol_error",
                status="rejected",
                error={"code": exc.code, "message": str(exc)},
            )
            self.store.complete_worker_message(
                task_id,
                envelope.request_id,
                status="rejected",
                response=rejection,
                summary=str(exc)[:500],
            )
            raise
        except BrokerError as exc:
            response = self._response(
                envelope,
                kind=_response_kind(envelope.type),
                status="error",
                error={"code": exc.code, "message": str(exc)},
            )
            self.store.complete_worker_message(
                task_id,
                envelope.request_id,
                status="error",
                response=response,
                summary=exc.message,
            )
            return response
        except WorkerError as exc:
            # A callback (for example subtask creation) refused the work. The
            # reserved row must not stay pending forever.
            response = self._response(
                envelope,
                kind=_response_kind(envelope.type),
                status="error",
                error={
                    "code": getattr(exc, "code", "worker_error"),
                    "message": str(exc),
                },
            )
            self.store.complete_worker_message(
                task_id,
                envelope.request_id,
                status="error",
                response=response,
                summary=str(exc),
            )
            return response
        except Exception as exc:  # noqa: BLE001 - finalize, then report safely
            logger.warning(
                "worker message %s failed", envelope.request_id, exc_info=True
            )
            response = self._response(
                envelope,
                kind=_response_kind(envelope.type),
                status="error",
                error={
                    "code": "internal_error",
                    "message": (
                        "the message could not be handled safely; check the "
                        "task history before retrying"
                    ),
                },
            )
            self.store.complete_worker_message(
                task_id,
                envelope.request_id,
                status="error",
                response=response,
                summary="the message handler failed",
            )
            raise ProtocolError(
                "the message could not be handled safely; no further action "
                "was taken"
            ) from exc
        self.store.complete_worker_message(
            task_id,
            envelope.request_id,
            status="ok",
            response=response,
            summary=response.get("status", "")[:500],
        )
        return response

    # -- validation helpers ---------------------------------------------
    def _check_correlation(self, task_id: str, envelope: Envelope) -> None:
        if not envelope.response_to:
            return
        if not self.store.has_response_id(task_id, envelope.response_to):
            raise CorrelationError(
                "response_to does not match any response sent for this task"
            )

    def _check_rounds(self, task_id: str, envelope: Envelope) -> None:
        total = self.store.count_worker_messages(task_id)
        if total > self.max_messages:
            self.store.append_event(
                task_id,
                "protocol_limit_reached",
                message=f"more than {self.max_messages} worker messages",
            )
            raise RoundLimitExceeded(
                f"this task allows at most {self.max_messages} worker messages"
            )
        if envelope.type in {
            MessageType.INFORMATION_REQUEST,
            MessageType.ACTION_REQUEST,
            MessageType.APPROVAL_REQUEST,
        }:
            used = self.store.count_worker_messages(
                task_id,
                message_types=[
                    MessageType.INFORMATION_REQUEST.value,
                    MessageType.ACTION_REQUEST.value,
                    MessageType.APPROVAL_REQUEST.value,
                ],
            )
            limit = (
                self.max_information_requests
                if envelope.type is MessageType.INFORMATION_REQUEST
                else self.max_action_requests
            )
            if used > limit:
                self.store.append_event(
                    task_id,
                    "protocol_limit_reached",
                    message=f"more than {limit} request rounds",
                )
                raise RoundLimitExceeded(
                    f"this task allows at most {limit} request rounds"
                )
        if envelope.type is MessageType.TASK_DECOMPOSITION:
            used = self.store.count_worker_messages(
                task_id, message_types=[MessageType.TASK_DECOMPOSITION.value]
            )
            if used > self.max_decompositions:
                raise RoundLimitExceeded(
                    f"this task allows at most {self.max_decompositions} "
                    "decompositions"
                )

    # -- dispatch --------------------------------------------------------
    def _dispatch(
        self,
        task_id: str,
        task: TaskRecord,
        envelope: Envelope,
        *,
        spawn: Callable[[Mapping[str, Any], str], dict[str, Any]] | None,
    ) -> dict[str, Any]:
        if envelope.type is MessageType.PROGRESS_UPDATE:
            return self._progress(task_id, envelope)
        if envelope.type is MessageType.INFORMATION_REQUEST:
            return self._information(task_id, envelope)
        if envelope.type in {MessageType.ACTION_REQUEST, MessageType.APPROVAL_REQUEST}:
            return self._action(task_id, task, envelope)
        if envelope.type is MessageType.TASK_DECOMPOSITION:
            return self._decomposition(task_id, envelope, spawn=spawn)
        if envelope.type is MessageType.FINAL_REPORT:
            return self._final_report(task_id, envelope)
        if envelope.type is MessageType.ERROR:
            return self._error(task_id, envelope)
        raise UnknownMessageType(f"unknown message type {envelope.type.value!r}")

    def _progress(self, task_id: str, envelope: Envelope) -> dict[str, Any]:
        data = {
            "progress": envelope.progress,
            "phase": envelope.phase,
        }
        self.store.append_event(
            task_id,
            "progress_reported",
            message=envelope.message or "worker reported progress",
            data={key: value for key, value in data.items() if value is not None},
        )
        if envelope.progress is not None:
            self.store.update_task(task_id, progress=float(envelope.progress))
        return self._response(
            envelope,
            kind="acknowledgement",
            status="recorded",
            data={"progress": envelope.progress, "phase": envelope.phase},
        )

    def _information(self, task_id: str, envelope: Envelope) -> dict[str, Any]:
        operation = self.broker.operation(envelope.service, envelope.operation)
        if operation.access.value != "read":
            raise NotPermitted(
                "an information_request can only call a read operation; use "
                "action_request for a write"
            )
        self.store.append_event(
            task_id,
            "information_requested",
            message=f"{operation.key} requested",
            data={
                "service": operation.service,
                "operation": operation.name,
                "parameters": redact(dict(envelope.parameters)),
            },
        )
        result = self.broker.invoke(
            service=operation.service,
            operation=operation.name,
            parameters=envelope.parameters,
            actor="worker",
            task_id=task_id,
            worker_id=envelope.worker_id,
            idempotency_key=envelope.idempotency_key
            or f"{task_id}:{envelope.request_id}",
        )
        self.store.append_event(
            task_id,
            "information_returned",
            message=f"{operation.key} returned",
            data={
                "verified": result.verified,
                "result_bytes": len(json.dumps(result.data, default=str)),
            },
        )
        return self._response(
            envelope,
            kind="information_response",
            status="ok",
            data={"result": result.to_dict(), "requires_verification": False},
        )

    def _action(
        self, task_id: str, task: TaskRecord, envelope: Envelope
    ) -> dict[str, Any]:
        operation = self.broker.operation(envelope.service, envelope.operation)
        if operation.access.value != "write":
            raise NotPermitted(
                f"{operation.key} is a read operation; use information_request"
            )
        key = envelope.idempotency_key or f"{task_id}:{envelope.request_id}"
        self.store.append_event(
            task_id,
            "action_requested",
            message=f"{operation.key} requested",
            data={
                "service": operation.service,
                "operation": operation.name,
                "parameters": redact(dict(envelope.parameters)),
                "claimed_approval": envelope.claimed_approval or None,
                "claimed_permissions": list(envelope.claimed_permissions),
            },
        )
        try:
            result = self.broker.invoke(
                service=operation.service,
                operation=operation.name,
                parameters=envelope.parameters,
                actor="worker",
                task_id=task_id,
                worker_id=envelope.worker_id,
                idempotency_key=key,
                approval_id=envelope.approval_id,
            )
        except ApprovalRequired as exc:
            return self._queue_approval(task_id, envelope, operation.key, exc)
        except OperationDenied as exc:
            self.store.append_event(
                task_id, "action_denied", message=exc.message
            )
            raise
        except BrokerError as exc:
            self.store.append_event(
                task_id, "action_failed", message=exc.message,
                data={"code": exc.code},
            )
            raise
        self.store.append_event(
            task_id,
            "action_completed",
            message=f"{operation.key} completed",
            data={
                "verified": result.verified,
                "idempotency_key": key,
                "approval_id": envelope.approval_id or None,
            },
        )
        if result.verified is False:
            self.store.append_event(
                task_id,
                "verification_failed",
                message="the external write could not be verified",
            )
        return self._response(
            envelope,
            kind="action_result",
            status="ok",
            data={
                "result": result.to_dict(),
                "verified": result.verified,
            },
        )

    def _queue_approval(
        self,
        task_id: str,
        envelope: Envelope,
        operation_key: str,
        exc: ApprovalRequired,
    ) -> dict[str, Any]:
        if self.approvals is None:
            raise NotPermitted(
                "this operation needs approval, but no approval store is "
                "available"
            )
        digest = exc.payload_hash
        parameters = redact(dict(envelope.parameters))
        action = self.approvals.queue_unique_action(
            action_type="broker_operation",
            description=(
                f"Approve {operation_key} for task {task_id}"
            ),
            payload={
                "service": envelope.service,
                "operation": envelope.operation,
                "parameters": parameters,
                "payload_hash": digest,
                "task_id": task_id,
                "request_id": envelope.request_id,
            },
            permission_key=f"broker:{operation_key}:{digest[:16]}:{task_id}",
            tier="high",
            ttl_hours=24,
        )
        self.store.append_event(
            task_id,
            "approval_requested",
            message=f"user approval needed for {operation_key}",
            data={"approval_id": action.id},
        )
        return self._response(
            envelope,
            kind="approval_result",
            status="pending_approval",
            data={
                "approval_id": action.id,
                "operation": operation_key,
                "payload_hash": digest,
                "parameters": parameters,
                "expires_at": action.expires_at,
                "next_step": (
                    "the user must approve this exact operation; resend the "
                    "same request with approval_id once it is approved"
                ),
            },
        )

    def _decomposition(
        self,
        task_id: str,
        envelope: Envelope,
        *,
        spawn: Callable[[Mapping[str, Any], str], dict[str, Any]] | None,
    ) -> dict[str, Any]:
        self.store.append_event(
            task_id,
            "task_decomposition",
            message=f"worker proposed {len(envelope.subtasks)} subtask(s)",
            data={"subtasks": [dict(item) for item in envelope.subtasks]},
        )
        created: list[dict[str, Any]] = []
        if spawn is not None:
            for item in envelope.subtasks:
                child = spawn(item, task_id)
                created.append(
                    {
                        "task_id": child.get("id"),
                        "title": item.get("title"),
                        "status": child.get("status"),
                    }
                )
        return self._response(
            envelope,
            kind="decomposition_result",
            status="accepted" if created else "recorded",
            data={
                "subtasks": created,
                "spawned": bool(created),
                "note": (
                    "OpenUltron decides whether a subtask runs; a proposal is "
                    "not an assignment"
                ),
            },
        )

    def _final_report(self, task_id: str, envelope: Envelope) -> dict[str, Any]:
        self.store.append_event(
            task_id,
            "worker_final_report",
            message=envelope.summary[:200],
            data={
                "artifacts": [dict(item) for item in envelope.artifacts],
                "warnings": list(envelope.warnings),
                "claimed_permissions": list(envelope.claimed_permissions),
            },
        )
        return self._response(
            envelope,
            kind="acknowledgement",
            status="recorded",
            data={
                "accepted": False,
                "note": (
                    "a final report is a claim, not proof; the task is marked "
                    "complete only after its result is verified"
                ),
            },
        )

    def _error(self, task_id: str, envelope: Envelope) -> dict[str, Any]:
        self.store.append_event(
            task_id,
            "worker_reported_error",
            message=envelope.error[:500],
            data={"code": envelope.error_code},
        )
        return self._response(
            envelope,
            kind="acknowledgement",
            status="recorded",
            data={"note": "the error was recorded; it is not a task failure"},
        )

    # -- response --------------------------------------------------------
    def _response(
        self,
        envelope: Envelope,
        *,
        kind: str,
        status: str,
        data: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        response: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "type": kind,
            "workflow_id": envelope.workflow_id,
            "request_id": f"resp-{envelope.request_id}",
            "worker_id": envelope.worker_id,
            "response_to": envelope.request_id,
            "status": status,
            "created_at": self._clock(),
        }
        if data is not None:
            response["data"] = dict(data)
        if error is not None:
            response["error"] = dict(error)
        return response


def _response_kind(kind: MessageType) -> str:
    if kind is MessageType.INFORMATION_REQUEST:
        return "information_response"
    if kind in {MessageType.ACTION_REQUEST, MessageType.APPROVAL_REQUEST}:
        return "action_result"
    return "protocol_error"


# -- parsing helpers -------------------------------------------------------


def _as_mapping(payload: Any) -> Mapping[str, Any]:
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = bytes(payload).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MalformedMessage("the message is not valid UTF-8") from exc
    if isinstance(payload, str):
        if len(payload.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise MessageTooLarge(
                f"the message is larger than {MAX_MESSAGE_BYTES} bytes"
            )
        try:
            payload = json.loads(payload)
        except RecursionError as exc:
            raise MalformedMessage("the message is nested too deeply") from exc
        except ValueError as exc:
            raise MalformedMessage("the message is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise MalformedMessage("the message must be a JSON object")
    try:
        materialised = dict(payload)
        text = json.dumps(materialised, ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError) as exc:
        raise MalformedMessage("the message cannot be serialized") from exc
    except Exception as exc:  # hostile Mapping.items()/keys()
        raise MalformedMessage("the message object could not be read") from exc
    if len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise MessageTooLarge(
            f"the message is larger than {MAX_MESSAGE_BYTES} bytes"
        )
    try:
        items = list(materialised.items())
    except Exception as exc:  # hostile Mapping
        raise MalformedMessage(
            "the message object could not be read"
        ) from exc
    if len(items) > MAX_KEYS:
        raise MalformedMessage("the message has too many fields")
    data: dict[str, Any] = {}
    for key, value in items:
        if not isinstance(key, str):
            raise MalformedMessage("message field names must be text")
        if len(key) > MAX_KEY_LENGTH:
            raise MalformedMessage("a message field name is too long")
        data[key] = value
    return data


def _identifier(value: Any, name: str, *, required: bool = True) -> str:
    text = _text(value, name, MAX_IDENTIFIER, required)
    if not text:
        return ""
    if len(text) > MAX_IDENTIFIER or any(
        char not in _IDENTIFIER_CHARS for char in text
    ):
        raise MalformedMessage(
            f"{name} must be 1-{MAX_IDENTIFIER} letters, digits, '.', '_', "
            "':' or '-'"
        )
    return text


def _text(value: Any, name: str, limit: int, required: bool) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        raise MalformedMessage(f"{name} must be text")
    if required and not text:
        raise MalformedMessage(f"{name} must not be empty")
    if len(text) > limit:
        raise MalformedMessage(f"{name} is longer than {limit} characters")
    return text


def _strings(value: Any, name: str, maximum: int, limit: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise MalformedMessage(f"{name} must be a list")
    if len(value) > maximum:
        raise MalformedMessage(f"{name} has too many items")
    return tuple(_text(item, f"{name} item", limit, True) for item in value)


def _subtasks(value: Any) -> tuple[Mapping[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise MalformedMessage("subtasks must be a list")
    if not value:
        raise MalformedMessage("subtasks must not be empty")
    if len(value) > MAX_SUBTASKS:
        raise MalformedMessage(
            f"a decomposition allows at most {MAX_SUBTASKS} subtasks"
        )
    result: list[Mapping[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            raise MalformedMessage(f"subtasks[{index}] must be an object")
        title = _text(item.get("title"), f"subtasks[{index}].title", 200, True)
        description = _text(
            item.get("description"), f"subtasks[{index}].description", 4000, False
        )
        extra = set(item) - {"title", "description", "depends_on"}
        if extra:
            raise MalformedMessage(
                f"subtasks[{index}] has unknown fields: {', '.join(sorted(extra))}"
            )
        depends = _strings(
            item.get("depends_on"), f"subtasks[{index}].depends_on", 6, 128
        )
        result.append(
            {"title": title, "description": description, "depends_on": list(depends)}
        )
    return tuple(result)


def _artifacts(value: Any) -> tuple[Mapping[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise MalformedMessage("artifacts must be a list")
    if len(value) > MAX_ARTIFACTS:
        raise MalformedMessage("too many artifacts")
    result: list[Mapping[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            raise MalformedMessage(f"artifacts[{index}] must be an object")
        if len(item) > 8:
            raise MalformedMessage(f"artifacts[{index}] has too many fields")
        result.append(
            {
                str(key)[:64]: _bounded(value)
                for key, value in item.items()
                if isinstance(key, str)
            }
        )
    return tuple(result)


def _bounded(value: Any, *, depth: int = 0, budget: list[int] | None = None) -> Any:
    if budget is None:
        budget = [MAX_NODES]
    budget[0] -= 1
    if budget[0] < 0:
        raise MalformedMessage("the message contains too many values")
    if depth > MAX_DEPTH:
        raise MalformedMessage("the message is nested too deeply")
    if isinstance(value, Mapping):
        try:
            items = list(value.items())
        except Exception as exc:  # hostile nested Mapping
            raise MalformedMessage("an object could not be read") from exc
        if len(items) > MAX_KEYS:
            raise MalformedMessage("an object has too many keys")
        result = {}
        for key, item in items:
            if not isinstance(key, str) or len(key) > MAX_KEY_LENGTH:
                raise MalformedMessage("object keys must be short text")
            result[key] = _bounded(item, depth=depth + 1, budget=budget)
        return result
    if isinstance(value, (list, tuple)):
        try:
            items = list(value)
        except Exception as exc:  # a hostile sequence
            raise MalformedMessage("a list could not be read") from exc
        if len(items) > MAX_NODES:
            raise MalformedMessage("a list has too many items")
        return [
            _bounded(item, depth=depth + 1, budget=budget) for item in items
        ]
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            raise MalformedMessage(
                f"a string is longer than {MAX_STRING} characters"
            )
        return value
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise MalformedMessage("a number is not finite")
        return value
    raise MalformedMessage(
        f"unsupported value type {type(value).__name__} in the message"
    )


__all__ = [
    "DEFAULT_MAX_ACTION_REQUESTS",
    "DEFAULT_MAX_DECOMPOSITIONS",
    "DEFAULT_MAX_INFORMATION_REQUESTS",
    "DEFAULT_MAX_MESSAGES",
    "DuplicateMessage",
    "Envelope",
    "CorrelationError",
    "MalformedMessage",
    "MAX_MESSAGE_BYTES",
    "MAX_STRING",
    "MessageTooLarge",
    "MessageType",
    "NotPermitted",
    "PROTOCOL_VERSION",
    "ProtocolError",
    "RoundLimitExceeded",
    "UnknownMessageType",
    "UnsupportedVersion",
    "WorkerProtocol",
    "parse_message",
]
