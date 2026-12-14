"""Conversation context assembly and reference resolution.

The context handed to a remote model is bounded and explicit: recent verbatim
messages, the stored conversation summary, canonical task and mission records,
and any unresolved question. Canonical records always win over the summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from ultron.orchestrator.models import (
    MISSION_TERMINAL,
    TASK_TERMINAL,
    Conversation,
    Message,
    Mission,
    MissionState,
    Task,
    TaskState,
)

_MAX_SUMMARY = 4000


@dataclass
class ConversationContext:
    conversation: Conversation
    recent: list[Message] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    missions: list[Mission] = field(default_factory=list)
    signature: str = ""

    @property
    def active_tasks(self) -> list[Task]:
        return [
            task for task in self.tasks if TaskState(task.state) not in TASK_TERMINAL
        ]

    @property
    def active_missions(self) -> list[Mission]:
        return [
            mission
            for mission in self.missions
            if MissionState(mission.state) not in MISSION_TERMINAL
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation": self.conversation.to_dict(),
            "recent": [message.to_dict() for message in self.recent],
            "tasks": [task.to_dict() for task in self.tasks],
            "missions": [mission.to_dict() for mission in self.missions],
            "signature": self.signature,
        }

    def render(self, max_chars: int = 24000) -> str:
        """Compact, deterministic text form for the supervisor prompt."""
        lines: list[str] = []
        lines.append(f"Conversation {self.conversation.conversation_id}")
        if self.conversation.title:
            lines.append(f"Title: {self.conversation.title}")
        if self.conversation.project_path:
            lines.append(f"Project: {self.conversation.project_path}")
        if self.conversation.summary:
            lines.append("Summary: " + self.conversation.summary[:_MAX_SUMMARY])
        if self.tasks:
            lines.append("")
            lines.append("Tasks (canonical, newest state):")
            for task in self.tasks:
                parts = [
                    f"- {task.task_id}",
                    f"state={task.state}",
                    f"version={task.version}",
                    f"title={task.title!r}",
                ]
                if task.due_at:
                    parts.append(f"due_at={task.due_at}")
                if task.timezone:
                    parts.append(f"timezone={task.timezone}")
                if task.description:
                    parts.append(f"description={task.description[:300]!r}")
                if task.acceptance_criteria:
                    parts.append("criteria=" + "; ".join(task.acceptance_criteria[:5]))
                lines.append("  ".join(parts))
        if self.missions:
            lines.append("")
            lines.append("Missions (canonical):")
            for mission in self.missions:
                parts = [
                    f"- {mission.mission_id}",
                    f"state={mission.state}",
                    f"revision={mission.revision}",
                    f"goal={mission.goal[:300]!r}",
                ]
                if mission.workspace_id:
                    parts.append(f"workspace={mission.workspace_id}")
                lines.append("  ".join(parts))
        if self.recent:
            lines.append("")
            lines.append("Recent messages:")
            for message in self.recent:
                lines.append(
                    f"[{message.seq}] {message.role} ({message.modality}): "
                    f"{message.content[:1200]}"
                )
        text = "\n".join(lines)
        if len(text) > max_chars:
            # Keep the tail: the newest messages matter most, and the head is
            # the conversation header plus the summary.
            head = text[: max_chars // 4]
            tail = text[-(max_chars - len(head)) :]
            text = head + "\n[...context truncated...]\n" + tail
        return text

    def signature_of(self) -> str:
        """A cheap marker of the canonical records the context contains."""
        task_marks = ",".join(f"{task.task_id}@{task.version}" for task in self.tasks)
        mission_marks = ",".join(
            f"{mission.mission_id}@{mission.revision}" for mission in self.missions
        )
        return (
            f"conv={self.conversation.conversation_id}@{self.conversation.revision}"
            f"|tasks={task_marks}|missions={mission_marks}"
        )


def build_context(
    store: Any,
    conversation_id: str,
    *,
    recent: int = 8,
    max_tasks: int = 20,
    max_missions: int = 10,
    summary_chars: int = _MAX_SUMMARY,
) -> ConversationContext:
    conversation = store.require_conversation(conversation_id)
    messages = store.list_messages(conversation_id, limit=recent)
    tasks = store.list_tasks(conversation_id=conversation_id, limit=max_tasks)
    missions = store.list_missions(conversation_id=conversation_id, limit=max_missions)
    if summary_chars and conversation.summary:
        conversation.summary = conversation.summary[:summary_chars]
    context = ConversationContext(
        conversation=conversation, recent=messages, tasks=tasks, missions=missions
    )
    context.signature = context.signature_of()
    return context


def last_assistant_message(messages: Iterable[Message]) -> Message | None:
    for message in reversed(list(messages)):
        if message.role == "assistant" and message.content:
            return message
    return None


def resolve_reference(text: str, context: ConversationContext) -> dict[str, Any] | None:
    """Resolve a follow-up such as "that task" against canonical records.

    Returns ``{"kind": "task"|"mission", "id": ...}`` when exactly one target
    is plausible, ``{"kind": ..., "ambiguous": [...]}`` when several are, and
    ``None`` when no reference is present.
    """
    lowered = text.lower()
    task_words = ("that task", "the task", "this task", "that deadline", "the deadline")
    mission_words = ("that mission", "the mission", "this mission", "that job")
    if any(word in lowered for word in task_words):
        candidates = context.active_tasks
        if len(candidates) == 1:
            return {"kind": "task", "id": candidates[0].task_id}
        if len(candidates) > 1:
            recent_ids = {
                item for message in context.recent[-4:] for item in message.task_ids
            }
            narrowed = [task for task in candidates if task.task_id in recent_ids]
            if len(narrowed) == 1:
                return {"kind": "task", "id": narrowed[0].task_id}
            return {
                "kind": "task",
                "ambiguous": [
                    {"task_id": task.task_id, "title": task.title}
                    for task in candidates[:10]
                ],
            }
        return {"kind": "task", "ambiguous": []}
    if any(word in lowered for word in mission_words):
        candidates = context.active_missions
        if len(candidates) == 1:
            return {"kind": "mission", "id": candidates[0].mission_id}
        if len(candidates) > 1:
            return {
                "kind": "mission",
                "ambiguous": [
                    {"mission_id": item.mission_id, "goal": item.goal[:80]}
                    for item in candidates[:10]
                ],
            }
        return {"kind": "mission", "ambiguous": []}
    return None


def reference_candidates(context: ConversationContext) -> dict[str, Any]:
    return {
        "tasks": [
            {"task_id": task.task_id, "title": task.title, "version": task.version}
            for task in context.active_tasks
        ],
        "missions": [
            {"mission_id": item.mission_id, "goal": item.goal[:120]}
            for item in context.active_missions
        ],
    }


def summarise(
    previous: str, messages: Sequence[Message], limit: int = _MAX_SUMMARY
) -> str:
    """Deterministic summary fallback. Never the source of truth."""
    lines = [previous] if previous else []
    for message in messages:
        lines.append(f"{message.role}: {message.content[:400]}")
    text = "\n".join(line for line in lines if line)
    return text[-limit:]


__all__ = [
    "ConversationContext",
    "build_context",
    "last_assistant_message",
    "reference_candidates",
    "resolve_reference",
    "summarise",
]
