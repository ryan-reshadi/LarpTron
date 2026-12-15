"""Tool permission policy for the local-first Ultron assistant.

The assistant ships *restricted*: a small set of local, low-risk tools is on,
everything that reads personal data or reaches the network is off until the
user asks for it. This is a hard gate: a disabled tool is removed from the
model's tool list AND refused if the model names it anyway.

Levels (``ULTRON_PRIVACY``):

``strict`` (default)
    Local chat, local memory, reminders, media/volume/brightness, lock, and
    read-only system status. No network, no personal data, no automation.
``standard``
    ``strict`` plus weather, web search, Google Calendar and app usage.
``open``
    Every tool the upstream project ships (email, files, browser, desktop
    automation, clipboard, screen capture, power, bug bounty).

Fine-grained control, applied on top of the level:

``ULTRON_TOOLS_ALLOWED=email,files,screen``
    Add tool groups.
``ULTRON_TOOLS_DENIED=web``
    Remove tool groups.

``ULTRON_TOOL_POLICY=open`` is accepted as a synonym for ``open``.
"""

from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)

# Tool name -> group. Keep this in step with the modules that define the tools
# (server/assistant_tools.py, pc_control.py, browser_control.py,
# desktop_control.py, bugbounty.py and the brain's own TOOLS list).
GROUP_TOOLS: dict[str, set[str]] = {
    "memory": {"remember", "forget", "recall"},
    "reminders": {"set_reminder", "list_reminders", "cancel_reminder"},
    "local_device": {"media_control", "set_brightness", "lock_pc"},
    "system": {"system_status"},
    "weather": {"get_weather"},
    "web": {"web_search"},
    "calendar": {"calendar_events", "add_calendar_event"},
    "app_usage": {"app_usage"},
    "email": {"check_email", "draft_email", "morning_brief"},
    "files": {"find_files", "open_file", "move_file", "create_file"},
    "clipboard": {"read_clipboard"},
    "screen": {"read_screen"},
    "power": {"power"},
    "pc": {
        "open_app",
        "open_website",
        "close_app",
        "clean_temp_files",
        "startup_apps",
        "set_startup_app",
    },
    "desktop": {"desktop_elements", "desktop_click", "desktop_type", "desktop_keys"},
    "browser": {
        "browser_open",
        "browser_read",
        "browser_click",
        "browser_type",
        "browser_key",
        "browser_devtools",
    },
    "bugbounty": {
        "bugbounty_scope",
        "bugbounty_recon",
        "bugbounty_findings",
        "bugbounty_report",
    },
    # Delegation to external coding workers. Deliberately absent from every
    # privacy level: only an explicit ULTRON_TOOLS_ALLOWED=workers turns it on.
    # A model cannot flip this setting for itself. The registered providers are
    # the fake worker and the plan-driven local protocol worker; no reasoning
    # provider is enabled.
    "workers": {
        "delegate_coding_task",
        "get_agent_status",
        "get_agent_result",
        "cancel_agent_task",
    },
}

TOOL_GROUP: dict[str, str] = {
    tool: group for group, tools in GROUP_TOOLS.items() for tool in tools
}

_LEVELS: dict[str, set[str]] = {
    "strict": {"memory", "reminders", "local_device", "system"},
    "standard": {
        "memory",
        "reminders",
        "local_device",
        "system",
        "weather",
        "web",
        "calendar",
        "app_usage",
    },
    # ``workers`` is intentionally excluded even here: delegation needs its own
    # explicit opt-in (ULTRON_TOOLS_ALLOWED=workers), never a broad privacy
    # level and never a decision the model can make for itself.
    "open": set(GROUP_TOOLS) - {"workers"},
}

# Groups whose tools make an outbound request from this PC.
NETWORK_GROUPS = {"weather", "web", "calendar", "email"}


def _csv(name: str) -> set[str]:
    raw = os.environ.get(name, "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def level() -> str:
    """Return the active privacy level (``strict``, ``standard`` or ``open``)."""
    if os.environ.get("ULTRON_TOOL_POLICY", "").strip().lower() == "open":
        return "open"
    raw = os.environ.get("ULTRON_PRIVACY", "strict").strip().lower()
    return raw if raw in _LEVELS else "strict"


def allowed_groups() -> set[str]:
    """Groups that are enabled right now."""
    groups = set(_LEVELS[level()])
    groups |= _csv("ULTRON_TOOLS_ALLOWED") & set(GROUP_TOOLS)
    groups -= _csv("ULTRON_TOOLS_DENIED")
    return groups


def allowed(tool: str) -> bool:
    """True if ``tool`` may be offered to the model and executed.

    Unknown names stay allowed so the normal "Unknown tool" answer is shown
    instead of a misleading policy message.
    """
    group = TOOL_GROUP.get(tool)
    if group is None:
        return True
    return group in allowed_groups()


def filter_tools(tools: list[dict]) -> list[dict]:
    """Return only the tool schemas the policy allows."""
    return [t for t in tools if allowed(t.get("function", {}).get("name", ""))]


def network_allowed() -> bool:
    """True if any tool that reaches the network is enabled."""
    return bool(allowed_groups() & NETWORK_GROUPS)


def disabled_message(tool: str) -> str:
    group = TOOL_GROUP.get(tool, "this feature")
    return (
        f"The tool {tool} is turned off in this restricted installation "
        f"(tool group: {group}). Tell the user it is disabled, and that they can "
        f"enable it with ULTRON_TOOLS_ALLOWED={group} before starting Ultron."
    )


def group_hint(group: str) -> str:
    """Short, user-facing line explaining how to switch a disabled group on."""
    return (
        f"(The {group} tools are switched off in this installation. To enable them, "
        f"start Ultron with ULTRON_TOOLS_ALLOWED={group}.)"
    )


def user_hint(tool: str) -> str:
    group = TOOL_GROUP.get(tool)
    return group_hint(group) if group else ""


# Words that name a capability the user asked for. Only used to attach the
# enable hint to a refusal, never to execute anything.
_GROUP_WORDS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"\b(e-?mail|inbox|gmail|mailbox)\b", re.I),
    "files": re.compile(r"\b(files?|folders?|downloads?|documents?)\b", re.I),
    "clipboard": re.compile(r"\b(clipboard|copied|paste)\b", re.I),
    "screen": re.compile(r"\b(screen|monitor|display)\b", re.I),
    "browser": re.compile(r"\b(browser|web ?page|webpage|tabs?)\b", re.I),
    "desktop": re.compile(r"\b(mouse|keyboard|click|type into)\b", re.I),
    "weather": re.compile(r"\b(weather|forecast|temperature)\b", re.I),
    "web": re.compile(r"\b(search the web|web search|google|look up)\b", re.I),
    "calendar": re.compile(r"\b(calendar|meetings?)\b", re.I),
    "bugbounty": re.compile(r"\b(bug bounty)\b", re.I),
    "workers": re.compile(r"\b(delegate|coding (task|worker)|agent task)\b", re.I),
    "power": re.compile(r"\b(shut ?down|restart|reboot|sleep)\b", re.I),
    "app_usage": re.compile(r"\b(app usage|which apps|what apps)\b", re.I),
}

_REFUSAL = re.compile(
    r"\b(disabled|not (available|enabled|allowed|supported)|"
    r"don'?t have access|do not have access|can'?t|cannot|unable to)\b",
    re.I,
)


def refusal_hint(messages: list[dict], answer: str) -> str:
    """Enable hint for a refusal about a disabled capability, else ``""``.

    The model paraphrases and sometimes drops the hint, so the server attaches
    it when the user asked for a group that is off and the answer refuses.
    """
    if not _REFUSAL.search(answer or ""):
        return ""
    last = ""
    for message in reversed(messages or []):
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, str):
            last = content
            break
    groups = allowed_groups()
    for group, pattern in _GROUP_WORDS.items():
        if group not in groups and pattern.search(last):
            return group_hint(group)
    return ""


def guard_note() -> str:
    """A short addition to the system prompt describing what is switched off."""
    off = sorted(set(GROUP_TOOLS) - allowed_groups())
    if not off:
        return ""
    return (
        " This installation runs with restricted tools. These are switched off: "
        + ", ".join(off)
        + ". Do not claim you can use them. If the user asks for one, say it is "
        "disabled in this installation and that it can be enabled with the "
        "ULTRON_TOOLS_ALLOWED setting."
    )


def status() -> dict:
    """Machine-readable view for the /v1/ultron/status endpoint and the setup guide."""
    from ultron.server.ultron_provider import (
        cloud_reachable,
        local_model,
        local_url,
        provider,
    )

    groups = allowed_groups()
    mode = provider()
    return {
        "provider": mode,
        # None in local mode: the gateway is never contacted (not even probed).
        "cloud_reachable": None if mode == "local" else cloud_reachable(),
        "local_url": local_url(),
        "local_model": local_model(),
        "privacy_level": level(),
        "tool_groups_allowed": sorted(groups),
        "tool_groups_disabled": sorted(set(GROUP_TOOLS) - groups),
        "network_tools_allowed": network_allowed(),
    }
