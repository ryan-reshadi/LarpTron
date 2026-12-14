"""Service broker: policy, approval binding, idempotency and audit.

The broker never trusts a worker. A request names a service, an operation and
parameters. The broker checks its own allowlist, validates the parameters,
enforces the rate limit, requires a matching user approval for writes, makes
the call through the integration, verifies the effect where the integration
supports it, and records what happened.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections import defaultdict, deque
from typing import Any, Iterable, Mapping, Protocol

from ultron.broker.base import (
    Access,
    Approval,
    ApprovalInvalid,
    ApprovalRequired,
    BrokerError,
    BrokerResult,
    CallContext,
    DuplicateOperation,
    ExternalServiceError,
    IdempotencyConflict,
    IntegrationUnavailable,
    InvalidParameters,
    Operation,
    OperationDenied,
    OperationOutcomeUncertain,
    OperationTimeout,
    PayloadTooLarge,
    RateLimited,
    UnknownOperation,
    UnknownService,
    VerificationFailed,
    bounded_result,
    payload_hash,
    redact,
)
from ultron.broker.store import BrokerStore

logger = logging.getLogger(__name__)

_SERVICES_ENV = "ULTRON_BROKER_SERVICES"
_WRITES_ENV = "ULTRON_BROKER_ALLOW_WRITES"
_DENY_ENV = "ULTRON_BROKER_DENY_SERVICES"

_READ_LIMIT_PER_MINUTE = 30
_WRITE_LIMIT_PER_MINUTE = 10


def _env_set(name: str) -> set[str]:
    return {
        part.strip().lower()
        for part in os.environ.get(name, "").split(",")
        if part.strip()
    }


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


class Integration(Protocol):
    """What every service adapter exposes. No credentials are included."""

    service: str

    def operations(self) -> Iterable[Operation]: ...

    def status(self) -> Mapping[str, Any]:
        """Names of what is configured. Never a secret value."""
        ...


class BrokerPolicy:
    """Default deny, read/write split, explicit service allowlist."""

    def __init__(
        self,
        *,
        services: set[str] | None = None,
        allow_writes: bool | None = None,
        denied: set[str] | None = None,
    ) -> None:
        self.services = (
            {item.lower() for item in services}
            if services is not None
            else _env_set(_SERVICES_ENV)
        )
        self.allow_writes = (
            bool(allow_writes) if allow_writes is not None else _env_flag(_WRITES_ENV)
        )
        self.denied = (
            {item.lower() for item in denied}
            if denied is not None
            else _env_set(_DENY_ENV)
        )

    def enabled(self, service: str) -> bool:
        key = (service or "").strip().lower()
        return key in self.services and key not in self.denied

    def granted_scopes(self) -> set[str]:
        """Scopes this policy grants. A service enable is not a blank cheque."""
        enabled = self.services - self.denied
        scopes = {f"{service}.read" for service in enabled}
        if self.allow_writes:
            scopes |= {f"{service}.write" for service in enabled}
        return scopes

    def authorize(self, operation: Operation) -> None:
        if not self.enabled(operation.service):
            raise OperationDenied(
                f"the {operation.service} integration is not enabled; add it to "
                f"{_SERVICES_ENV}"
            )
        if operation.access is Access.WRITE and not self.allow_writes:
            raise OperationDenied(
                "write operations are disabled; set ULTRON_BROKER_ALLOW_WRITES=1 "
                "to permit approved writes"
            )
        missing = sorted(set(operation.scopes) - self.granted_scopes())
        if missing:
            raise OperationDenied(
                "the operation needs scope(s) this policy does not grant: "
                + ", ".join(missing)
            )

    def status(self) -> dict[str, Any]:
        return {
            "enabled_services": sorted(self.services - self.denied),
            "denied_services": sorted(self.denied),
            "writes_allowed": self.allow_writes,
            "granted_scopes": sorted(self.granted_scopes()),
            "default": "deny",
            "services_variable": _SERVICES_ENV,
            "writes_variable": _WRITES_ENV,
        }


def _run_with_timeout(
    function,
    *,
    timeout: float,
) -> Any:
    """Run one blocking call with a deadline.

    A timed-out thread cannot be killed safely. It is a daemon and its result
    is discarded; a write is then recorded as uncertain, never retried.
    """
    result: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

    def target() -> None:
        try:
            result.put(("ok", function()))
        except BaseException as exc:  # noqa: BLE001 - transported to caller
            result.put(("error", exc))

    thread = threading.Thread(target=target, name="broker-call", daemon=True)
    thread.start()
    try:
        kind, value = result.get(timeout=max(0.1, float(timeout)))
    except queue.Empty as exc:
        raise OperationTimeout(
            f"the operation did not finish within {float(timeout):.0f}s"
        ) from exc
    if kind == "error":
        raise value
    return value


class ServiceBroker:
    """Central, provider-independent access to external services."""

    def __init__(
        self,
        *,
        policy: BrokerPolicy | None = None,
        store: BrokerStore | None = None,
        approvals: Any = None,
        stale_after: float = 300.0,
        clock=time.time,
    ) -> None:
        self.policy = policy or BrokerPolicy()
        self.store = store or BrokerStore(clock=clock)
        self._approvals = approvals
        self.stale_after = max(60.0, float(stale_after))
        self._clock = clock
        self._operations: dict[str, Operation] = {}
        self._integrations: dict[str, Integration] = {}
        self._lock = threading.RLock()
        self._rate: dict[str, deque[float]] = defaultdict(deque)

    # -- registration ----------------------------------------------------
    def register(self, integration: Integration) -> None:
        service = (getattr(integration, "service", "") or "").strip().lower()
        if not service:
            raise ValueError("an integration needs a service name")
        operations = list(integration.operations())
        if not operations:
            raise ValueError(f"integration {service} declares no operation")
        with self._lock:
            for operation in operations:
                if operation.service != service:
                    raise ValueError(
                        f"operation {operation.key} does not belong to {service}"
                    )
                if operation.key in self._operations:
                    raise ValueError(f"duplicate operation {operation.key}")
                self._operations[operation.key] = operation
            self._integrations[service] = integration

    def operations(self, *, service: str | None = None) -> list[Operation]:
        with self._lock:
            items = list(self._operations.values())
        if service:
            key = service.strip().lower()
            items = [item for item in items if item.service == key]
        return sorted(items, key=lambda item: item.key)

    def operation(self, service: str, name: str) -> Operation:
        key = f"{(service or '').strip().lower()}.{(name or '').strip()}"
        with self._lock:
            operation = self._operations.get(key)
        if operation is None:
            if not any(
                item.startswith(f"{(service or '').strip().lower()}.")
                for item in self._operations
            ):
                raise UnknownService(f"no integration named {service!r}")
            raise UnknownOperation(
                f"no operation named {name!r} in {service}"
            )
        return operation

    def integration_status(self) -> list[dict[str, Any]]:
        with self._lock:
            integrations = dict(self._integrations)
        result: list[dict[str, Any]] = []
        for service, integration in sorted(integrations.items()):
            try:
                details = dict(integration.status())
            except Exception as exc:  # noqa: BLE001 - health must not crash status
                details = {"error": type(exc).__name__}
            result.append(
                {
                    "service": service,
                    "enabled": self.policy.enabled(service),
                    "writes_allowed": self.policy.allow_writes,
                    "operations": [
                        item.to_public_dict()
                        for item in self.operations(service=service)
                    ],
                    **details,
                }
            )
        return result

    def status(self) -> dict[str, Any]:
        return {
            "policy": self.policy.status(),
            "audit_path": self.store.db_path,
            "integrations": self.integration_status(),
        }

    # -- invocation ------------------------------------------------------
    def invoke(
        self,
        *,
        service: str,
        operation: str,
        parameters: Mapping[str, Any] | None = None,
        actor: str = "worker",
        task_id: str = "",
        worker_id: str = "",
        idempotency_key: str = "",
        approval_id: str = "",
    ) -> BrokerResult:
        started = time.monotonic()
        try:
            declared = self.operation(service, operation)
            cleaned = declared.validate(parameters)
        except (
            UnknownService,
            UnknownOperation,
            InvalidParameters,
            PayloadTooLarge,
        ) as exc:
            # Even a refused request is an event worth recording.
            self.store.record(
                service=str(service)[:64],
                operation=str(operation)[:64],
                status="rejected",
                actor=actor,
                task_id=task_id,
                error_code=exc.code,
                detail={"parameters": redact(parameters or {})},
            )
            raise
        digest = payload_hash(declared.service, declared.name, cleaned)
        context = CallContext(
            service=declared.service,
            operation=declared.name,
            actor=actor,
            task_id=task_id,
            worker_id=worker_id,
            idempotency_key=idempotency_key,
            approval_id=approval_id,
        )
        try:
            self.policy.authorize(declared)
            self._check_rate(declared)
            if (
                declared.access is Access.WRITE
                and not idempotency_key
                and not approval_id
            ):
                raise InvalidParameters(
                    "a write operation needs an idempotency key so a retry "
                    "cannot duplicate it"
                )
            replay = self._known_outcome(
                declared, digest, idempotency_key, started
            )
            if replay is not None:
                return replay
            if declared.approval is Approval.REQUIRED:
                self._claim_approval(
                    declared, cleaned, digest, approval_id=approval_id, task_id=task_id
                )
            existing = self._claim_idempotency(
                declared, digest, idempotency_key
            )
            if existing is not None:  # a concurrent claim won the race
                raise DuplicateOperation(
                    "an identical operation is still running under this "
                    "idempotency key"
                )
            data = self._execute(declared, cleaned, context)
            verification: bool | None = None
            if declared.verify is not None:
                try:
                    declared.verify(context, cleaned, data)
                except VerificationFailed as exc:
                    verification = False
                    self._audit(
                        declared,
                        context,
                        status="unverified",
                        digest=digest,
                        started=started,
                        error_code=exc.code,
                        detail={"error": exc.message, "data": redact(data)},
                    )
                    self._finish_idempotency(
                        idempotency_key,
                        status="unverified",
                        result={"data": data, "verified": False},
                        error=exc.message,
                        error_code=exc.code,
                    )
                    self._mark_approval_used(approval_id)
                    raise
                verification = True
            result = bounded_result(data)
            self._finish_idempotency(
                idempotency_key,
                status="ok",
                result={"data": result, "verified": verification},
            )
            self._mark_approval_used(approval_id)
            self._audit(
                declared,
                context,
                status="ok",
                digest=digest,
                started=started,
                detail={"parameters": redact(cleaned), "result": redact(result)},
            )
            return BrokerResult(
                service=declared.service,
                operation=declared.name,
                data=result,
                verified=verification,
                duration_ms=(time.monotonic() - started) * 1000,
                idempotency_key=idempotency_key,
                approval_id=approval_id,
            )
        except VerificationFailed:
            # The audit row and the idempotency state were written as
            # unverified inside the success path. A write may have happened;
            # it must not be retried or counted as a failure of the call.
            raise
        except OperationTimeout as exc:
            self._finish_idempotency(
                idempotency_key,
                status="uncertain",
                error=exc.message,
                error_code=exc.code,
            )
            self._mark_approval_used(approval_id)
            self._audit(
                declared,
                context,
                status="uncertain",
                digest=digest,
                started=started,
                error_code=exc.code,
                detail={"parameters": redact(cleaned)},
            )
            raise
        except (
            DuplicateOperation,
            IdempotencyConflict,
            OperationOutcomeUncertain,
        ) as exc:
            # A refusal about a different attempt. The existing idempotency
            # record belongs to that attempt and must not be overwritten. An
            # approval claimed in this attempt is consumed, not reused.
            self._mark_approval_used(approval_id)
            self._audit(
                declared,
                context,
                status="rejected",
                digest=digest,
                started=started,
                error_code=exc.code,
                detail={"parameters": redact(cleaned)},
            )
            raise
        except (OperationDenied, ApprovalRequired, ApprovalInvalid, InvalidParameters,
                RateLimited, UnknownService, UnknownOperation) as exc:
            self._audit(
                declared,
                context,
                status="denied" if isinstance(exc, OperationDenied) else "rejected",
                digest=digest,
                started=started,
                error_code=exc.code,
                detail={"parameters": redact(cleaned)},
            )
            raise
        except BrokerError as exc:
            self._finish_idempotency(
                idempotency_key,
                status="failed",
                error=exc.message,
                error_code=exc.code,
            )
            self._mark_approval_used(approval_id)
            self._audit(
                declared,
                context,
                status="failed",
                digest=digest,
                started=started,
                error_code=exc.code,
                detail={"parameters": redact(cleaned), "error": exc.message},
            )
            raise
        except Exception as exc:  # noqa: BLE001 - normalize an adapter bug
            logger.warning("broker operation %s failed", declared.key, exc_info=True)
            message = f"the {declared.service} operation failed"
            self._finish_idempotency(
                idempotency_key,
                status="failed",
                error=message,
                error_code="internal_error",
            )
            self._mark_approval_used(approval_id)
            self._audit(
                declared,
                context,
                status="failed",
                digest=digest,
                started=started,
                error_code="internal_error",
                detail={"parameters": redact(cleaned)},
            )
            raise ExternalServiceError(message) from exc

    # -- internals -------------------------------------------------------
    def _execute(
        self, operation: Operation, parameters: Mapping[str, Any], context: CallContext
    ) -> Any:
        def call() -> Any:
            return operation.handler(context, dict(parameters))

        try:
            return _run_with_timeout(call, timeout=operation.timeout_seconds)
        except OperationTimeout:
            raise
        except BrokerError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("adapter %s raised", operation.key, exc_info=True)
            raise IntegrationUnavailable(
                f"the {operation.service} integration failed: "
                f"{type(exc).__name__}"
            ) from exc

    def _check_rate(self, operation: Operation) -> None:
        limit = max(
            1,
            int(
                operation.rate_limit_per_minute
                or (
                    _WRITE_LIMIT_PER_MINUTE
                    if operation.access is Access.WRITE
                    else _READ_LIMIT_PER_MINUTE
                )
            ),
        )
        now = self._clock()
        with self._lock:
            bucket = self._rate[operation.key]
            while bucket and now - bucket[0] >= 60.0:
                bucket.popleft()
            if len(bucket) >= limit:
                raise RateLimited(
                    f"{operation.key} allows {limit} calls per minute; try later"
                )
            bucket.append(now)

    def _claim_approval(
        self,
        operation: Operation,
        parameters: Mapping[str, Any],
        digest: str,
        *,
        approval_id: str,
        task_id: str,
    ) -> None:
        if not approval_id:
            raise ApprovalRequired(
                f"{operation.key} needs user approval before it can run",
                payload_hash=digest,
            )
        approvals = self._approvals
        if approvals is None:
            raise ApprovalInvalid("no approval store is configured")
        action = approvals.get_action(approval_id)
        if action is None:
            raise ApprovalInvalid("the approval id was not found")
        if getattr(action, "action_type", "") != "broker_operation":
            raise ApprovalInvalid("the approval is for a different kind of action")
        status = getattr(action, "status", "")
        if status != "approved":
            raise ApprovalInvalid(
                f"the approval is {status or 'not approved'}, not approved"
            )
        from ultron.tools.approval_store import action_is_expired

        if action_is_expired(action):
            raise ApprovalInvalid("the approval has expired")
        payload = dict(getattr(action, "payload", {}) or {})
        if payload.get("payload_hash") != digest:
            raise ApprovalInvalid(
                "the approved action does not match these parameters; request a "
                "new approval"
            )
        if payload.get("service") != operation.service:
            raise ApprovalInvalid("the approval is for a different service")
        if payload.get("operation") != operation.name:
            raise ApprovalInvalid("the approval is for a different operation")
        stored_task = str(payload.get("task_id") or "")
        if stored_task and task_id and stored_task != task_id:
            raise ApprovalInvalid("the approval is for a different task")
        claim = getattr(approvals, "claim_action", None)
        if claim is None:
            raise ApprovalInvalid("the approval store cannot claim an action")
        if not claim(approval_id):
            raise ApprovalInvalid(
                "the approval is already being used or has been used"
            )

    def _known_outcome(
        self, operation: Operation, digest: str, key: str, started: float
    ) -> BrokerResult | None:
        """Return a recorded outcome without needing a new approval.

        A replay is a read of what already happened: it cannot execute the
        operation again, so it does not need the approval that the first call
        used.
        """
        if not key:
            return None
        existing = self.store.get(key)
        if existing is None:
            return None
        if existing["payload_hash"] != digest:
            raise IdempotencyConflict(
                "this idempotency key is already used for different parameters"
            )
        if existing["status"] == "ok":
            stored = existing.get("result") or {}
            data = stored.get("data") if isinstance(stored, Mapping) else stored
            verified = (
                stored.get("verified") if isinstance(stored, Mapping) else None
            )
            return BrokerResult(
                service=operation.service,
                operation=operation.name,
                data=data,
                verified=verified,
                replayed=True,
                duration_ms=(time.monotonic() - started) * 1000,
                idempotency_key=key,
            )
        if existing["status"] in {"failed", "unverified"}:
            raise BrokerError(
                existing["error"] or "the earlier call with this key failed"
            )
        if existing["status"] == "uncertain":
            raise OperationOutcomeUncertain(
                "an earlier call with this idempotency key did not confirm its "
                "outcome; check the service before retrying"
            )
        age = self._clock() - float(existing.get("updated_at") or 0)
        if age >= self.stale_after:
            # The process that claimed this key died mid-call. The external
            # effect may exist, so the key becomes uncertain, never retried.
            self.store.fail(
                key,
                error_code="operation_uncertain",
                error="the earlier call did not finish",
                status="uncertain",
            )
            raise OperationOutcomeUncertain(
                "an earlier call with this idempotency key did not finish; "
                "check the service before retrying"
            )
        raise DuplicateOperation(
            "an identical operation is still running under this idempotency key"
        )

    def _claim_idempotency(
        self, operation: Operation, digest: str, key: str
    ) -> dict[str, Any] | None:
        if not key:
            return None
        existing = self.store.begin(
            key,
            service=operation.service,
            operation=operation.name,
            payload_hash=digest,
        )
        if existing is None:
            return None
        if existing["payload_hash"] != digest:
            raise IdempotencyConflict(
                "this idempotency key is already used for different parameters"
            )
        return existing

    def _finish_idempotency(
        self,
        key: str,
        *,
        status: str,
        result: Any = None,
        error: str = "",
        error_code: str = "",
    ) -> None:
        if not key:
            return
        if status == "ok":
            self.store.finish(key, status=status, result=result)
        else:
            self.store.fail(
                key, error_code=error_code, error=error, status=status
            )

    def _mark_approval_used(self, approval_id: str) -> None:
        if not approval_id or self._approvals is None:
            return
        try:
            self._approvals.update_status(approval_id, "executed")
        except Exception:  # noqa: BLE001 - the attempt is already audited
            logger.warning("could not mark approval %s executed", approval_id)

    def _audit(
        self,
        operation: Operation,
        context: CallContext,
        *,
        status: str,
        digest: str,
        started: float,
        error_code: str = "",
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        try:
            self.store.record(
                service=operation.service,
                operation=operation.name,
                status=status,
                access=operation.access.value,
                actor=context.actor,
                task_id=context.task_id,
                error_code=error_code,
                payload_hash=digest,
                approval_id=context.approval_id,
                idempotency_key=context.idempotency_key,
                duration_ms=(time.monotonic() - started) * 1000,
                detail=detail,
            )
        except Exception:  # noqa: BLE001 - audit failure must not mask outcome
            logger.warning("broker audit write failed", exc_info=True)

    def close(self) -> None:
        self.store.close()


__all__ = [
    "BrokerPolicy",
    "Integration",
    "ServiceBroker",
]
