"""The live protocol channel a running provider uses to talk to OpenUltron.

A provider never imports the protocol parser, the broker or the task store. The
manager hands it one object bound to the running task. Every call builds a
version-1 envelope, sends it through the manager's normal ingestion path and
returns the validated response.
"""

from __future__ import annotations

import threading
from typing import Any, Mapping

from ultron.workers.base import TERMINAL_STATUSES, TaskStatus, WorkerError


class ProtocolClient:
    """One task's structured channel to the worker manager."""

    def __init__(
        self,
        manager: Any,
        task_id: str,
        *,
        provider: str = "",
        worker_id: str = "",
    ) -> None:
        self._manager = manager
        self.task_id = task_id
        self.provider = provider
        self.worker_id = (worker_id or f"{provider or 'worker'}:{task_id}")[:128]
        self._lock = threading.Lock()
        self._counter = 0

    # -- transport -------------------------------------------------------
    def _request_id(self) -> str:
        with self._lock:
            self._counter += 1
            number = self._counter
        return f"{self.task_id}-{number}"[:128]

    def _send(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        body = {
            "protocol_version": "1",
            "workflow_id": self.task_id,
            "request_id": self._request_id(),
            "worker_id": self.worker_id,
            **payload,
        }
        return self._manager.ingest_worker_message(self.task_id, body)

    # -- worker requests -------------------------------------------------
    def information_request(
        self,
        service: str,
        operation: str,
        parameters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._send(
            {
                "type": "information_request",
                "service": service,
                "operation": operation,
                "parameters": dict(parameters or {}),
            }
        )

    def action_request(
        self,
        service: str,
        operation: str,
        parameters: Mapping[str, Any] | None = None,
        *,
        approval_id: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "type": "action_request",
            "service": service,
            "operation": operation,
            "parameters": dict(parameters or {}),
        }
        if approval_id:
            body["approval_id"] = approval_id
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return self._send(body)

    def progress(
        self,
        *,
        progress: float | None = None,
        message: str = "",
        phase: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"type": "progress_update"}
        if progress is not None:
            body["progress"] = progress
        if message:
            body["message"] = message
        if phase:
            body["phase"] = phase
        return self._send(body)

    def final_report(
        self,
        summary: str,
        *,
        artifacts: list[Mapping[str, Any]] | None = None,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"type": "final_report", "summary": summary}
        if artifacts:
            body["artifacts"] = [dict(item) for item in artifacts]
        if warnings:
            body["warnings"] = list(warnings)
        return self._send(body)

    def decompose(
        self, subtasks: list[Mapping[str, Any]]
    ) -> dict[str, Any]:
        return self._send(
            {
                "type": "task_decomposition",
                "subtasks": [dict(item) for item in subtasks],
            }
        )

    # -- local observations ----------------------------------------------
    def get_approval(self, approval_id: str) -> dict[str, Any]:
        return self._manager.approval_status(approval_id)

    def should_stop(self) -> bool:
        """True when this task is no longer runnable.

        This covers an explicit cancellation and every terminal outcome. A
        provider waiting for a person must stop when a timeout or another
        terminal transition has already closed the task, so it cannot act
        after the manager stopped owning it.
        """
        task = self._manager.store.get_task(self.task_id)
        if task is None:
            return True
        return task.status is TaskStatus.CANCELLING or task.status in TERMINAL_STATUSES

    def cancel_requested(self) -> bool:
        """Backward-compatible alias for :meth:`should_stop`."""
        return self.should_stop()

    def require_ok(self, response: Mapping[str, Any]) -> Mapping[str, Any]:
        """Raise a clear provider error for a refused or failed request."""
        status = str(response.get("status") or "")
        if status in {"ok", "recorded", "accepted", "pending_approval"}:
            return response
        error = response.get("error") or {}
        message = str(error.get("message") or "the request was refused")
        raise WorkerError(message)


__all__ = ["ProtocolClient"]
