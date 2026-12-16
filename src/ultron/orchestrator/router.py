"""Deterministic command router.

Simple control commands are handled locally, with no model call. The router
is deliberately literal: it recognises whole commands, not keywords, so a
sentence that merely contains "pause" is not mistaken for a command. Anything
it cannot resolve safely goes to the supervisor.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

LATEST = "__latest__"

STATUS = "status"
LIST_MISSIONS = "list_missions"
SHOW_MISSION = "show_mission"
LIST_TASKS = "list_tasks"
SHOW_QUEUE = "show_queue"
PAUSE_MISSION = "pause_mission"
RESUME_MISSION = "resume_mission"
CANCEL_MISSION = "cancel_mission"
REPEAT = "repeat"
MUTE = "mute"
UNMUTE = "unmute"
HELP = "help"

_ID = r"([A-Za-z0-9][A-Za-z0-9._:-]{1,199})"

_PATTERNS: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    (SHOW_QUEUE, re.compile(r"^(?:/queue|show (?:the )?queue)$"), False),
    (STATUS, re.compile(r"^(?:/status|status|show status)$"), False),
    (
        LIST_MISSIONS,
        re.compile(
            r"^(?:/missions|missions|list missions|show missions|"
            r"active missions)$"
        ),
        False,
    ),
    (
        LIST_TASKS,
        re.compile(r"^(?:/tasks|tasks|list tasks|show tasks|my tasks)$"),
        False,
    ),
    (REPEAT, re.compile(r"^(?:/repeat|repeat|say that again|repeat that)$"), False),
    (MUTE, re.compile(r"^(?:/mute|mute|mute speech|stop talking)$"), False),
    (UNMUTE, re.compile(r"^(?:/unmute|unmute|unmute speech|speak again)$"), False),
    (HELP, re.compile(r"^(?:/help|help|commands)$"), False),
    (
        SHOW_MISSION,
        re.compile(rf"^(?:/mission|show mission)\s+{_ID}$"),
        False,
    ),
    (
        PAUSE_MISSION,
        re.compile(rf"^(?:/pause|pause mission|pause)(?:\s+{_ID})?$"),
        True,
    ),
    (
        RESUME_MISSION,
        re.compile(rf"^(?:/resume|resume mission|resume)(?:\s+{_ID})?$"),
        True,
    ),
    (
        CANCEL_MISSION,
        re.compile(
            rf"^(?:/cancel|cancel mission|cancel)(?:\s+{_ID})?"
            r"(?:\s+(confirm(?:ed)?))?$"
        ),
        True,
    ),
)


@dataclass(frozen=True)
class Command:
    kind: str
    target: str = ""
    confirmed: bool = False
    raw: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "target": self.target,
            "confirmed": self.confirmed,
            "raw": self.raw,
        }

    @property
    def command_id(self) -> str:
        return f"{self.kind}:{self.target}:{int(self.confirmed)}"


def normalise(text: str) -> str:
    """Trim, collapse whitespace and drop a trailing full stop."""
    cleaned = " ".join(str(text or "").strip().split())
    return cleaned[:-1] if cleaned.endswith((".", "!", "?")) else cleaned


def parse_command(text: str) -> Command | None:
    """Return a Command for an exact control phrase, else ``None``."""
    cleaned = normalise(text)
    if not cleaned:
        return None
    lowered = cleaned.lower()
    for kind, pattern, wants_target in _PATTERNS:
        match = pattern.match(lowered)
        if not match:
            continue
        groups = [group for group in match.groups() if group]
        if kind in {PAUSE_MISSION, RESUME_MISSION}:
            target = groups[0] if groups else LATEST
            return Command(kind=kind, target=target, raw=cleaned)
        if kind is CANCEL_MISSION:
            target = groups[0] if groups and groups[0] != "confirm" else LATEST
            confirmed = any(group.startswith("confirm") for group in groups)
            return Command(kind=kind, target=target, confirmed=confirmed, raw=cleaned)
        if wants_target and kind is SHOW_MISSION:
            return Command(kind=kind, target=groups[0], raw=cleaned)
        if kind is SHOW_MISSION:
            return Command(kind=kind, target=groups[0], raw=cleaned)
        return Command(kind=kind, raw=cleaned)
    return None


def is_command(text: str) -> bool:
    return parse_command(text) is not None


__all__ = [
    "CANCEL_MISSION",
    "Command",
    "HELP",
    "LATEST",
    "LIST_MISSIONS",
    "LIST_TASKS",
    "MUTE",
    "PAUSE_MISSION",
    "REPEAT",
    "RESUME_MISSION",
    "SHOW_MISSION",
    "SHOW_QUEUE",
    "STATUS",
    "UNMUTE",
    "is_command",
    "normalise",
    "parse_command",
]
