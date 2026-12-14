"""Registered project allowlist for worker delegation.

A worker task may name a project only when that directory is registered
here. Registration is an explicit operator action (an environment variable,
the ``worker_projects.json`` file, or a direct ``register()`` call). Nothing a
model or an HTTP client sends can register itself.

This is a delegation guard, not OS-level isolation. A registered project is
still only as safe as the worker that runs in it.

Registered paths are stored as resolved absolute paths. Comparison uses
``os.path.normcase`` so Windows accepts different letter case and either
separator. A path is accepted when it is a registered root or is inside one.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Iterable, Mapping

from ultron.core.paths import get_config_dir
from ultron.workers.base import WorkerError

logger = logging.getLogger(__name__)

ENV_VAR = "ULTRON_WORKER_PROJECTS"
REGISTRY_FILENAME = "worker_projects.json"


class InvalidProjectPath(WorkerError):
    """The supplied project path is empty, relative or not a directory."""


class UnregisteredProject(WorkerError):
    """The project path is absolute but not on the registered allowlist."""


def _split_env(value: str) -> list[str]:
    parts: list[str] = []
    for chunk in value.replace(",", os.pathsep).split(os.pathsep):
        item = chunk.strip().strip('"')
        if item:
            parts.append(item)
    return parts


def normalise(path: str | os.PathLike[str]) -> str:
    """Return the resolved absolute path, without a trailing separator."""
    return str(Path(path).expanduser().resolve(strict=False))


def _comparable(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


class ProjectRegistry:
    """A default-deny allowlist of project roots for delegation."""

    def __init__(
        self,
        roots: Iterable[str] = (),
        *,
        config_path: str | Path | None = None,
    ) -> None:
        self._roots: set[str] = set()
        self._comparable_roots: set[str] = set()
        self._config_path = (
            Path(config_path)
            if config_path is not None
            else Path(get_config_dir()) / REGISTRY_FILENAME
        )
        for root in roots:
            self.register(root)

    # -- construction ---------------------------------------------------
    @classmethod
    def from_config(cls, *, config_path: str | Path | None = None) -> "ProjectRegistry":
        """Load the environment variable and the JSON registry file."""
        registry = cls(config_path=config_path)
        for item in _split_env(os.environ.get(ENV_VAR, "")):
            try:
                registry.register(item)
            except WorkerError:
                logger.warning("ignoring unregistered project entry %r", item)
        for item in registry._read_file():
            try:
                registry.register(item)
            except WorkerError:
                logger.warning("ignoring unregistered project entry %r", item)
        return registry

    def _read_file(self) -> list[str]:
        try:
            data = json.loads(self._config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            logger.warning("cannot read %s", self._config_path, exc_info=True)
            return []
        raw: Any = data.get("projects") if isinstance(data, Mapping) else data
        if not isinstance(raw, list):
            return []
        paths: list[str] = []
        for entry in raw:
            if isinstance(entry, str):
                paths.append(entry)
            elif isinstance(entry, Mapping) and isinstance(entry.get("path"), str):
                paths.append(entry["path"])
        return paths

    # -- operations -----------------------------------------------------
    def register(self, path: str | os.PathLike[str]) -> str:
        """Add a directory to the allowlist. Returns the resolved path."""
        text = str(path or "").strip()
        if not text:
            raise InvalidProjectPath("a project path cannot be empty")
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            raise InvalidProjectPath(
                f"project path {text!r} must be absolute"
            )
        resolved = normalise(candidate)
        if not Path(resolved).is_dir():
            raise InvalidProjectPath(
                f"project path {text!r} is not an existing directory"
            )
        self._roots.add(resolved)
        self._comparable_roots.add(_comparable(resolved))
        return resolved

    def roots(self) -> list[str]:
        return sorted(self._roots)

    def persist(self) -> Path:
        """Write the current allowlist to the registry file."""
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"projects": self.roots()}
        self._config_path.write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )
        return self._config_path

    def accept(self, path: str) -> str:
        """Validate an incoming project path and return the stored form.

        An empty path means "no project"; the fake worker needs none. Any
        other path must be absolute, exist, and be registered.
        """
        text = str(path or "").strip()
        if not text:
            return ""
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            raise InvalidProjectPath(
                f"project path {text!r} must be absolute"
            )
        resolved = normalise(candidate)
        if not Path(resolved).is_dir():
            raise InvalidProjectPath(
                f"project path {text!r} is not an existing directory"
            )
        target = _comparable(resolved)
        for root in self._comparable_roots:
            if target == root or target.startswith(root + os.sep):
                return resolved
        raise UnregisteredProject(
            f"project path {resolved!r} is not registered; register it with "
            f"{ENV_VAR} or {self._config_path}"
        )


__all__ = [
    "ENV_VAR",
    "InvalidProjectPath",
    "ProjectRegistry",
    "REGISTRY_FILENAME",
    "UnregisteredProject",
    "normalise",
]
