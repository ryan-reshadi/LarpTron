"""HTTP routes for worker tasks.

Handlers only translate HTTP to manager calls. Execution happens in the
manager's background thread, so a request never waits for a worker.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ultron.workers import get_worker_manager
from ultron.workers.base import (
    DelegationDisabled,
    InvalidTransition,
    ProviderDisabled,
    ResultNotReady,
    TaskNotFound,
    TaskStatus,
    UnknownProvider,
    WorkerBusy,
    WorkerError,
    WorkerShuttingDown,
    WorkerUnavailable,
)
from ultron.workers.projects import InvalidProjectPath, UnregisteredProject

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/ultron/workers", tags=["workers"])


class WorkerTaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=20000)
    project_path: str = Field(default="", max_length=1024)
    provider: str = Field(default="fake", max_length=64)
    priority: int = Field(default=0, ge=0, le=100)
    review_required: bool = True
    # The manager enforces MAX_METADATA_BYTES on the encoded payload.
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkerResolveRequest(BaseModel):
    status: str = Field(min_length=1, max_length=32)
    reason: str = Field(min_length=1, max_length=2000)


def _manager(request: Request):
    manager = getattr(request.app.state, "worker_manager", None)
    if manager is None:
        manager = get_worker_manager()
        # Bind the app to the process manager on first use. The approval
        # routes then share its store and its task-event mirror.
        request.app.state.worker_manager = manager
    return manager


def _check(request: Request, *, json_body: bool = False) -> None:
    # Same CSRF + DNS-rebinding guard as the rest of the Ultron API.
    from ultron.server.ultron_brain import _check as brain_check

    brain_check(request, json_body=json_body)


def _require_json(request: Request) -> None:
    """A JSON-only write answers 415 for an unsupported content type."""
    raw = request.headers.get("content-type") or ""
    media = raw.split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise HTTPException(
            status_code=415,
            detail="this endpoint accepts application/json only",
        )


def json_only(request: Request) -> None:
    """Route dependency: runs before body validation, so 415 wins over 422."""
    _require_json(request)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (DelegationDisabled, UnregisteredProject)):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, InvalidProjectPath):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, TaskNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, WorkerBusy):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, (ProviderDisabled, WorkerUnavailable, WorkerShuttingDown)):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, UnknownProvider):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, (InvalidTransition, ResultNotReady)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, WorkerError):
        return HTTPException(status_code=400, detail=str(exc))
    logger.exception("worker route failed")
    return HTTPException(status_code=500, detail="worker operation failed")


@router.post("/tasks", dependencies=[Depends(json_only)])
def create_worker_task(req: WorkerTaskCreate, request: Request) -> dict[str, Any]:
    """Create a task and submit it. Returns the task id and initial status."""
    _check(request, json_body=True)
    manager = _manager(request)
    try:
        task = manager.create_and_submit(
            title=req.title,
            description=req.description,
            project_path=req.project_path,
            provider=req.provider,
            priority=req.priority,
            metadata=req.metadata,
            review_required=req.review_required,
        )
    except Exception as exc:  # noqa: BLE001 - mapped to typed HTTP errors
        raise _http_error(exc) from exc
    return {"task": task}


@router.get("/tasks")
def list_worker_tasks(
    request: Request,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    _check(request)
    parsed: TaskStatus | str | None = status
    if status:
        try:
            parsed = TaskStatus(status)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"unknown task status {status!r}"
            ) from exc
    try:
        tasks = _manager(request).list_tasks(
            status=parsed, limit=limit, offset=offset
        )
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"tasks": tasks, "count": len(tasks)}


@router.get("/tasks/{task_id}")
def get_worker_task(task_id: str, request: Request) -> dict[str, Any]:
    _check(request)
    try:
        return _manager(request).status(task_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@router.get("/tasks/{task_id}/events")
def get_worker_events(
    task_id: str,
    request: Request,
    after_id: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict[str, Any]:
    _check(request)
    try:
        events = _manager(request).events(task_id, after_id=after_id, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"task_id": task_id, "events": events, "count": len(events)}


@router.get("/tasks/{task_id}/messages")
def get_worker_messages(
    task_id: str,
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    """The structured protocol log for one task."""
    _check(request)
    try:
        messages = _manager(request).worker_messages(task_id, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"task_id": task_id, "messages": messages, "count": len(messages)}


@router.get("/tasks/{task_id}/result")
def get_worker_result(task_id: str, request: Request) -> dict[str, Any]:
    _check(request)
    try:
        result = _manager(request).result(task_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"task_id": task_id, "result": result}


@router.get("/tasks/{task_id}/changes")
def get_worker_changes(task_id: str, request: Request) -> dict[str, Any]:
    _check(request)
    try:
        changes = _manager(request).changes(task_id)
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"task_id": task_id, "changes": changes, "count": len(changes)}


@router.post("/tasks/{task_id}/cancel")
def cancel_worker_task(task_id: str, request: Request) -> dict[str, Any]:
    _check(request)
    try:
        return {"task": _manager(request).cancel(task_id)}
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@router.post("/tasks/{task_id}/review")
def request_worker_review(task_id: str, request: Request) -> dict[str, Any]:
    """Queue the existing approval record for a completed result."""
    _check(request)
    try:
        return {
            "task_id": task_id,
            "review": _manager(request).request_review(task_id),
        }
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc


@router.post("/tasks/{task_id}/resolve", dependencies=[Depends(json_only)])
def resolve_worker_task(
    task_id: str, req: WorkerResolveRequest, request: Request
) -> dict[str, Any]:
    """Resolve a task the manager could not classify. Reason is required."""
    _check(request, json_body=True)
    try:
        task = _manager(request).resolve_reconciliation(
            task_id, status=req.status, reason=req.reason
        )
    except Exception as exc:  # noqa: BLE001
        raise _http_error(exc) from exc
    return {"task": task}


__all__ = ["router"]
