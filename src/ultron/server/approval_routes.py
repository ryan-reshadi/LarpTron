"""REST endpoints for the proactive-agent approval queue."""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from ultron.tools.approval_store import (
    STATUS_APPROVED,
    STATUS_DENIED,
    ApprovalStore,
    PendingAction,
    action_is_expired,
)

try:
    from fastapi import APIRouter, HTTPException, Request
except ImportError:
    raise ImportError("fastapi is required for approval routes")

logger = logging.getLogger(__name__)

router = APIRouter()

# Singleton that shares the same DB file as ProactiveAgent (WAL mode is safe)
_store: Optional[ApprovalStore] = None


def _get_store(request: Optional[Request] = None) -> ApprovalStore:
    """The approval store for this app, or the process default.

    The server may inject the same store the worker manager uses. That keeps
    one approval record for a task and its approval route, and lets a test use
    temporary databases through the normal API.
    """
    if request is not None:
        injected = getattr(request.app.state, "approval_store", None)
        if injected is not None:
            return injected
        manager = getattr(request.app.state, "worker_manager", None)
        if manager is not None and hasattr(manager, "approval_store"):
            return manager.approval_store()
    global _store
    if _store is None:
        _store = ApprovalStore()
    return _store


def _record_task_event(
    action: PendingAction,
    event_type: str,
    message: str,
    *,
    manager: Any = None,
) -> None:
    """Mirror an approval decision into the bound task's event history.

    Most approvals are not tied to a worker task. Only a payload that names one
    is recorded, and a missing task is ignored.
    """
    task_id = str((action.payload or {}).get("task_id") or "")
    if not task_id:
        return
    try:
        if manager is None:
            from ultron.workers import get_worker_manager

            manager = get_worker_manager()
        if manager.store.get_task(task_id) is None:
            return
        manager.store.append_event(
            task_id,
            event_type,
            message=message,
            data={"approval_id": action.id},
        )
    except Exception:  # noqa: BLE001 - the decision itself already succeeded
        logger.debug("approval event mirror failed", exc_info=True)


def _serialize(action: PendingAction) -> Dict[str, Any]:
    return {
        "id": action.id,
        "action_type": action.action_type,
        "description": action.description,
        "payload": action.payload,
        "permission_key": action.permission_key,
        "tier": action.tier,
        "status": action.status,
        "created_at": action.created_at,
        "expires_at": action.expires_at,
    }


@router.get("/v1/approvals/pending")
async def list_pending_approvals(request: Request) -> Dict[str, Any]:
    store = _get_store(request)
    store.expire_stale()
    actions = store.list_pending()
    return {"actions": [_serialize(a) for a in actions], "count": len(actions)}


@router.post("/v1/approvals/{action_id}/approve")
async def approve_action(action_id: str, request: Request) -> Dict[str, Any]:
    store = _get_store(request)
    action = store.get_action(action_id)
    if action is None:
        raise HTTPException(status_code=404, detail="Action not found")
    if action_is_expired(action):
        # A late decision must not revive an expired approval.
        raise HTTPException(status_code=410, detail="Action has expired")
    status = store.approve_action(action_id)
    if status != STATUS_APPROVED:
        raise HTTPException(
            status_code=409,
            detail=f"the action is {status or 'missing'}; it cannot be approved",
        )
    _record_task_event(
        action,
        "approval_granted",
        "the user approved the action",
        manager=getattr(request.app.state, "worker_manager", None),
    )
    logger.info("Action %s approved via UI", action_id)
    return {"status": "approved", "id": action_id}


@router.post("/v1/approvals/{action_id}/deny")
async def deny_action(action_id: str, request: Request) -> Dict[str, Any]:
    store = _get_store(request)
    action = store.get_action(action_id)
    if action is None:
        raise HTTPException(status_code=404, detail="Action not found")
    if action_is_expired(action):
        raise HTTPException(status_code=410, detail="Action has expired")
    status = store.deny_action(action_id)
    if status != STATUS_DENIED:
        raise HTTPException(
            status_code=409,
            detail=(
                f"the action is {status or 'missing'}; it can no longer be "
                "denied"
            ),
        )
    _record_task_event(
        action,
        "approval_denied",
        "the user denied the action",
        manager=getattr(request.app.state, "worker_manager", None),
    )
    logger.info("Action %s denied via UI", action_id)
    return {"status": "denied", "id": action_id}


__all__ = ["router"]
