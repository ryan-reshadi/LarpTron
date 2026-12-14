"""A production provider that runs a task through the structured protocol.

This is not a reasoning model and it does not replace Freebuff. It is a real
provider in the normal execution path: the manager dispatches a task, the
provider follows a bounded plan from the task metadata, and every external
request goes through its protocol channel (validate, policy, broker, audit,
response).

It exists so the loop is usable and testable end to end before a reasoning
provider is enabled. The Freebuff adapter will use the same channel.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

from ultron.workers.base import (
    EventSink,
    ResultNotReady,
    TaskNotFound,
    TaskSpec,
    TaskStatus,
    TaskWorker,
    WorkerError,
    WorkerEvent,
    WorkerResult,
    WorkerStatus,
)
from ultron.workers.channel import ProtocolClient

logger = logging.getLogger(__name__)

DEFAULT_APPROVAL_TIMEOUT = 120.0
DEFAULT_POLL_INTERVAL = 0.1
MAX_STEPS = 40
MAX_STORED_JOBS = 256

_TERMINAL = frozenset(
    {
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.INTERRUPTED,
    }
)


class _Cancelled(Exception):
    """The user asked the manager to cancel this task."""


@dataclass
class _Job:
    status: TaskStatus = TaskStatus.RUNNING
    progress: float = 0.0
    message: str = "running"
    result: WorkerResult | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel: threading.Event = field(default_factory=threading.Event)


class LocalProtocolWorker(TaskWorker):
    """Follows a bounded protocol plan in the manager's normal worker path."""

    provider_id = "local"
    display_name = "Local protocol worker (broker-backed, no model call)"

    def __init__(
        self,
        *,
        approval_timeout: float = DEFAULT_APPROVAL_TIMEOUT,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
    ) -> None:
        self.approval_timeout = max(1.0, float(approval_timeout))
        self.poll_interval = max(0.02, float(poll_interval))
        self._jobs: dict[str, _Job] = {}
        self._channels: dict[str, ProtocolClient] = {}
        self._lock = threading.RLock()
        self._closing = False

    # -- manager binding -------------------------------------------------
    def bind_protocol(self, task_id: str, channel: ProtocolClient) -> None:
        with self._lock:
            self._channels[task_id] = channel

    def unbind_protocol(self, task_id: str) -> None:
        with self._lock:
            self._channels.pop(task_id, None)

    # -- TaskWorker ------------------------------------------------------
    def available(self) -> bool:
        return not self._closing

    def submit(self, task: TaskSpec, on_event: EventSink | None = None) -> str:
        if self._closing:
            raise WorkerError("the local worker is closing")
        channel = self._channels.get(task.id)
        if channel is None:
            raise WorkerError("the local worker has no protocol channel")
        steps = _steps(task)
        worker_task_id = f"local-{task.id}"
        job = _Job()
        with self._lock:
            self._jobs[worker_task_id] = job
        try:
            result = self._run(task, channel, job, steps, on_event)
        except _Cancelled:
            with self._lock:
                job.status = TaskStatus.CANCELLED
                job.message = "cancelled"
                job.finished_at = time.time()
            self._emit(on_event, "cancelled", "the task was cancelled")
            self._prune()
            return worker_task_id
        except WorkerError as exc:
            with self._lock:
                job.status = TaskStatus.FAILED
                job.message = str(exc)
                job.finished_at = time.time()
                job.result = WorkerResult(
                    summary="", error=str(exc), metadata={"provider": "local"}
                )
            self._prune()
            raise
        except Exception as exc:  # noqa: BLE001 - a provider bug, not a claim
            logger.warning("local worker failed", exc_info=True)
            with self._lock:
                job.status = TaskStatus.FAILED
                job.message = f"local worker failure: {type(exc).__name__}"
                job.finished_at = time.time()
                job.result = WorkerResult(
                    summary="", error=job.message, metadata={"provider": "local"}
                )
            self._prune()
            raise WorkerError(job.message) from exc
        with self._lock:
            job.status = TaskStatus.COMPLETED
            job.progress = 100.0
            job.message = "completed"
            job.finished_at = time.time()
            job.result = result
        self._emit(on_event, "completed", "local protocol worker completed")
        self._prune()
        return worker_task_id

    def status(self, worker_task_id: str) -> WorkerStatus:
        with self._lock:
            job = self._jobs.get(worker_task_id)
            if job is None:
                raise TaskNotFound(f"unknown local task {worker_task_id}")
            return WorkerStatus(
                state=job.status,
                worker_task_id=worker_task_id,
                progress=job.progress,
                message=job.message,
                metadata={
                    "started_at": job.started_at,
                    "finished_at": job.finished_at,
                },
            )

    def result(self, worker_task_id: str) -> WorkerResult:
        with self._lock:
            job = self._jobs.get(worker_task_id)
            if job is None:
                raise TaskNotFound(f"unknown local task {worker_task_id}")
            if job.result is not None and job.status in _TERMINAL:
                return job.result
        raise ResultNotReady(f"local task {worker_task_id} has no result")

    def cancel(self, worker_task_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(worker_task_id)
            if job is None:
                return False
            if job.status in _TERMINAL:
                return True
            job.cancel.set()
        return True

    def close(self) -> None:
        self._closing = True
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel.set()

    # -- plan execution --------------------------------------------------
    def _run(
        self,
        task: TaskSpec,
        channel: ProtocolClient,
        job: _Job,
        steps: list[Mapping[str, Any]],
        on_event: EventSink | None,
    ) -> WorkerResult:
        information = 0
        actions = 0
        artifacts: list[dict[str, Any]] = []
        summary = ""
        for index, step in enumerate(steps):
            self._check_cancel(job, channel)
            kind = str(step.get("type") or "").strip().lower()
            if kind == "information_request":
                response = channel.information_request(
                    _required(step, "service"),
                    _required(step, "operation"),
                    _parameters(step),
                )
                channel.require_ok(response)
                information += 1
            elif kind == "action_request":
                response = channel.action_request(
                    _required(step, "service"),
                    _required(step, "operation"),
                    _parameters(step),
                    idempotency_key=str(
                        step.get("idempotency_key")
                        or f"{task.id}-step-{index + 1}"
                    ),
                )
                if response.get("status") == "pending_approval":
                    approval_id = str(
                        (response.get("data") or {}).get("approval_id") or ""
                    )
                    if not approval_id:
                        raise WorkerError(
                            "the broker asked for approval without an id"
                        )
                    self._emit(
                        on_event,
                        "progress",
                        "waiting for the user to approve the action",
                    )
                    self._await_approval(channel, job, approval_id, on_event)
                    self._check_cancel(job, channel)
                    response = channel.action_request(
                        _required(step, "service"),
                        _required(step, "operation"),
                        _parameters(step),
                        approval_id=approval_id,
                        idempotency_key=str(
                            step.get("idempotency_key")
                            or f"{task.id}-step-{index + 1}"
                        ),
                    )
                channel.require_ok(response)
                actions += 1
                artifact = _artifact(response)
                if artifact is not None:
                    artifacts.append(artifact)
            elif kind in {"progress_update", "progress"}:
                response = channel.progress(
                    progress=_optional_number(step.get("progress")),
                    message=str(step.get("message") or ""),
                    phase=str(step.get("phase") or ""),
                )
                channel.require_ok(response)
                value = _optional_number(step.get("progress"))
                if value is not None:
                    with self._lock:
                        job.progress = value
                with self._lock:
                    job.message = str(step.get("message") or "working")
                self._emit(
                    on_event,
                    "progress",
                    str(step.get("message") or "working"),
                    progress=value,
                )
            elif kind == "task_decomposition":
                subtasks = step.get("subtasks")
                if not isinstance(subtasks, list):
                    raise WorkerError("a decomposition step needs a subtasks list")
                response = channel.decompose(subtasks)
                channel.require_ok(response)
            elif kind == "final_report":
                summary = str(step.get("summary") or "")
                response = channel.final_report(
                    summary or "the local worker completed its plan",
                    artifacts=artifacts,
                )
                channel.require_ok(response)
            else:
                raise WorkerError(f"unknown protocol step {kind!r}")
            with self._lock:
                job.progress = max(
                    job.progress, min(99.0, (index + 1) / len(steps) * 100)
                )
        if not summary:
            summary = (
                f"Local protocol worker completed {len(steps)} step(s): "
                f"{information} information request(s), {actions} action(s)."
            )
        if not any(
            str(step.get("type") or "").strip().lower() == "final_report"
            for step in steps
        ):
            response = channel.final_report(summary, artifacts=artifacts)
            channel.require_ok(response)
        return WorkerResult(
            summary=summary,
            artifacts=artifacts,
            metadata={
                "provider": "local",
                "steps": len(steps),
                "information_requests": information,
                "actions": actions,
            },
        )

    def _await_approval(
        self,
        channel: ProtocolClient,
        job: _Job,
        approval_id: str,
        on_event: EventSink | None,
    ) -> bool:
        """Wait for a person. Raises on cancellation, denial or timeout."""
        deadline = time.monotonic() + self.approval_timeout
        while time.monotonic() < deadline:
            self._check_cancel(job, channel)
            info = channel.get_approval(approval_id)
            status = str(info.get("status") or "")
            if status == "approved" and not info.get("expired"):
                return True
            if status in {"denied", "expired", "executed"} or info.get("expired"):
                raise WorkerError(
                    "the user did not approve the action "
                    f"(approval is {status or 'expired'})"
                )
            time.sleep(self.poll_interval)
        raise WorkerError(
            f"the action was not approved within {self.approval_timeout:.0f}s"
        )

    def _check_cancel(self, job: _Job, channel: ProtocolClient) -> None:
        if job.cancel.is_set() or channel.should_stop():
            raise _Cancelled()

    def _emit(
        self,
        on_event: EventSink | None,
        kind: str,
        message: str,
        *,
        progress: float | None = None,
    ) -> None:
        if on_event is None:
            return
        try:
            on_event(WorkerEvent(kind=kind, message=message, progress=progress))
        except Exception:  # noqa: BLE001 - a closed manager must not kill work
            logger.debug("local worker event sink failed", exc_info=True)

    def _prune(self) -> None:
        with self._lock:
            if len(self._jobs) <= MAX_STORED_JOBS:
                return
            finished = sorted(
                (
                    (job.started_at, worker_id)
                    for worker_id, job in self._jobs.items()
                    if job.status in _TERMINAL
                ),
                key=lambda item: item[0],
            )
            for _started, worker_id in finished[: len(self._jobs) - MAX_STORED_JOBS]:
                self._jobs.pop(worker_id, None)


def _steps(task: TaskSpec) -> list[Mapping[str, Any]]:
    raw = task.metadata.get("protocol") if isinstance(task.metadata, Mapping) else None
    if isinstance(raw, Mapping):
        raw = raw.get("steps")
    if not isinstance(raw, (list, tuple)) or not raw:
        raise WorkerError(
            "the local worker needs metadata.protocol.steps with at least one step"
        )
    if len(raw) > MAX_STEPS:
        raise WorkerError(f"a local plan allows at most {MAX_STEPS} steps")
    steps = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise WorkerError(f"protocol step {index + 1} is not an object")
        steps.append(dict(item))
    return steps


def _required(step: Mapping[str, Any], key: str) -> str:
    value = str(step.get(key) or "").strip()
    if not value:
        raise WorkerError(f"a protocol step is missing {key!r}")
    return value


def _parameters(step: Mapping[str, Any]) -> Mapping[str, Any]:
    value = step.get("parameters") or {}
    if not isinstance(value, Mapping):
        raise WorkerError("a protocol step's parameters must be an object")
    return value


def _optional_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _artifact(response: Mapping[str, Any]) -> dict[str, Any] | None:
    data = response.get("data") or {}
    result = data.get("result") if isinstance(data, Mapping) else None
    payload = result.get("data") if isinstance(result, Mapping) else None
    if not isinstance(payload, Mapping):
        return None
    path = str(payload.get("path") or "").strip()
    digest = str(payload.get("sha256") or "").strip()
    if not path or not digest:
        return None
    artifact = {
        "id": str(payload.get("name") or path),
        "path": path,
        "sha256": digest,
    }
    if payload.get("bytes") is not None:
        artifact["bytes"] = payload.get("bytes")
    return artifact


__all__ = ["LocalProtocolWorker"]
