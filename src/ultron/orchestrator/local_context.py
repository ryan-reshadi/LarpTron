"""Compact, bounded context for the local text-interpretation layer.

Only Work Items, a small bounded set of recent entities, any pending
clarification, recent conversation turns, bounded recent completion packets,
runtime date/time and the latest utterance are sent to the local model. The
full conversation transcript and unrelated records are never included.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from ultron.orchestrator.models import TASK_TERMINAL

STATE_KEY = "local_interpretation_state"
MAX_DESCRIPTION_CHARS = 500
MAX_TEXT_FIELD_CHARS = 300
DEFAULT_MAX_RECENT = 5
DEFAULT_MAX_RELEVANT = 10
DEFAULT_MAX_RECENT_MESSAGES = 6
DEFAULT_MAX_RECENT_COMPLETIONS = 2
MAX_CONTEXT_CHARS = 12000
MAX_RECENT_MESSAGES_CHARS = 2400
MAX_RECENT_COMPLETIONS_CHARS = 2400


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


_REFERENCE_WORDS = (
    "that work item",
    "the work item",
    "this work item",
    "that item",
    "the item",
    "this item",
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
    return {"type": "work_item", "id": entity_id}


def _normalise_ref(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    kind = str(value.get("type") or value.get("kind") or "").strip().lower()
    entity_id = str(value.get("id") or "").strip()
    if kind not in {"work_item", "item", "task", "mission"} or not entity_id:
        return None
    # Legacy task/mission references resolve through their Work Item below.
    return _ref("work_item", entity_id)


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


def _find_work_item(store: Any, entity_id: str) -> Any | None:
    item = store.get_work_item(entity_id)
    if item is not None:
        return item
    run = store.get_mission(entity_id)
    if run is not None and getattr(run, "work_item_id", ""):
        return store.get_work_item(run.work_item_id)
    legacy_task = store.get_task(entity_id)
    if legacy_task is not None and not getattr(legacy_task, "mission_id", ""):
        return store.get_work_item(legacy_task.task_id)
    return None


_COMPACT_STOP_WORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "to",
        "from",
        "of",
        "for",
        "and",
        "or",
        "it",
        "this",
        "that",
        "task",
        "work",
        "item",
        "please",
        "can",
        "you",
        "my",
        "me",
        "remove",
        "cancel",
        "update",
        "create",
        "make",
        "separate",
        "finish",
        "high",
        "priority",
        "deadline",
        "thanks",
        "that's",
        "all",
        "now",
        "with",
        "on",
        "in",
    }
)


def _compact_entity_payload(item: Any) -> dict[str, Any]:
    return {
        "work_item_id": item.work_item_id,
        "title": item.title[:MAX_TEXT_FIELD_CHARS],
        "priority": item.priority,
        "version": item.version,
    }


def _compact_mentioned_items(
    utterance_lower: str, items: Iterable[Any]
) -> list[Any]:
    words = {
        word
        for word in re.findall(r"[a-z0-9]+", utterance_lower)
        if len(word) >= 3 and word not in _COMPACT_STOP_WORDS
    }
    if not words:
        return []
    matches: list[Any] = []
    for item in reversed(list(items)):
        title_words = {
            word
            for word in re.findall(
                r"[a-z0-9]+", str(getattr(item, "title", "") or "").lower()
            )
            if len(word) >= 3 and word not in _COMPACT_STOP_WORDS
        }
        if words & title_words:
            matches.append(item)
    return matches


def _compact_is_create_request(utterance_lower: str) -> bool:
    text = utterance_lower.strip()
    if text.startswith("please "):
        text = text[7:]
    return text.startswith(
        (
            "create ",
            "add a task",
            "add task",
            "new task",
            "remind ",
            "make a task",
            "make me a task",
        )
    )


def _entity_payload(store: Any, ref: Mapping[str, str]) -> dict[str, Any] | None:
    item = _find_work_item(store, str(ref.get("id") or ""))
    if item is None:
        return None
    payload: dict[str, Any] = {
        "type": "work_item",
        "work_item_id": item.work_item_id,
        "title": item.title[:MAX_TEXT_FIELD_CHARS],
        "runnable": bool(item.runnable),
        "state": item.state,
        "priority": item.priority,
        "version": item.version,
    }
    if item.description:
        payload["description"] = item.description[:MAX_DESCRIPTION_CHARS]
    if item.due_at:
        payload["due_at"] = item.due_at
    if item.timezone:
        payload["timezone"] = item.timezone
    if item.acceptance_criteria:
        payload["acceptance_criteria"] = [
            str(entry)[:200] for entry in item.acceptance_criteria[:10]
        ]
    if item.dependencies:
        payload["dependencies"] = list(item.dependencies[:20])
    if item.risk and item.risk != "low":
        payload["risk"] = item.risk
    if item.permissions:
        payload["permissions"] = list(item.permissions[:10])
    if item.project_path:
        payload["project_path"] = item.project_path[:500]
    if item.latest_run_id:
        payload["latest_run_id"] = item.latest_run_id
        run = store.get_mission(item.latest_run_id)
        if run is not None:
            payload["run_state"] = run.state
    return payload


def _entity_exists(store: Any, ref: Mapping[str, str]) -> bool:
    return _find_work_item(store, str(ref.get("id") or "")) is not None


def _mentions_entity(utterance_lower: str, item: Any) -> bool:
    entity_id = item.work_item_id.lower()
    if entity_id and entity_id in utterance_lower:
        return True
    title = item.title.strip().lower()
    return len(title) >= 3 and title in utterance_lower


def _has_reference_word(utterance_lower: str) -> bool:
    padded = f" {utterance_lower.strip()} "
    return any(word in padded for word in _REFERENCE_WORDS)


def _render_current_datetime(current: datetime, compact: bool) -> str:
    if compact:
        return current.strftime("%Y-%m-%d %H:%M")
    return current.isoformat(timespec="seconds")


def _runtime_clock(
    now: datetime | None, timezone_name: str
) -> tuple[datetime, str]:
    tz_name = (
        timezone_name or os.environ.get("ULTRON_LOCAL_TIMEZONE") or ""
    ).strip()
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
    recent_messages: list[dict[str, Any]] = field(default_factory=list)
    recent_completions: list[dict[str, Any]] = field(default_factory=list)
    compact: bool = False

    @property
    def relevant_refs(self) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entity in self.relevant_entities:
            entity_id = str(entity.get("work_item_id") or "")
            key = ("work_item", entity_id)
            if entity_id and key not in seen:
                seen.add(key)
                refs.append(_ref("work_item", entity_id))
        return refs

    def render_active(self) -> str:
        if not self.active_entity:
            return "none"
        return _compact_json(self.active_entity)

    def render_recent(self) -> str:
        if not self.recent_entities:
            return "" if self.compact else "none"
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
                        "type": "work_item",
                        "id": payload.get("work_item_id") or "",
                        "title": payload.get("title") or "",
                    }
                )
        rendered["candidate_entities"] = resolved
        return _compact_json(rendered)

    def render_relevant(self) -> str:
        if not self.relevant_entities:
            return "" if self.compact else "none"
        excluded = {
            str(item.get("work_item_id") or "")
            for item in (
                ([self.active_entity] if self.active_entity else [])
                + list(self.recent_entities)
            )
        }
        unique: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in self.relevant_entities:
            key = str(item.get("work_item_id") or "")
            if key in excluded or key in seen:
                continue
            seen.add(key)
            unique.append(item)
        if not unique:
            return "" if self.compact else "none"
        return "\n".join(_compact_json(item) for item in unique)

    def render_recent_messages(self) -> str:
        if not self.recent_messages:
            return "" if self.compact else "(none)"
        lines: list[str] = []
        total = 0
        for message in self.recent_messages[-DEFAULT_MAX_RECENT_MESSAGES:]:
            line = (
                f"[{message.get('seq', 0)}] {message.get('role', '')}"
                f" ({message.get('modality', 'typed')}): "
                f"{str(message.get('content') or '')[:700]}"
            )
            if total + len(line) > MAX_RECENT_MESSAGES_CHARS:
                break
            lines.append(line)
            total += len(line)
        return "\n".join(lines) or "(none)"

    def render_recent_completions(self) -> str:
        if not self.recent_completions:
            return "" if self.compact else "(none)"
        lines = [
            _compact_json(item) for item in self.recent_completions
        ]
        text = "\n".join(lines)
        if len(text) > MAX_RECENT_COMPLETIONS_CHARS:
            return text[:MAX_RECENT_COMPLETIONS_CHARS]
        return text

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
    entity_id = str(ref.get("id") or "")
    for entity in context.relevant_entities:
        if entity.get("work_item_id") == entity_id:
            return entity
    if context.active_entity and context.active_entity.get("work_item_id") == entity_id:
        return context.active_entity
    for entity in context.recent_entities:
        if entity.get("work_item_id") == entity_id:
            return entity
    return None


def _recent_messages_payload(
    store: Any, conversation_id: str, utterance: str
) -> list[dict[str, Any]]:
    try:
        messages = store.list_messages(conversation_id, limit=12)
    except Exception:  # noqa: BLE001 - context is best effort
        return []
    cleaned = [str(utterance or "").strip()]
    result: list[dict[str, Any]] = []
    for message in messages:
        content = str(message.content or "").strip()
        if message.role == "assistant" and message.modality == "system":
            # Completion notices are sent separately as bounded packets.
            continue
        if content in cleaned:
            # The current user message is rendered as USER_UTTERANCE.
            continue
        result.append(
            {
                "seq": int(message.seq),
                "role": message.role,
                "modality": message.modality,
                "content": content[:700],
            }
        )
    return result[-DEFAULT_MAX_RECENT_MESSAGES:]


def _recent_completions_payload(
    store: Any, conversation_id: str
) -> list[dict[str, Any]]:
    try:
        notifications = store.list_notifications(
            conversation_id=conversation_id, limit=DEFAULT_MAX_RECENT_COMPLETIONS
        )
    except Exception:  # noqa: BLE001 - context is best effort
        return []
    result: list[dict[str, Any]] = []
    for note in notifications:
        packet = note.get("data") if isinstance(note.get("data"), Mapping) else {}
        details = []
        for item in (packet.get("details") or [])[:6]:
            if not isinstance(item, Mapping):
                continue
            details.append(
                {
                    "title": str(item.get("title") or item.get("key") or "")[:80],
                    "content": str(item.get("content") or "")[:500],
                }
            )
        artifacts = []
        for item in (packet.get("artifacts") or [])[:8]:
            if not isinstance(item, Mapping):
                continue
            artifacts.append(
                {
                    "kind": str(item.get("kind") or "")[:32],
                    "value": str(
                        item.get("path") or item.get("id") or ""
                    )[:300],
                }
            )
        result.append(
            {
                "run_id": str(note.get("run_id") or note.get("mission_id") or ""),
                "work_item_id": str(note.get("work_item_id") or ""),
                "title": str(note.get("title") or "")[:200],
                "status": str(note.get("status") or ""),
                "summary": str(note.get("summary") or "")[:700],
                "details": details,
                "artifacts": artifacts,
            }
        )
    return result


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
    compact: bool = False,
) -> LocalInterpretationContext:
    """Build one deterministic, bounded context package for an utterance."""
    store.require_conversation(conversation_id)
    state = load_state(store, conversation_id)
    current, tz_name = _runtime_clock(now, timezone_name)
    utterance_lower = str(utterance or "").lower()
    max_recent = max(1, min(int(max_recent), 20))
    max_relevant = max(1, min(int(max_relevant), 20))

    items = store.list_work_items(conversation_id=conversation_id, limit=200)
    by_id = {item.work_item_id: item for item in items}

    if compact and not state.pending_clarification:
        mentioned = _compact_mentioned_items(utterance_lower, items)
        if len(mentioned) <= 1:
            if _compact_is_create_request(utterance_lower):
                active_payload = None
            else:
                chosen = mentioned[0] if mentioned else None
                if chosen is None and state.active_entity:
                    chosen = _find_work_item(
                        store, str(state.active_entity.get("id") or "")
                    )
                active_payload = (
                    _compact_entity_payload(chosen)
                    if chosen is not None and chosen.work_item_id in by_id
                    else None
                )
            return LocalInterpretationContext(
                conversation_id=conversation_id,
                current_datetime=_render_current_datetime(current, True),
                timezone=tz_name,
                active_entity=active_payload,
                recent_entities=[],
                pending_clarification=None,
                relevant_entities=[],
                user_utterance=str(utterance or ""),
                state=state,
                recent_messages=[],
                recent_completions=[],
                compact=True,
            )

    ordered_refs: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(ref: Mapping[str, str] | None) -> None:
        if ref is None:
            return
        item = _find_work_item(store, str(ref.get("id") or ""))
        if item is None:
            return
        key = item.work_item_id
        if key in seen or key not in by_id:
            return
        seen.add(key)
        ordered_refs.append(_ref("work_item", key))

    if state.active_entity:
        add(state.active_entity)
    for ref in state.recent_entities[-max_recent:]:
        add(ref)
    pending_refs = []
    if state.pending_clarification:
        pending_refs = _normalise_refs(
            state.pending_clarification.get("candidate_entities")
        )
        for ref in pending_refs:
            add(ref)
    for item in items:
        if _mentions_entity(utterance_lower, item):
            add(_ref("work_item", item.work_item_id))

    if not ordered_refs and _has_reference_word(utterance_lower):
        for item in items:
            if item.state not in {entry.value for entry in TASK_TERMINAL}:
                add(_ref("work_item", item.work_item_id))
                if len(ordered_refs) >= max_relevant:
                    break

    active_payload = (
        _entity_payload(store, state.active_entity) if state.active_entity else None
    )
    if active_payload is not None and active_payload.get("work_item_id") not in by_id:
        active_payload = None
    active_key = active_payload.get("work_item_id") if active_payload else None
    recent_payloads: list[dict[str, Any]] = []
    for ref in state.recent_entities[-max_recent:]:
        payload = _entity_payload(store, ref)
        if (
            payload is not None
            and payload.get("work_item_id") in by_id
            and payload.get("work_item_id") != active_key
        ):
            recent_payloads.append(payload)
    relevant_payloads: list[dict[str, Any]] = []
    used_chars = 0
    for ref in ordered_refs:
        if len(relevant_payloads) >= max_relevant:
            break
        item_id = str(ref.get("id") or "")
        payload = (
            active_payload
            if active_payload is not None
            and active_payload.get("work_item_id") == item_id
            else _entity_payload(store, ref)
        )
        if payload is None:
            continue
        size = len(_compact_json(payload))
        if relevant_payloads and used_chars + size > max_chars:
            break
        relevant_payloads.append(payload)
        used_chars += size

    context = LocalInterpretationContext(
        conversation_id=conversation_id,
        current_datetime=_render_current_datetime(current, bool(compact)),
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
        recent_messages=_recent_messages_payload(
            store, conversation_id, utterance
        ),
        recent_completions=_recent_completions_payload(store, conversation_id),
        compact=bool(compact),
    )
    return context


__all__ = [
    "DEFAULT_MAX_RECENT",
    "DEFAULT_MAX_RECENT_COMPLETIONS",
    "DEFAULT_MAX_RECENT_MESSAGES",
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
