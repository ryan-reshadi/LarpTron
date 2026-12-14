"""A minimal environment for project check commands.

A check is a human-configured command, not a trusted program: project code can
run from it (a test file, a build script). It must not inherit the server's
environment, because that environment can hold API keys, tokens and model
credentials. This module builds the small environment a check actually needs:

* system essentials for the platform (a binary search path, a temporary
  directory, a home directory where the platform defines one),
* every ``ULTRON_*`` variable, so a check can see the project scope it was
  configured for,
* names the operator explicitly passes through with
  ``ULTRON_CHECK_ENV_PASSTHROUGH``.

A name that looks like a secret is never copied, not even through an explicit
passthrough. A check that needs a credential must read it from a file or an
agent, not from this environment.
"""

from __future__ import annotations

import os
import re
from typing import Iterable, Mapping

# Enough for a language runtime and a version-control client to start. Nothing
# about the caller, the model provider or the server's configuration.
WINDOWS_ESSENTIALS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "HOMEDRIVE",
    "HOMEPATH",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)

POSIX_ESSENTIALS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "SHELL",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TZ",
    "TERM",
)

# Whole name segments, not substrings: ``PATH`` is not a secret, and
# ``ULTRON_PAID_INFERENCE_AUTHORIZED`` is not one either.
SECRET_TOKENS: frozenset[str] = frozenset(
    {
        "KEY",
        "APIKEY",
        "TOKEN",
        "SECRET",
        "SECRETS",
        "PASSWORD",
        "PASSWD",
        "CREDENTIAL",
        "CREDENTIALS",
    }
)

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOKEN = re.compile(r"[A-Za-z0-9]+")
_ULTRON_PREFIX = "ULTRON_"


def looks_secret(name: str) -> bool:
    """True when a variable name contains a segment such as KEY or TOKEN."""
    tokens = {token.upper() for token in _TOKEN.findall(str(name or ""))}
    return bool(tokens & SECRET_TOKENS)


def essential_names(platform: str | None = None) -> tuple[str, ...]:
    return WINDOWS_ESSENTIALS if (platform or os.name) == "nt" else POSIX_ESSENTIALS


def build_check_environment(
    parent: Mapping[str, str] | None = None,
    *,
    passthrough: Iterable[str] = (),
    platform: str | None = None,
) -> dict[str, str]:
    """Return the allowlisted environment for one check command.

    ``parent`` is the server environment to read from. It is never copied as a
    whole. Names are case-sensitive on POSIX and matched exactly; Windows
    environment names are case-insensitive, so an existing entry wins.
    """
    source = dict(os.environ if parent is None else parent)
    windows = (platform or os.name) == "nt"
    # Windows variable names are case-insensitive; a mapping may spell PATH as
    # "Path". Match without case there, exactly elsewhere.
    lookup: dict[str, tuple[str, str]] = (
        {name.lower(): (name, value) for name, value in source.items()}
        if windows
        else {name: (name, value) for name, value in source.items()}
    )
    wanted: list[str] = list(essential_names(platform))
    wanted.extend(name for name in source if name.upper().startswith(_ULTRON_PREFIX))
    wanted.extend(str(name) for name in passthrough)

    environment: dict[str, str] = {}
    seen: set[str] = set()
    for name in wanted:
        cleaned = str(name or "").strip()
        if not cleaned or not _NAME.match(cleaned):
            continue
        key = cleaned.lower() if windows else cleaned
        if key in seen:
            continue
        found = lookup.get(key)
        if found is None:
            continue
        actual, value = found
        seen.add(key)
        if looks_secret(actual):
            # Never copy a credential, even when a caller asked for it.
            continue
        environment[actual] = value
    return environment


__all__ = [
    "POSIX_ESSENTIALS",
    "SECRET_TOKENS",
    "WINDOWS_ESSENTIALS",
    "build_check_environment",
    "essential_names",
    "looks_secret",
]
