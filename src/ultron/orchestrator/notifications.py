"""Durable background-job completion packets, notifications and follow-ups.

A mission is the canonical background job. When it reaches a terminal state,
one compact completion packet is persisted with the mission result and one
concise notification is published to the conversation. Delivery is idempotent:
the notification id and conversation message id both derive from the mission
id, so retries, restarts and reconnects never duplicate a notification.
"""

from __future__ import annotations

import re
import time
from typing import Any, Mapping

from ultron.orchestrator.models import MISSION_TERMINAL, MessageState, MissionState

MAX_DETAILS = 8
MAX_ARTIFACTS = 12
MAX_FILE_ARTIFACTS = 6
MAX_DETAIL_CONTENT = 500
MAX_SUMMARY_CHARS = 500
MAX_NOTIFICATION_BODY = 300
MAX_REPLY_CHARS = 2000
MAX_RECENT_CANDIDATES = 5

_STATUS_BY_MISSION_STATE = {
    "accepted": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "rejected": "rejected",
}
TERMINAL_NOTIFICATION_STATES = tuple(_STATUS_BY_MISSION_STATE)

_TOPIC_TERMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("tests", ("test", "tests", "verification", "verified", "check", "checks")),
    (
        "change",
        ("change", "changed", "changes", "file", "files", "diff", "revision", "commit"),
    ),
    ("review", ("review", "reviewed", "reviewer", "verdict")),
    ("tasks", ("task", "tasks", "step", "steps")),
)
_SUMMARY_TERMS = (
    "summary",
    "what happened",
    "status",
    "result",
    "results",
    "finished",
    "complete",
    "completed",
    "done",
    "what did it do",
    "how did it go",
    "did it pass",
    "did it work",
    "did it succeed",
    "pass",
    "passed",
    "fail",
    "failed",
    "failure",
    "error",
    "errors",
)
_FOLLOWUP_STARTS = (
    "show me",
    "what ",
    "what's",
    "whats",
    "tell me",
    "give me",
    "details",
    "detail",
    "summary",
    "status",
    "result",
    "results",
    "did it",
    "did ",
    "was it",
    "is it",
    "has it",
    "were ",
    "how did ",
    "how was ",
    "how were ",
    "why did ",
    "why was ",
)
_ACTIVE_STATUS_TERMS = (
    "status",
    "progress",
    "still running",
    "still working",
    "is it done",
    "is it finished",
    "how is it going",
    "how is the mission",
    "how's the mission",
    "where is the mission",
    "what is it doing",
)
_ACTION_STARTS = (
    "create ",
    "add ",
    "make ",
    "update ",
    "cancel ",
    "remove ",
    "delete ",
    "rename ",
    "set ",
    "move ",
    "schedule ",
    "change the",
    "mark ",
)


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _compact(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def background_acknowledgement(mission: Any) -> str:
    """Short notice returned immediately after background work is queued."""
    return (
        "I'm working on this in the background. "
        "I'll let you know when I have the result."
    )


def _mission_reason(store: Any, mission: Any, audits: list[dict[str, Any]]) -> str:
    for event in reversed(audits):
        if event.get("event_type") in {
            "mission_failed",
            "mission_cancelled",
            "mission_rejected",
        }:
            message = str(event.get("message") or "").strip()
            if message:
                return message
    reason = str(mission.blocked_reason or "").strip()
    if not reason:
        reason = str(mission.result.get("reason") or "").strip()
    return reason


def _change_files(audits: list[dict[str, Any]], change_id: str) -> list[str]:
    files: list[str] = []
    for event in audits:
        if event.get("event_type") != "change_submitted":
            continue
        if change_id and str(event.get("subject_id") or "") != change_id:
            continue
        data = event.get("data") or {}
        for item in data.get("files") or []:
            name = str(item)
            if name and name not in files:
                files.append(name)
    return files


def _detail(key: str, title: str, content: str) -> dict[str, str]:
    return {
        "key": key,
        "title": title,
        "content": _compact(content, MAX_DETAIL_CONTENT),
    }


def build_completion_packet(store: Any, mission: Any) -> dict[str, Any]:
    """Build a compact, bounded packet from persisted mission evidence."""
    status = _STATUS_BY_MISSION_STATE.get(mission.state, mission.state)
    title = _clip(mission.goal, 160)
    audits = store.list_audit(mission_id=mission.mission_id, limit=300)
    tasks = store.list_tasks(mission_id=mission.mission_id, limit=50)
    changes = store.list_changes(mission_id=mission.mission_id, limit=5)
    latest = changes[0] if changes else None
    reason = _mission_reason(store, mission, audits)
    details: list[dict[str, str]] = []
    files: list[str] = []

    if latest is not None:
        files = _change_files(audits, latest.change_id)
        change_parts = [f"{latest.change_id}: {latest.status}"]
        if latest.summary:
            change_parts.append(_clip(latest.summary, 200))
        if latest.integration_revision:
            change_parts.append(
                f"integrated at {latest.integration_revision[:12]}"
            )
        if files:
            change_parts.append("files: " + ", ".join(files[:10]))
        details.append(
            _detail("change", "Change", "; ".join(change_parts))
        )

    test_lines: list[str] = []
    if latest is not None:
        evidence = latest.evidence if isinstance(latest.evidence, Mapping) else {}
        for item in evidence.get("tests") or []:
            if not isinstance(item, Mapping):
                continue
            command = _clip(item.get("command"), 120)
            passed = item.get("passed")
            verdict = (
                "PASS"
                if passed is True
                else "FAIL"
                if passed is False
                else "UNKNOWN"
            )
            line = f"{command} -> {verdict}"
            summary = _clip(item.get("summary"), 80)
            if summary:
                line += f" ({summary})"
            output = _compact(item.get("output"), 160)
            if output:
                line += f": {output}"
            test_lines.append(line)
    checks = (
        mission.result.get("checks")
        if isinstance(mission.result, Mapping)
        else None
    )
    for item in checks or []:
        if not isinstance(item, Mapping):
            continue
        name = _clip(item.get("name"), 80)
        verdict = "passed" if item.get("passed") else "failed"
        detail = _clip(item.get("detail"), 100)
        line = f"acceptance {name}: {verdict}"
        if detail:
            line += f" ({detail})"
        test_lines.append(line)
    if test_lines:
        details.append(
            _detail("tests", "Tests and checks", " | ".join(test_lines))
        )

    review = (
        mission.result.get("review")
        if isinstance(mission.result, Mapping)
        else None
    )
    executive_summary = ""
    if isinstance(review, Mapping):
        executive_summary = _clip(
            review.get("executive_summary"), 280
        )
    if isinstance(review, Mapping) and (
        review.get("verdict") or review.get("summary")
    ):
        review_parts = []
        if review.get("verdict"):
            review_parts.append(str(review.get("verdict")))
        if review.get("summary"):
            review_parts.append(_clip(review.get("summary"), 180))
        findings = review.get("findings") or []
        if findings:
            review_parts.append(f"{len(findings)} finding(s)")
            for finding in findings[:3]:
                if isinstance(finding, Mapping):
                    issue = _clip(finding.get("issue"), 100)
                    if issue:
                        review_parts.append(issue)
        details.append(_detail("review", "Review", "; ".join(review_parts)))

    if tasks:
        task_parts = [f"{len(tasks)} task(s):"]
        for task in tasks[:10]:
            task_parts.append(f"{task.state}: {_clip(task.title, 80)}")
        details.append(_detail("tasks", "Tasks", "; ".join(task_parts)))

    if reason and status in {"failed", "cancelled", "rejected", "completed"}:
        label = {
            "failed": "Failure reason",
            "cancelled": "Cancellation reason",
            "rejected": "Rejection reason",
            "completed": "Result",
        }[status]
        details.append(_detail("reason", label, reason))

    artifacts: list[dict[str, str]] = []
    if mission.workspace_id:
        artifacts.append({"kind": "workspace", "path": mission.workspace_id})
    if latest is not None:
        artifacts.append({"kind": "change", "id": latest.change_id})
        if latest.integration_revision:
            artifacts.append(
                {"kind": "revision", "id": latest.integration_revision}
            )
    for name in files[:MAX_FILE_ARTIFACTS]:
        artifacts.append({"kind": "file", "path": name})
    for session in store.list_sessions(mission_id=mission.mission_id, limit=10):
        artifacts.append({"kind": "session", "id": session.session_id})

    if status == "completed":
        summary = f"Mission '{title}' completed and was accepted."
        if files:
            summary += f" It changed {len(files)} file(s)."
        elif latest is not None and latest.integration_revision:
            summary += " The change was integrated."
    elif status == "failed":
        summary = f"Mission '{title}' failed."
        if reason:
            summary += f" {_clip(reason, 220)}"
    elif status == "cancelled":
        summary = f"Mission '{title}' was cancelled."
        if reason:
            summary += f" {_clip(reason, 220)}"
    else:
        summary = f"Mission '{title}' was rejected."
        if reason:
            summary += f" {_clip(reason, 220)}"
    if not executive_summary:
        if status == "completed":
            executive_summary = _clip(summary, 260)
        elif reason:
            executive_summary = _clip(reason, 240)
        else:
            executive_summary = _clip(
                {
                    "failed": "The run failed.",
                    "cancelled": "The run was cancelled.",
                    "rejected": "The run was rejected.",
                }.get(status, "The run finished."),
                240,
            )

    return {
        "job_id": mission.mission_id,
        "job_type": "mission",
        "title": title,
        "status": status,
        "mission_state": mission.state,
        "conversation_id": mission.conversation_id,
        "completed_at": float(mission.updated_at or time.time()),
        "summary": _clip(summary, MAX_SUMMARY_CHARS),
        "executive_summary": executive_summary,
        "details": details[:MAX_DETAILS],
        "artifacts": artifacts[:MAX_ARTIFACTS],
    }


def notification_body(packet: Mapping[str, Any]) -> str:
    """A concise heads-up. It never pastes raw output or a long summary."""
    title = _clip(packet.get("title"), 120)
    status = str(packet.get("status") or "")
    executive_summary = _clip(packet.get("executive_summary"), 240)
    if status == "completed":
        body = f"Mission '{title}' is finished."
        if executive_summary:
            body += f" {executive_summary}"
        else:
            body += " I have a summary and the key details ready if you want them."
    elif status == "failed":
        body = (
            f"Mission '{title}' failed. "
            "I have the failure summary ready if you want it."
        )
    elif status == "cancelled":
        body = (
            f"Mission '{title}' was cancelled. "
            "I have the cancellation summary ready if you want it."
        )
    else:
        body = (
            f"Mission '{title}' was rejected. "
            "I have the rejection summary ready if you want it."
        )
    return _clip(body, MAX_NOTIFICATION_BODY)


def notification_id_for(mission_id: str) -> str:
    return f"notif:{mission_id}"


def message_id_for(mission_id: str) -> str:
    return f"msg-notif-{mission_id}"


def ensure_terminal_notification(
    store: Any, mission_id: str
) -> dict[str, Any] | None:
    """Publish one completion notification for a terminal mission.

    Safe to call more than once, from any terminal transition, a retry or
    restart recovery. The packet and notification are committed together.
    """
    mission = store.get_mission(mission_id)
    if mission is None:
        return None
    status = _STATUS_BY_MISSION_STATE.get(mission.state)
    if status is None:
        return None
    notification_id = notification_id_for(mission.mission_id)
    existing = store.get_notification(notification_id)
    if existing is not None:
        return existing
    packet = (
        mission.result.get("completion_packet")
        if isinstance(mission.result, Mapping)
        else None
    )
    if not isinstance(packet, Mapping) or not packet.get("job_id"):
        packet = build_completion_packet(store, mission)
    else:
        packet = dict(packet)
    body = notification_body(packet)
    with store.transaction():
        existing = store.get_notification(notification_id)
        if existing is not None:
            return existing
        current = store.require_mission(mission.mission_id)
        current_packet = (
            current.result.get("completion_packet")
            if isinstance(current.result, Mapping)
            else None
        )
        if not isinstance(current_packet, Mapping):
            result = dict(current.result or {})
            result["completion_packet"] = dict(packet)
            store.update_mission_fields(
                mission.mission_id, {"result": result}
            )
        if mission.conversation_id and store.get_conversation(
            mission.conversation_id
        ) is not None:
            store.add_message(
                mission.conversation_id,
                role="assistant",
                content=body,
                modality="system",
                state=MessageState.COMPLETED.value,
                message_id=message_id_for(mission.mission_id),
                mission_ids=[mission.mission_id],
            )
        notification = store.add_notification(
            notification_id,
            conversation_id=mission.conversation_id,
            mission_id=mission.mission_id,
            status=status,
            title=str(packet.get("title") or ""),
            summary=str(packet.get("summary") or ""),
            body=body,
            data=packet,
        )
        store.append_audit(
            "completion_notification",
            actor="openultron",
            subject_type="mission",
            subject_id=mission.mission_id,
            conversation_id=mission.conversation_id,
            mission_id=mission.mission_id,
            message=body,
            data={
                "notification_id": notification_id,
                "status": status,
                "mission_state": mission.state,
                "conversation_id": mission.conversation_id,
                "title": packet.get("title") or "",
                "summary": packet.get("summary") or "",
                "details": [
                    str(item.get("key") or "")
                    for item in packet.get("details") or []
                    if isinstance(item, Mapping)
                ],
            },
        )
    return notification


def reconcile_notifications(store: Any, *, limit: int = 500) -> int:
    """Create any missing notifications for already-terminal missions."""
    created = 0
    try:
        missions = store.list_missions(
            states=TERMINAL_NOTIFICATION_STATES, limit=limit
        )
    except Exception:  # noqa: BLE001 - recovery reports, never crashes
        return 0
    for mission in missions:
        notification_id = notification_id_for(mission.mission_id)
        if store.get_notification(notification_id):
            continue
        ensure_terminal_notification(store, mission.mission_id)
        if store.get_notification(notification_id) is not None:
            created += 1
    return created


def _requested_topic(lowered: str) -> str | None:
    for topic, terms in _TOPIC_TERMS:
        for term in terms:
            if re.search(rf"\b{re.escape(term)}\b", lowered):
                return topic
    if "detail" in lowered:
        return "details"
    for term in _SUMMARY_TERMS:
        if re.search(rf"\b{re.escape(term)}\b", lowered):
            return "summary"
    return None


def _is_followup(lowered: str) -> bool:
    if lowered.startswith(_ACTION_STARTS):
        return False
    return any(lowered.startswith(start) for start in _FOLLOWUP_STARTS)


def _detail_matches(topic: str, detail: Mapping[str, Any]) -> bool:
    key = str(detail.get("key") or "").lower()
    title = str(detail.get("title") or "").lower()
    haystack = f"{key} {title}"
    if topic == "tests":
        return any(word in haystack for word in ("test", "check", "verify"))
    if topic == "change":
        return "change" in haystack or "file" in haystack
    if topic == "review":
        return "review" in haystack
    if topic == "tasks":
        return "task" in haystack
    return False


def _select_notification(
    notifications: list[dict[str, Any]], lowered: str
) -> tuple[dict[str, Any] | None, str]:
    if len(notifications) == 1:
        return notifications[0], ""
    matches = []
    for item in notifications:
        mission_id = str(item.get("mission_id") or "").lower()
        title = str(item.get("title") or "").lower()
        if (mission_id and mission_id in lowered) or (
            len(title) >= 4 and title in lowered
        ):
            matches.append(item)
    if len(matches) == 1:
        return matches[0], ""
    if any(
        phrase in lowered
        for phrase in ("latest", "last job", "most recent", "last mission")
    ):
        return notifications[0], ""
    labels = []
    for item in notifications[:MAX_RECENT_CANDIDATES]:
        title = _clip(item.get("title"), 60)
        labels.append(f"'{title}' ({item.get('mission_id')})")
    question = (
        "I have summaries for more than one recent job: "
        + ", ".join(labels[:4])
        + ". Which one do you mean?"
    )
    return None, _clip(question, 600)


def _reply_from_packet(
    notification: Mapping[str, Any],
    packet: Mapping[str, Any],
    topic: str,
) -> tuple[str, bool]:
    title = _clip(packet.get("title") or notification.get("title"), 120)
    status = str(packet.get("status") or notification.get("status") or "")
    summary = str(packet.get("summary") or notification.get("summary") or "")
    details = [
        item
        for item in packet.get("details") or []
        if isinstance(item, Mapping)
    ]
    if topic == "summary":
        executive_summary = str(packet.get("executive_summary") or "").strip()
        return (
            f"Mission '{title}' status: {status}. "
            f"{executive_summary or summary}"
        )[:MAX_REPLY_CHARS], True
    if topic == "details":
        if not details:
            return (
                f"The retained completion summary for '{title}' has no details. "
                "I did not start a new run to retrieve any."
            ), False
        lines = [f"Retained details for '{title}' ({status}):"]
        for item in details:
            lines.append(
                f"- {item.get('title') or item.get('key')}: "
                f"{item.get('content') or ''}"
            )
        return "\n".join(lines)[:MAX_REPLY_CHARS], True
    matches = [item for item in details if _detail_matches(topic, item)]
    labels = {
        "tests": "test or check results",
        "change": "change details",
        "review": "review details",
        "tasks": "task details",
    }
    if not matches:
        return (
            f"The retained completion summary for '{title}' does not include "
            f"{labels.get(topic, topic)}. I did not start a new run to fetch it."
        ), False
    lines = [f"From the retained completion summary for '{title}' ({status}):"]
    for item in matches:
        lines.append(
            f"{item.get('title') or item.get('key')}: "
            f"{item.get('content') or ''}"
        )
    return "\n".join(lines)[:MAX_REPLY_CHARS], True


def resolve_completion_followup(
    store: Any, conversation_id: str, text: str
) -> dict[str, Any] | None:
    """Answer a follow-up from retained completion data when possible.

    Returns ``None`` when the text is not a completion follow-up or when a
    clarification is pending, so the normal interpretation path still runs.
    """
    lowered = " ".join(str(text or "").lower().split())
    if not lowered or not _is_followup(lowered):
        return None
    state = store.get_preference(
        conversation_id, "local_interpretation_state", {}
    )
    if isinstance(state, Mapping) and state.get("pending_clarification"):
        return None
    notifications = [
        item
        for item in store.list_notifications(
            conversation_id=conversation_id, limit=20
        )
        if item.get("mission_id")
    ][:MAX_RECENT_CANDIDATES]
    if not notifications:
        return None
    topic = _requested_topic(lowered)
    if topic is None:
        # A question about a finished job with no detail word still asks for
        # its summary when it mentions the completion itself.
        if not any(
            term in lowered
            for term in ("finished", "completed", "job", "mission")
        ):
            return None
        topic = "summary"
    selected, question = _select_notification(notifications, lowered)
    if selected is None:
        return {
            "reply": question,
            "topic": topic,
            "clarification": True,
            "answered": False,
            "notification_id": "",
            "mission_id": "",
            "kind": "completion",
        }
    packet = selected.get("data")
    if not isinstance(packet, Mapping):
        packet = {}
    reply, answered = _reply_from_packet(selected, packet, topic)
    return {
        "reply": reply,
        "topic": topic,
        "clarification": False,
        "answered": answered,
        "notification_id": selected.get("notification_id") or "",
        "mission_id": selected.get("mission_id") or "",
        "kind": "completion",
    }


def _named_in_text(job_id: Any, title: Any, lowered: str) -> bool:
    job_id_text = str(job_id or "").lower()
    title_text = str(title or "").lower()
    return bool(
        (job_id_text and job_id_text in lowered)
        or (len(title_text) >= 4 and title_text in lowered)
    )


def resolve_background_followup(
    store: Any, conversation_id: str, text: str
) -> dict[str, Any] | None:
    """Answer a status question about an active job without starting work.

    This binds a question about already-running work to its canonical mission
    record instead of letting model interpretation create a duplicate job.
    """
    lowered = " ".join(str(text or "").lower().split())
    if not lowered or lowered.startswith(_ACTION_STARTS):
        return None
    state = store.get_preference(
        conversation_id, "local_interpretation_state", {}
    )
    if isinstance(state, Mapping) and state.get("pending_clarification"):
        return None
    if not any(term in lowered for term in _ACTIVE_STATUS_TERMS):
        return None
    try:
        missions = [
            mission
            for mission in store.list_missions(
                conversation_id=conversation_id, limit=20
            )
            if MissionState(mission.state) not in MISSION_TERMINAL
        ]
    except Exception:  # noqa: BLE001 - keep the input path resilient
        return None
    if not missions:
        return None
    if (
        "task" in lowered
        and "mission" not in lowered
        and "job" not in lowered
        and not any(
            _named_in_text(mission.mission_id, mission.goal, lowered)
            for mission in missions
        )
    ):
        # A question about a task is not a background mission status request.
        return None
    notifications = store.list_notifications(
        conversation_id=conversation_id, limit=20
    )
    completed_named = any(
        _named_in_text(
            item.get("mission_id"), item.get("title"), lowered
        )
        for item in notifications
    )
    matches = [
        mission
        for mission in missions
        if _named_in_text(mission.mission_id, mission.goal, lowered)
    ]
    if len(matches) == 1:
        selected = matches[0]
    elif matches:
        labels = []
        for mission in matches[:MAX_RECENT_CANDIDATES]:
            labels.append(
                f"'{_clip(mission.goal, 60)}' ({mission.mission_id})"
            )
        question = (
            "I have more than one active job: "
            + ", ".join(labels[:4])
            + ". Which one do you mean?"
        )
        return {
            "reply": _clip(question, 600),
            "topic": "status",
            "clarification": True,
            "answered": False,
            "notification_id": "",
            "mission_id": "",
            "kind": "active",
        }
    elif completed_named:
        return None
    elif len(missions) == 1:
        selected = missions[0]
    else:
        labels = []
        for mission in missions[:MAX_RECENT_CANDIDATES]:
            labels.append(
                f"'{_clip(mission.goal, 60)}' ({mission.mission_id})"
            )
        question = (
            "I have more than one active job: "
            + ", ".join(labels[:4])
            + ". Which one do you mean?"
        )
        return {
            "reply": _clip(question, 600),
            "topic": "status",
            "clarification": True,
            "answered": False,
            "notification_id": "",
            "mission_id": "",
            "kind": "active",
        }
    reason = str(selected.blocked_reason or "").strip()
    if not reason and isinstance(selected.result, Mapping):
        reason = str(selected.result.get("reason") or "").strip()
    title = _clip(selected.goal, 120)
    reply = (
        f"Mission '{title}' ({selected.mission_id}) is {selected.state}."
    )
    if reason:
        reply += f" {_clip(reason, 220)}"
    if MissionState(selected.state) in {
        MissionState.AWAITING_USER_APPROVAL,
        MissionState.PAUSED,
    }:
        reply += " No new job was started."
    else:
        reply += (
            " No duplicate job was started. "
            "I'll let you know when it finishes."
        )
    return {
        "reply": reply[:MAX_REPLY_CHARS],
        "topic": "status",
        "clarification": False,
        "answered": True,
        "notification_id": "",
        "mission_id": selected.mission_id,
        "kind": "active",
    }


__all__ = [
    "MAX_NOTIFICATION_BODY",
    "TERMINAL_NOTIFICATION_STATES",
    "background_acknowledgement",
    "build_completion_packet",
    "ensure_terminal_notification",
    "message_id_for",
    "notification_body",
    "notification_id_for",
    "reconcile_notifications",
    "resolve_background_followup",
    "resolve_completion_followup",
]
