"""Conversation-scoped, read-only questions about canonical Work Items."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ultron.orchestrator.local_context import load_state, save_state
from ultron.orchestrator.models import Message, WorkItem
from ultron.orchestrator.proposals import parse_iso
from ultron.orchestrator.store import OrchestratorStore
from ultron.prompt.time_context import resolve_timezone

FOCUS = "task_read_focus"
DISPLAY_LIMIT = 8
_ACTIVE = ("open", "in_progress", "blocked")
_NOUN = r"(?:tasks?|to-?dos?|work items?)"
_STATE = r"(?:open|active|blocked|in progress|completed|done|cancelled|canceled)"
_DAY = r"(?:today|tomorrow|yesterday)"
_LIST = re.compile(
    rf"(?:(?:how many|what(?:'s| is)?|which|list|show(?: me)?|give me a list of|"
    rf"any|do i have(?: any)?|are there any)"
    rf" )?(?:(?:all|are) )?(?:(?:the|my) )?(?:(?P<state>{_STATE}) )?{_NOUN}"
    rf"(?: (?:do i have|i have|are there|are on my list))?"
    rf"(?: (?:are |were |have i |did i )?(?P<after>{_STATE}|cancel|complete))?"
    rf"(?: (?:are )?(?P<due>due|scheduled)(?: for)?)?"
    rf"(?: (?:for |on )?(?P<day>{_DAY}))?"
)
_DUE = re.compile(
    rf"(?:what(?:'s| is)(?: on my (?:list|task list|to-do list)| due)|"
    rf"what do i have(?: due)?|do i have anything due) (?:for )?(?P<day>{_DAY})"
)
_DETAIL = re.compile(
    r"(?:what (?:task|work item) is (?:it|that)|(?:which|what) one(?: is it)?|"
    r"(?:can i (?:ask(?: for)?|have|get)|(?:give|show|tell) me|what are) "
    r"(?:(?:the|some|more|its|task) )?details|(?:the |more )?details|"
    r"tell me more(?: about (?:it|that task))?|when is it due)"
)
_NAMED = re.compile(
    r"(?:(?:what (?:are|were) |show(?: me)? |give me )?(?:the )?details "
    r"(?:of|on|for|about)|"
    r"tell me about|when (?:is|was)|what(?:'s| is| was) the status of) (.+?)"
)
_ORDINALS = (
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
)
_POSITION = re.compile(r"(?:the )?(" + "|".join(_ORDINALS) + r"|[1-8])(?: one| task)?")
_STATE_NAME = {
    "complete": "done",
    "cancel": "cancelled",
    "completed": "done",
    "canceled": "cancelled",
    "in progress": "in_progress",
}


@dataclass(frozen=True)
class Read:
    kind: str
    day: str = ""
    state: str = ""
    name: str = ""
    dated: bool = False


def parse_read(text: str) -> Read | None:
    text = " ".join(text.casefold().replace("’", "'").split()).strip(" .!?")
    text = re.sub(r"^(?:please |can you |could you |would you )+", "", text)
    text = text.removesuffix(" please")
    text = re.sub(rf"\b({_DAY})'s ({_NOUN})$", r"\2 for \1", text)
    match = _LIST.fullmatch(text)
    if match:
        state = match["state"] or match["after"] or ""
        return Read(
            "count" if text.startswith("how many") else "list",
            match["day"] or "",
            state,
            dated=bool(match["due"]),
        )
    match = _DUE.fullmatch(text)
    if match:
        return Read("list", match["day"])
    if _DETAIL.fullmatch(text):
        return Read("followup")
    if _POSITION.fullmatch(text) and not text.isdigit():
        return Read("selection", name=text)
    match = _NAMED.fullmatch(text)
    if match and not re.search(
        r"[,;!?]|\bthen\b|\band (?:please |also )?"
        r"(?:create|cancel|move|delete|update|send|set|mark|add|do|run|change)\b",
        text,
    ):
        name = match[1].removesuffix(" due").strip(' "“”')
        if _POSITION.fullmatch(name):
            return Read("selection", name=name)
        if name in ("it", "that", "this", "that one"):
            return Read("followup")
        if re.search(rf"\b{_NOUN}$|^work-[\w-]+$", name) or re.match(
            rf"^(?:(?:the|my|that|this) {_NOUN} |{_NOUN} (?:named|called) )", name
        ):
            name = re.sub(r"^(?:the|my|that|this) ", "", name)
            name = re.sub(rf"(?:^| ){_NOUN}$", "", name)
            name = re.sub(rf"^{_NOUN} (?:called |named )?", "", name).strip(' "“”')
            return (
                Read("named", name=name.strip()) if name.strip() else Read("followup")
            )
        if "details " in text:
            return Read("title", name=name)
    return None


def request_zone() -> str:
    name, _ = resolve_timezone(os.getenv("ULTRON_LOCAL_TIMEZONE", ""))
    return name or ""


def _due(item: WorkItem, zone: ZoneInfo | None) -> str:
    dt = parse_iso(item.due_at)
    if dt is None:
        return ""
    dt = dt.astimezone(zone)
    return f"{dt:%B} {dt.day} at {dt:%I:%M %p %Z}".replace(" at 0", " at ")


def _details(item: WorkItem, zone: ZoneInfo | None) -> str:
    state = item.state.replace("_", " ")
    verb = "was" if state in {"done", "cancelled"} else "is"
    lines = [f"“{item.title}” {verb} {state}."]
    due = _due(item, zone)
    lines.append(f"It {verb} due {due}." if due else "No deadline was recorded.")
    lines.append(item.description or "No notes were saved.")
    if item.acceptance_criteria:
        lines.append("Acceptance criteria: " + "; ".join(item.acceptance_criteria))
    return " ".join(lines)


def _selection(text: str, items: list[WorkItem]) -> list[WorkItem]:
    name = text.casefold().strip(" .!?")
    ordinal = _POSITION.fullmatch(name)
    if ordinal:
        choices = dict(zip(_ORDINALS, items))
        choices.update({str(i): item for i, item in enumerate(items, 1)})
        if ordinal[1] in choices:
            return [choices[ordinal[1]]]
    return [i for i in items if name in (i.title.casefold(), i.work_item_id.casefold())]


def _list_result(store, message, read, zone):
    state = _STATE_NAME.get(read.state, read.state)
    states = (state,) if state and state != "active" else _ACTIVE
    today = datetime.fromtimestamp(message.created_at, zone).date()
    day = today + timedelta(days={"tomorrow": 1, "yesterday": -1}.get(read.day, 0))
    label = f" due {read.day}" if read.day else ""
    if read.dated and not read.day:
        label = " with a deadline"
    shown = []
    count = 0
    for item in store.iter_conversation_work_items(message.conversation_id, states):
        if read.dated or read.day:
            due = parse_iso(item.due_at)
            if due is None or (read.day and due.astimezone(zone).date() != day):
                continue
        count += 1
        if len(shown) < DISPLAY_LIMIT:
            shown.append(item)
    noun = "task" if count == 1 else "tasks"
    adjective = {"cancel": "cancelled", "complete": "completed"}.get(
        read.state, read.state
    )
    adjective = f"{adjective} " if adjective else ""
    lines = [f"You have {count or 'no'} {adjective}{noun}{label}."]
    if read.kind == "list":
        for item in shown:
            due_label = _due(item, zone)
            lines.append(item.title + (f" — due {due_label}" if due_label else ""))
        if count > len(shown):
            lines.append(f"Showing the first {len(shown)} of {count}.")
    return "\n".join(lines), shown, f"{adjective}task{label}"


def _named_items(store, cid, name, *, exact_only):
    words = set(re.findall(r"\w+", name))
    exact, partial = [], []
    for item in store.iter_conversation_work_items(cid):
        if name == item.work_item_id.casefold():
            return [item]
        title = item.title.casefold()
        if name == title and len(exact) < DISPLAY_LIMIT:
            exact.append(item)
        elif not exact_only and len(partial) < DISPLAY_LIMIT:
            state_words = set(item.state.split("_"))
            if item.state == "done":
                state_words.add("completed")
            title_words = set(re.findall(r"\w+", title))
            if words & title_words and words <= title_words | state_words:
                partial.append(item)
    return exact or partial


def _choices(items, zone):
    titles = [i.title.casefold() for i in items]
    choices = ["Which task do you mean?"]
    for n, item in enumerate(items, 1):
        detail = ""
        if titles.count(item.title.casefold()) > 1:
            detail = f" ({_due(item, zone) or 'no deadline'}, {item.work_item_id})"
        choices.append(f"{n}. {item.title}{detail}")
    return "\n".join(choices)


def answer_task_read(
    store: OrchestratorStore, message: Message, zone_name: str
) -> str | None:
    """Called in the same transaction that records the assistant reply."""
    cid = message.conversation_id
    read = parse_read(message.content)
    focus = store.get_preference(cid, FOCUS, {})
    if not read and not focus.get("choosing"):
        return None
    local = load_state(store, cid)
    if local.pending_clarification:
        return None
    zone = ZoneInfo(zone_name) if zone_name else None
    subject = "task in that result"
    query = message.content
    query_date = datetime.fromtimestamp(message.created_at, zone).date().isoformat()
    choosing = False
    if read and read.kind in ("list", "count"):
        reply, shown, subject = _list_result(store, message, read, zone)
    else:
        if read and read.kind in ("named", "title"):
            shown = _named_items(store, cid, read.name, exact_only=read.kind == "title")
            if read.kind == "title" and not shown:
                return None
        else:
            previous = store.previous_assistant_turn(message)
            if not previous:
                return None
            if previous.reply_to == focus.get("message_id"):
                ids = focus["ids"]
                subject = focus["subject"]
                query = focus["query"]
                if focus.get("date") != query_date:
                    subject = "task in that earlier result"
            elif previous.task_ids and not previous.mission_ids and read:
                ids = previous.task_ids
            else:
                return None
            shown = []
            for item_id in ids:
                item = store.get_work_item(item_id)
                if item and item.conversation_id == cid:
                    shown.append(item)
            if not read or read.kind == "selection":
                shown = _selection(read.name if read else message.content, shown)
                if not shown:
                    return None
        if len(shown) == 1:
            reply = _details(shown[0], zone)
        elif shown:
            choosing = True
            reply = _choices(shown, zone)
        elif read and read.kind == "named":
            reply = (
                f"I couldn't find a task matching “{read.name}” in this conversation."
            )
        else:
            article = (
                "an"
                if subject.startswith(("open ", "active ", "in progress "))
                else "a"
            )
            reply = f"There isn’t {article} {subject}."

    ids = [item.work_item_id for item in shown]
    store.set_preference(
        cid,
        FOCUS,
        {
            "message_id": message.message_id,
            "query": query,
            "date": query_date,
            "ids": ids,
            "subject": subject,
            "choosing": choosing,
        },
    )
    # Keep pronouns on the validated mutation path aligned with a unique read.
    local.active_entity = {"type": "work_item", "id": ids[0]} if len(ids) == 1 else None
    save_state(store, cid, local)
    return reply
