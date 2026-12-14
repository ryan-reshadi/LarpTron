"""Service broker contract: operations, parameter validation and errors.

The broker is the only path from a reasoning worker to an external service.
Workers send a service name, an operation name and parameters. They never
receive credentials and they cannot widen their own permission scope.

Every operation declares, in code:

* its service and stable name,
* whether it reads or writes,
* the permission scopes it needs,
* whether user approval is mandatory,
* whether it is idempotent,
* a narrow parameter schema,
* a timeout and a per-minute rate limit,
* an optional verification step that runs after a write.

The contract is provider independent. MCP, the HUD, a workflow or a worker all
call the same :class:`ServiceBroker`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping

# -- bounds -----------------------------------------------------------------
MAX_PARAMETER_BYTES = 32 * 1024
MAX_PARAMETER_DEPTH = 6
MAX_PARAMETER_NODES = 300
MAX_PARAMETER_STRING = 4000
MAX_RESULT_BYTES = 256 * 1024
MAX_IDENTIFIER = 128


class Access(str, Enum):
    READ = "read"
    WRITE = "write"


class Approval(str, Enum):
    NEVER = "never"
    REQUIRED = "required"


class BrokerError(RuntimeError):
    """A broker failure with a stable code and a user-safe message."""

    code = "broker_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


class UnknownService(BrokerError):
    code = "unknown_service"


class UnknownOperation(BrokerError):
    code = "unknown_operation"


class OperationDenied(BrokerError):
    """Policy refused the operation. Default-deny is the starting state."""

    code = "operation_denied"


class InvalidParameters(BrokerError):
    code = "invalid_parameters"


class PayloadTooLarge(BrokerError):
    code = "payload_too_large"


class ApprovalRequired(BrokerError):
    """The caller must queue and resolve a user approval first."""

    code = "approval_required"

    def __init__(self, message: str, *, payload_hash: str = "") -> None:
        super().__init__(message)
        self.payload_hash = payload_hash


class ApprovalInvalid(BrokerError):
    code = "approval_invalid"


class RateLimited(BrokerError):
    code = "rate_limited"


class OperationTimeout(BrokerError):
    code = "operation_timeout"


class IntegrationUnavailable(BrokerError):
    code = "integration_unavailable"


class ExternalServiceError(BrokerError):
    code = "external_service_error"

    def __init__(self, message: str, *, status: int = 0, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


class VerificationFailed(BrokerError):
    """The write returned, but its effect could not be confirmed."""

    code = "verification_failed"

    def __init__(
        self, message: str, *, data: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.data = dict(data or {})


class DuplicateOperation(BrokerError):
    """Another call with the same idempotency key is still running."""

    code = "duplicate_operation"


class IdempotencyConflict(BrokerError):
    """The same idempotency key was reused for different parameters."""

    code = "idempotency_conflict"


class OperationOutcomeUncertain(BrokerError):
    """The local caller stopped waiting. The remote effect is unknown.

    Never retried automatically: the request may have been applied.
    """

    code = "operation_uncertain"


@dataclass(frozen=True)
class Parameter:
    """One accepted parameter. Unknown names are rejected, not ignored."""

    kind: type
    description: str = ""
    required: bool = False
    choices: tuple[str, ...] = ()
    max_length: int | None = None
    pattern: str = ""
    #: Strip surrounding whitespace. Off for file content, where it is data.
    strip: bool = True

    def check(self, name: str, value: Any) -> Any:
        kind = self.kind
        label = f"parameter {name!r}"
        if kind is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise InvalidParameters(f"{label} must be an integer")
        elif kind is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidParameters(f"{label} must be a number")
            value = float(value)
            if not math.isfinite(value):
                raise InvalidParameters(f"{label} must be finite")
        elif kind is bool:
            if not isinstance(value, bool):
                raise InvalidParameters(f"{label} must be true or false")
        elif kind is str:
            if not isinstance(value, str):
                raise InvalidParameters(f"{label} must be text")
            if self.strip:
                value = value.strip()
            if self.required and not value.strip():
                raise InvalidParameters(f"{label} must not be empty")
            limit = self.max_length or MAX_PARAMETER_STRING
            if len(value) > limit:
                raise InvalidParameters(
                    f"{label} is longer than {limit} characters"
                )
            if self.pattern and not re.fullmatch(self.pattern, value):
                raise InvalidParameters(f"{label} has an invalid format")
        elif kind is list:
            if not isinstance(value, list):
                raise InvalidParameters(f"{label} must be a list")
            if len(value) > (self.max_length or 50):
                raise InvalidParameters(f"{label} has too many items")
            if not all(isinstance(item, str) for item in value):
                raise InvalidParameters(f"{label} must be a list of strings")
            return [item.strip() for item in value if item.strip()]
        elif kind is dict:
            if not isinstance(value, Mapping):
                raise InvalidParameters(f"{label} must be an object")
        else:  # pragma: no cover - a programming error in an adapter
            raise InvalidParameters(f"{label} has an unsupported type")
        if self.choices and isinstance(value, str) and value not in self.choices:
            raise InvalidParameters(
                f"{label} must be one of: {', '.join(self.choices)}"
            )
        return value


@dataclass
class CallContext:
    """Non-secret facts about one invocation, passed to a handler."""

    service: str
    operation: str
    actor: str = "worker"
    task_id: str = ""
    worker_id: str = ""
    idempotency_key: str = ""
    approval_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "operation": self.operation,
            "actor": self.actor,
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "idempotency_key": self.idempotency_key,
            "approval_id": self.approval_id,
        }


Handler = Callable[[CallContext, Mapping[str, Any]], Any]
Verifier = Callable[[CallContext, Mapping[str, Any], Any], None]


@dataclass(frozen=True)
class Operation:
    """A single, explicit external operation."""

    service: str
    name: str
    description: str
    access: Access
    parameters: Mapping[str, Parameter]
    handler: Handler
    approval: Approval = Approval.NEVER
    scopes: tuple[str, ...] = ()
    timeout_seconds: float = 15.0
    rate_limit_per_minute: int = 30
    verify: Verifier | None = None

    @property
    def key(self) -> str:
        return f"{self.service}.{self.name}"

    def validate(self, parameters: Mapping[str, Any] | None) -> dict[str, Any]:
        raw = parameters if parameters is not None else {}
        if not isinstance(raw, Mapping):
            raise InvalidParameters("parameters must be an object")
        cleaned: dict[str, Any] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or len(key) > MAX_IDENTIFIER:
                raise InvalidParameters("parameter names must be short text")
            spec = self.parameters.get(key)
            if spec is None:
                raise InvalidParameters(
                    f"unknown parameter {key!r} for {self.key}"
                )
            cleaned[key] = spec.check(key, value)
        missing = [
            name
            for name, spec in self.parameters.items()
            if spec.required and name not in cleaned
        ]
        if missing:
            raise InvalidParameters(
                f"missing required parameter(s): {', '.join(sorted(missing))}"
            )
        bounded = _bounded(cleaned)
        size = len(
            json.dumps(bounded, ensure_ascii=False, sort_keys=True).encode("utf-8")
        )
        if size > MAX_PARAMETER_BYTES:
            raise PayloadTooLarge(
                f"parameters are larger than {MAX_PARAMETER_BYTES} bytes"
            )
        return bounded

    def to_public_dict(self) -> dict[str, Any]:
        """The contract a client may see. No handler, no credentials."""
        return {
            "service": self.service,
            "operation": self.name,
            "key": self.key,
            "description": self.description,
            "access": self.access.value,
            "approval": self.approval.value,
            "scopes": list(self.scopes),
            "timeout_seconds": self.timeout_seconds,
            "rate_limit_per_minute": self.rate_limit_per_minute,
            "parameters": {
                name: {
                    "type": spec.kind.__name__,
                    "required": spec.required,
                    "description": spec.description,
                    "choices": list(spec.choices),
                    "max_length": spec.max_length,
                    "pattern": spec.pattern or None,
                }
                for name, spec in self.parameters.items()
            },
        }


@dataclass
class BrokerResult:
    service: str
    operation: str
    data: Any
    verified: bool | None = None
    replayed: bool = False
    duration_ms: float = 0.0
    idempotency_key: str = ""
    approval_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "operation": self.operation,
            "data": self.data,
            "verified": self.verified,
            "replayed": self.replayed,
            "duration_ms": round(self.duration_ms, 2),
            "idempotency_key": self.idempotency_key,
            "approval_id": self.approval_id,
        }


def payload_hash(
    service: str, operation: str, parameters: Mapping[str, Any]
) -> str:
    """A stable hash of exactly what the user would approve."""
    canonical = json.dumps(
        {
            "service": service,
            "operation": operation,
            "parameters": parameters,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_SECRET_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
)


def redact(value: Any) -> Any:
    """Remove secret-looking values before an audit row or event."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            text = str(key).lower()
            if any(part in text for part in _SECRET_PARTS):
                result[str(key)] = "[redacted]"
            else:
                result[str(key)] = redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "…"
    return value


def bounded_result(data: Any) -> Any:
    """Keep a normalized result small enough to persist and to send back."""
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text.encode("utf-8")) <= MAX_RESULT_BYTES:
        return data
    return {
        "truncated": True,
        "preview": text[:2000],
        "message": (
            f"the result was larger than {MAX_RESULT_BYTES} bytes and was "
            "truncated"
        ),
    }


def _bounded(value: Any, *, depth: int = 0, budget: list[int] | None = None) -> Any:
    """Enforce depth, node and string limits on a parameter tree."""
    if budget is None:
        budget = [MAX_PARAMETER_NODES]
    budget[0] -= 1
    if budget[0] < 0:
        raise PayloadTooLarge("parameters contain too many values")
    if depth > MAX_PARAMETER_DEPTH:
        raise PayloadTooLarge("parameters are nested too deeply")
    if isinstance(value, Mapping):
        if len(value) > MAX_PARAMETER_NODES:
            raise PayloadTooLarge("parameters contain too many keys")
        return {
            str(key): _bounded(item, depth=depth + 1, budget=budget)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _bounded(item, depth=depth + 1, budget=budget) for item in value
        ]
    if isinstance(value, str) and len(value) > MAX_PARAMETER_STRING:
        raise PayloadTooLarge(
            f"a parameter string is longer than {MAX_PARAMETER_STRING} characters"
        )
    return value


__all__ = [
    "Access",
    "Approval",
    "ApprovalInvalid",
    "ApprovalRequired",
    "BrokerError",
    "BrokerResult",
    "CallContext",
    "DuplicateOperation",
    "ExternalServiceError",
    "IdempotencyConflict",
    "IntegrationUnavailable",
    "InvalidParameters",
    "Operation",
    "OperationDenied",
    "OperationOutcomeUncertain",
    "OperationTimeout",
    "Parameter",
    "PayloadTooLarge",
    "RateLimited",
    "UnknownOperation",
    "UnknownService",
    "VerificationFailed",
    "bounded_result",
    "payload_hash",
    "redact",
]
