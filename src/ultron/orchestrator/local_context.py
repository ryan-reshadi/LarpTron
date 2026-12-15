"""Compact, bounded context for the local text-interpretation layer.

Only the active entity, a small bounded set of recent entities, any pending
clarification, entities explicitly referenced by the new utterance, runtime
date/time and the latest utterance are sent to the local model. The full
conversation transcript and unrelated records are never included.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from ultron.orchestrator.models import MISSION_TERMINAL, TASK_TERMINAL

STATE_KEY = "local_interpretation_state"
MAX_DESCRIPTION_CHARS = 500
MAX_TEXT_FIELD_CHARS = 300
DEFAULT_MAX_RECENT = 5
DEFAULT_MAX_RELEVANT = 10
MAX_CONTEXT_CHARS = 12000

def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


_REFERENCE_WORDS = (
    "that task",
    "the task",
    "this task",
    "that mission",
    "the mission",
    "this mission",
    "that deadline",
    "the deadline",
    "that one",
    " it ",
    " it,",
    " it.",
    " it?",
)


def _ref(kind: str, entity_id: str) -> dict[str, str]:
    return {"type": "task" if kind == "task" else "mission", "id": entity_id}


def _normalise_ref(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    kind = str(value.get("type") or value.get("kind") or "").strip().lower()
    entity_id = str(value.get("id") or "").strip()
    if kind not in {"task", "mission"} or not entity_id:
        return None
    return _ref(kind, entity_id)


def _normalise_refs(value: Any, limit: int = 50) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        ref = _normalise_ref(item)
        if ref is None:
            continue
        key = (ref["type"], ref["id"])
        if key in seen:
            continue
        seen.add(key)
        result.append(ref)
        if len(result) >= limit:
            break
    return result


@dataclass
class LocalConversationState:
    active_entity: dict[str, str] | None = None
    recent_entities: list[dict[str, str]] = field(default_factory=list)
    pending_clarification: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_entity": (
                dict(self.active_entity) if self.active_entity else None
            ),
            "recent_entities": [dict(item) for item in self.recent_entities],
            "pending_clarification": (
                dict(self.pending_clarification)
                if self.pending_clarification
                else None
            ),
        }

    @classmethod
    def from_mapping(cls, data: Any) -> "LocalConversationState":
        if not isinstance(data, Mapping):
            return cls()
        pending = data.get("pending_clarification")
        pending_dict = dict(pending) if isinstance(pending, Mapping) else None
        if pending_dict is not None:
            pending_dict["candidate_entities"] = _normalise_refs(
                pending_dict.get("candidate_entities")
            )
        return cls(
            active_entity=_normalise_ref(data.get("active_entity")),
            recent_entities=_normalise_refs(data.get("recent_entities")),
            pending_clarification=pending_dict,
        )


def load_state(store: Any, conversation_id: str) -> LocalConversationState:
    try:
        raw = store.get_preference(conversation_id, STATE_KEY, None)
    except Exception:  # noqa: BLE001 - state defaults to empty when unreadable
        raw = None
    return LocalConversationState.from_mapping(raw)


def save_state(
    store: Any, conversation_id: str, state: LocalConversationState
) -> None:
    store.set_preference(conversation_id, STATE_KEY, state.to_dict())


def record_applied(
    state: LocalConversationState,
    applied: Iterable[dict[str, str]],
    *,
    max_recent: int = DEFAULT_MAX_RECENT,
) -> LocalConversationState:
    refs = [ref for ref in (_normalise_ref(item) for item in applied) if ref]
    recent = [dict(item) for item in state.recent_entities]
    for ref in refs:
        recent = [
            item
            for item in recent
            if not (item["type"] == ref["type"] and item["id"] == ref["id"])
        ]
        recent.append(ref)
    active = refs[-1] if refs else state.active_entity
    state.active_entity = active
    state.recent_entities = recent[-max(1, max_recent) :]
    return state


def record_clarification(
    state: LocalConversationState,
    *,
    question: str,
    original_utterance: str,
    candidates: Iterable[dict[str, str]],
    message_id: str = "",
) -> LocalConversationState:
    state.pending_clarification = {
        "question": str(question)[:1000],
        "original_utterance": str(original_utterance)[:2000],
        "candidate_entities": _normalise_refs(list(candidates)),
        "message_id": str(message_id)[:120],
    }
    return state


def clear_pending(state: LocalConversationState) -> LocalConversationState:
    state.pending_clarification = None
    return state


def _payload_key(payload: Mapping[str, Any]) -> tuple[str, str]:
    kind = str(payload.get("type") or "task")
    entity_id = str(
        payload.get("task_id")
        if kind == "task"
        else payload.get("mission_id") or ""
    )
    return kind, entity_id


def _entity_payload(
    store: Any, ref: Mapping[str, str]
) -> dict[str, Any] | None:
    kind = ref.get("type")
    entity_id = str(ref.get("id") or "")
    if kind == "task":
        task = store.get_task(entity_id)
        if task is None:
            return None
        payload: dict[str, Any] = {
            "type": "task",
            "task_id": task.task_id,
            "title": task.title,
            "state": task.state,
            "priority": task.priority,
            "version": task.version,
        }
        if task.description:
            payload["description"] = task.description[:MAX_DESCRIPTION_CHARS]
        if task.due_at:
            payload["due_at"] = task.due_at
        if task.timezone:
            payload["timezone"] = task.timezone
        if task.acceptance_criteria:
            payload["acceptance_criteria"] = [
                str(item)[:MAX_TEXT_FIELD_CHARS][:200]
                for item in task.acceptance_criteria[:10]
            ]
        if task.dependencies:
            payload["dependencies"] = list(task.dependencies[:20])
        if task.risk and task.risk != "low":
            payload["risk"] = task.risk
        if task.permissions:
            payload["permissions"] = list(task.permissions[:10])
        if task.mission_id:
            payload["mission_id"] = task.mission_id
        return payload
    mission = store.get_mission(entity_id)
    if mission is None:
        return None
    payload = {
        "type": "mission",
        "mission_id": mission.mission_id,
        "goal": mission.goal[:MAX_TEXT_FIELD_CHARS],
        "state": mission.state,
        "priority": mission.priority,
        "version": mission.revision,
    }
    if mission.project_path:
        payload["project_path"] = mission.project_path[:500]
    if mission.acceptance_criteria:
        payload["acceptance_criteria"] = [
            str(item)[:200] for item in mission.acceptance_criteria[:10]
        ]
    if mission.plan:
        payload["plan"] = [
            str(step.get("title") or "")[:200]
            for step in mission.plan[:20]
            if isinstance(step, Mapping)
        ]
    return payload


def _entity_exists(store: Any, ref: Mapping[str, str]) -> bool:
    if ref.get("type") == "task":
        return store.get_task(str(ref.get("id") or "")) is not None
    return store.get_mission(str(ref.get("id") or "")) is not None


def _mentions_entity(utterance_lower: str, entity: Any, kind: str) -> bool:
    entity_id = (
        entity.task_id if kind == "task" else entity.mission_id
    ).lower()
    if entity_id and entity_id in utterance_lower:
        return True
    title = (entity.title if kind == "task" else entity.goal).strip().lower()
    return len(title) >= 3 and title in utterance_lower


def _has_reference_word(utterance_lower: str) -> bool:
    padded = f" {utterance_lower.strip()} "
    return any(word in padded for word in _REFERENCE_WORDS)


def _runtime_clock(
    now: datetime | None, timezone_name: str
) -> tuple[datetime, str]:
    tz_name = (timezone_name or os.environ.get("ULTRON_LOCAL_TIMEZONE") or "").strip()
    current = now or datetime.now().astimezone()
    if tz_name:
        try:
            zone = ZoneInfo(tz_name)
            if current.tzinfo is None:
                current = current.replace(tzinfo=zone)
            else:
                current = current.astimezone(zone)
        except Exception:  # noqa: BLE001 - fall back to the local clock zone
            pass
    if not tz_name:
        tz_name = str(current.tzname() or "UTC")
    return current, tz_name


@dataclass
class LocalInterpretationContext:
    conversation_id: str
    current_datetime: str
    timezone: str
    active_entity: dict[str, Any] | None
    recent_entities: list[dict[str, Any]]
    pending_clarification: dict[str, Any] | None
    relevant_entities: list[dict[str, Any]]
    user_utterance: str
    state: LocalConversationState

    @property
    def relevant_refs(self) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entity in self.relevant_entities:
            kind = str(entity.get("type") or "task")
            entity_id = str(
                entity.get("task_id")
                if kind == "task"
                else entity.get("mission_id") or ""
            )
            key = (kind, entity_id)
            if entity_id and key not in seen:
                seen.add(key)
                refs.append(_ref(kind, entity_id))
        return refs

    def render_active(self) -> str:
        if not self.active_entity:
            return "none"
        return _compact_json(self.active_entity)

    def render_recent(self) -> str:
        if not self.recent_entities:
            return "none"
        return "\n".join(_compact_json(item) for item in self.recent_entities)

    def render_pending(self) -> str:
        if not self.pending_clarification:
            return "none"
        rendered = dict(self.pending_clarification)
        resolved: list[dict[str, Any]] = []
        for ref in rendered.get("candidate_entities") or []:
            if not isinstance(ref, Mapping):
                continue
            payload = _entity_payload_for_ref(self, ref)
            if payload is not None:
                resolved.append(
                    {
                        "type": payload.get("type"),
                        "id": payload.get("task_id")
                        or payload.get("mission_id")
                        or "",
                        "title": payload.get("title")
                        or payload.get("goal")
                        or "",
                    }
                )
        rendered["candidate_entities"] = resolved
        return _compact_json(rendered)

    def render_relevant(self) -> str:
        if not self.relevant_entities:
            return "none"
        excluded = {
            _payload_key(item)
            for item in (
                ([self.active_entity] if self.active_entity else [])
                + list(self.recent_entities)
            )
        }
        unique: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in self.relevant_entities:
            key = _payload_key(item)
            if key in excluded or key in seen:
                continue
            seen.add(key)
            unique.append(item)
        if not unique:
            return "none"
        return "\n".join(_compact_json(item) for item in unique)

    def render_context_summary(self) -> str:
        return "\n".join(
            [
                repr(self.active_entity),
                repr(self.recent_entities),
                repr(self.pending_clarification),
                repr(self.relevant_entities),
            ]
        )


def _entity_payload_for_ref(
    context: LocalInterpretationContext, ref: Mapping[str, str]
) -> dict[str, Any] | None:
    kind = ref.get("type")
    entity_id = str(ref.get("id") or "")
    for entity in context.relevant_entities:
        if kind == "task" and entity.get("task_id") == entity_id:
            return entity
        if kind == "mission" and entity.get("mission_id") == entity_id:
            return entity
    return None


def build_local_context(
    store: Any,
    conversation_id: str,
    utterance: str,
    *,
    max_recent: int = DEFAULT_MAX_RECENT,
    max_relevant: int = DEFAULT_MAX_RELEVANT,
    now: datetime | None = None,
    timezone_name: str = "",
    max_chars: int = MAX_CONTEXT_CHARS,
) -> LocalInterpretationContext:
    """Build one deterministic, bounded context package for an utterance."""
    store.require_conversation(conversation_id)
    state = load_state(store, conversation_id)
    current, tz_name = _runtime_clock(now, timezone_name)
    utterance_lower = str(utterance or "").lower()
    max_recent = max(1, min(int(max_recent), 20))
    max_relevant = max(1, min(int(max_relevant), 20))

    ordered_refs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(ref: Mapping[str, str] | None) -> None:
        if ref is None:
            return
        key = (str(ref.get("type")), str(ref.get("id")))
        if key in seen:
            return
        if not _entity_exists(store, ref):
            return
        seen.add(key)
        ordered_refs.append(dict(ref))

    if state.active_entity:
        add(state.active_entity)
    for ref in state.recent_entities[-max_recent:]:
        add(ref)
    pending_refs: list[dict[str, str]] = []
    if state.pending_clarification:
        pending_refs = _normalise_refs(
            state.pending_clarification.get("candidate_entities")
        )
        for ref in pending_refs:
            add(ref)

    tasks = store.list_tasks(conversation_id=conversation_id, limit=200)
    missions = store.list_missions(conversation_id=conversation_id, limit=100)
    for task in tasks:
        if _mentions_entity(utterance_lower, task, "task"):
            add(_ref("task", task.task_id))
    for mission in missions:
        if _mentions_entity(utterance_lower, mission, "mission"):
            add(_ref("mission", mission.mission_id))

    if not ordered_refs and _has_reference_word(utterance_lower):
        for task in tasks:
            if task.state not in {item.value for item in TASK_TERMINAL}:
                add(_ref("task", task.task_id))
                if len(ordered_refs) >= max_relevant:
                    break
        for mission in missions:
            if len(ordered_refs) >= max_relevant:
                break
            if mission.state not in {item.value for item in MISSION_TERMINAL}:
                add(_ref("mission", mission.mission_id))

    active_payload = (
        _entity_payload(store, state.active_entity) if state.active_entity else None
    )
    active_key = _payload_key(active_payload) if active_payload else None
    recent_payloads: list[dict[str, Any]] = []
    for ref in state.recent_entities[-max_recent:]:
        payload = _entity_payload(store, ref)
        if payload is not None and _payload_key(payload) != active_key:
            recent_payloads.append(payload)
    relevant_payloads: list[dict[str, Any]] = []
    used_chars = 0
    for ref in ordered_refs:
        if len(relevant_payloads) >= max_relevant:
            break
        payload = active_payload if (
            active_payload is not None
            and ref.get("type") == "task"
            and active_payload.get("task_id") == ref.get("id")
        ) or (
            active_payload is not None
            and ref.get("type") == "mission"
            and active_payload.get("mission_id") == ref.get("id")
        ) else _entity_payload(store, ref)
        if payload is None:
            continue
        size = len(_compact_json(payload))
        if relevant_payloads and used_chars + size > max_chars:
            break
        relevant_payloads.append(payload)
        used_chars += size

    if active_payload is None:
        active_payload = None

    context = LocalInterpretationContext(
        conversation_id=conversation_id,
        current_datetime=current.isoformat(timespec="seconds"),
        timezone=tz_name,
        active_entity=active_payload,
        recent_entities=recent_payloads,
        pending_clarification=(
            dict(state.pending_clarification)
            if state.pending_clarification
            else None
        ),
        relevant_entities=relevant_payloads,
        user_utterance=str(utterance or ""),
        state=state,
    )
    return context


__all__ = [
    "DEFAULT_MAX_RECENT",
    "DEFAULT_MAX_RELEVANT",
    "LocalConversationState",
    "LocalInterpretationContext",
    "STATE_KEY",
    "build_local_context",
    "clear_pending",
    "load_state",
    "record_applied",
    "record_clarification",
    "save_state",
]
