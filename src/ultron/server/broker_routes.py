"""Read-only HTTP surface for the service broker.

There is deliberately no route that runs an arbitrary operation from a request
body. Workers reach the broker only through the validated worker protocol, and
the UI reads integration health and the audit trail here. A write needs a
queued approval that is bound to one exact payload.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from ultron.broker import get_broker

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/ultron", tags=["broker"])


def _check(request: Request) -> None:
    from ultron.server.ultron_brain import _check as brain_check

    brain_check(request)


@router.get("/integrations")
def list_integrations(request: Request) -> dict[str, Any]:
    """Enabled services, operation contracts and configuration state.

    No token, no header and no secret value is ever included.
    """
    _check(request)
    broker = get_broker()
    return {
        "policy": broker.policy.status(),
        "integrations": broker.integration_status(),
    }


@router.get("/integrations/health")
def integration_health(request: Request) -> dict[str, Any]:
    _check(request)
    broker = get_broker()
    integrations = broker.integration_status()
    return {
        "healthy": sum(1 for item in integrations if item.get("configured")),
        "enabled": sum(1 for item in integrations if item.get("enabled")),
        "integrations": integrations,
    }


@router.get("/integrations/audit")
def integration_audit(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    task_id: str | None = Query(default=None, max_length=128),
) -> dict[str, Any]:
    """Recent broker calls. Parameters and results are already redacted."""
    _check(request)
    broker = get_broker()
    try:
        records = broker.store.list_audit(limit=limit, task_id=task_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("broker audit read failed")
        raise HTTPException(
            status_code=503, detail="the broker audit log is not available"
        ) from exc
    return {"records": records, "count": len(records)}


__all__ = ["router"]
