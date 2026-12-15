"""Restart recovery.

On startup OpenUltron reloads durable state, requeues jobs that were claimed
but not finished, marks sessions whose runtime it cannot prove as lost, and
parks missions that were mid-flight for an explicit resume. It never repeats a
destructive or externally visible operation blindly.
"""

from __future__ import annotations

import logging
from typing import Any

from ultron.orchestrator.models import (
    MISSION_TERMINAL,
    MessageState,
    MissionState,
    SessionState,
)
from ultron.orchestrator.notifications import reconcile_notifications

logger = logging.getLogger(__name__)

_RECONCILE_STATES = (
    MissionState.SCHEDULED.value,
    MissionState.RUNNING.value,
    MissionState.IMPLEMENTATION_COMPLETE.value,
    MissionState.INTEGRATION_PENDING.value,
    MissionState.REVIEW_PENDING.value,
    MissionState.ACCEPTANCE_PENDING.value,
)


def reconcile(store: Any, scheduler: Any = None) -> dict[str, Any]:
    """Reconcile durable state. Returns a report of every decision made."""
    report: dict[str, Any] = {
        "jobs_requeued": 0,
        "messages_requeued": 0,
        "missions_paused": [],
        "sessions_lost": 0,
        "changes_requeued": 0,
        "notifications_created": 0,
        "errors": [],
    }

    try:
        report["jobs_requeued"] = len(store.recover_running_jobs())
    except Exception as exc:  # noqa: BLE001 - recovery reports, never crashes
        report["errors"].append(f"jobs: {exc}")

    # An interpretation is safe to retry: it applies nothing until it passes a
    # stale check, and the message id makes the retry idempotent.
    try:
        for message in _pending_messages(store):
            pending = [
                item
                for item in store.list_queue(limit=200)
                if item.kind == "interpret_message"
                and item.mission_id == ""
                and item.payload.get("message_id") == message.message_id
                and item.status in {"queued", "running"}
            ]
            if pending:
                continue
            store.enqueue(
                lane="interactive",
                kind="interpret_message",
                priority=80,
                payload={
                    "conversation_id": message.conversation_id,
                    "message_id": message.message_id,
                    "request_id": message.request_id,
                    "revision": store.require_conversation(
                        message.conversation_id
                    ).revision,
                },
                dedupe_key=f"interpret:{message.message_id}",
            )
            report["messages_requeued"] += 1
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"messages: {exc}")

    try:
        for mission in store.list_missions(states=_RECONCILE_STATES, limit=200):
            if MissionState(mission.state) in MISSION_TERMINAL:
                continue
            active_jobs = [
                item
                for item in store.list_queue(limit=300)
                if item.mission_id == mission.mission_id
                and item.status in {"queued", "running"}
            ]
            for session in store.list_sessions(mission_id=mission.mission_id, limit=20):
                if SessionState(session.state) in {
                    SessionState.ACTIVE,
                    SessionState.CREATED,
                }:
                    store.update_session(
                        session.session_id,
                        state=SessionState.LOST,
                        error="the process restarted during this session",
                    )
                    report["sessions_lost"] += 1
            if active_jobs:
                continue
            try:
                store.transition_mission(
                    mission.mission_id,
                    MissionState.PAUSED,
                    reason=(
                        "recovered after a restart without a running job; send "
                        "'/resume' to continue"
                    ),
                )
                report["missions_paused"].append(mission.mission_id)
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(f"mission {mission.mission_id}: {exc}")
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"missions: {exc}")

    if scheduler is not None and getattr(scheduler, "cim", None) is not None:
        try:
            report["changes_requeued"] = len(scheduler.cim.recover())
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"cim: {exc}")

    try:
        report["notifications_created"] = reconcile_notifications(store)
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"notifications: {exc}")

    store.append_audit(
        "recovery_completed",
        actor="openultron",
        subject_type="system",
        subject_id="recovery",
        message="restart recovery finished",
        data={
            "jobs_requeued": report["jobs_requeued"],
            "missions_paused": report["missions_paused"],
            "sessions_lost": report["sessions_lost"],
            "changes_requeued": report["changes_requeued"],
            "notifications_created": report["notifications_created"],
            "errors": report["errors"],
        },
    )
    return report


def _pending_messages(store: Any) -> list[Any]:
    pending: list[Any] = []
    for conversation in store.list_conversations(limit=200):
        for message in store.list_messages(conversation.conversation_id, limit=200):
            if message.state == MessageState.INTERPRETATION_PENDING.value:
                pending.append(message)
    return pending


__all__ = ["reconcile"]
