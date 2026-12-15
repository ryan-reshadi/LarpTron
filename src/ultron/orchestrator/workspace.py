"""Isolated workspaces, path policy and command policy.

An Implementer works in its own Git worktree on its own branch. The canonical
project is never edited by an agent. Paths are canonicalised before any check,
and a Git-less project is refused rather than copied.

The command guard is a second line of defence for project checks and agent
shell steps. It is deliberately conservative and easy to audit.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from ultron.orchestrator.models import OrchestratorError, PolicyViolation


class WorkspaceError(OrchestratorError):
    """A workspace cannot be created or trusted."""


class CommandRefused(PolicyViolation):
    """A command is too dangerous to run, whatever asked for it."""


# Commands that can destroy data, escalate privilege or publish. Refused even
# inside an isolated worktree: the worktree shares the machine.
_REFUSED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("privilege escalation", re.compile(r"(^|[;&|\s])(sudo|doas|pkexec|runas)\b")),
    (
        "recursive delete of a broad path",
        re.compile(
            r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)*"
            r"(--no-preserve-root|/|~|\$HOME|[A-Za-z]:[\\/])\s*$"
        ),
    ),
    ("format or partition", re.compile(r"\b(format|mkfs(\.[a-z0-9]+)?|diskpart)\b")),
    ("system shutdown", re.compile(r"\b(shutdown|reboot|halt|poweroff)\b")),
    (
        "privilege or ownership change",
        re.compile(r"\b(chmod|chown|chgrp)\s+(-R\s+)?[0-7]{3,4}\s+/(\s|$)"),
    ),
    (
        "remote shell pipe",
        re.compile(r"\b(curl|wget)\b[^|]*\|\s*(sh|bash|zsh|powershell)\b"),
    ),
    ("force push", re.compile(r"\bgit\s+push\b[^\n]*(--force|-f)\b")),
    (
        "history rewrite",
        re.compile(
            r"\bgit\s+(reset\s+--hard\s+origin|filter-branch|reflog\s+expire)\b"
        ),
    ),
    ("fork bomb", re.compile(r":\(\)\s*\{.*\}\s*;?\s*:")),
    ("credential path read", re.compile(r"(\.ssh/|\.aws/|\.gnupg/|cloud-keys\.env)")),
    (
        "recursive delete on windows root",
        re.compile(r"\b(rd|rmdir|del)\s+/s\b[^\n]*[A-Za-z]:\\\s*$"),
    ),
)


def validate_command(command: str, *, allowed_prefixes: Iterable[str] = ()) -> str:
    """Return the command when it is acceptable, else raise CommandRefused."""
    cleaned = str(command or "").strip()
    if not cleaned:
        raise CommandRefused("an empty command is not runnable")
    if len(cleaned) > 4000:
        raise CommandRefused("the command is longer than 4000 characters")
    lowered = cleaned.lower()
    for label, pattern in _REFUSED_PATTERNS:
        if pattern.search(lowered):
            raise CommandRefused(
                f"refused a command that looks like {label}: {cleaned[:200]}"
            )
    allowed = list(allowed_prefixes)
    # Exact match: a prefix test would let a configured check smuggle a second
    # command after it (for example ``pytest -q && curl ... | sh``).
    if allowed and cleaned not in allowed:
        raise CommandRefused(
            "the command is not one of the project's configured checks"
        )
    return cleaned


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_project_path(path: str, root: str = "") -> str:
    """Canonicalise a project path and check it against the allowed root."""
    if not path:
        raise WorkspaceError("a project path is required")
    target = Path(path).expanduser()
    try:
        resolved = target.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError(f"project path {path!r} does not exist") from exc
    if not resolved.is_dir():
        raise WorkspaceError(f"project path {path!r} is not a directory")
    if root:
        root_path = Path(root).expanduser().resolve()
        # Only a project inside the root is allowed. An earlier version also
        # accepted a directory that *contained* the root, which let a caller
        # widen the scope upward to the whole home directory.
        if not _is_inside(resolved, root_path):
            raise PolicyViolation(
                f"project path {resolved} is outside the allowed root {root_path}; "
                "set ULTRON_PROJECT_ROOT to widen it"
            )
    return str(resolved)


def default_project_path(project_root: str) -> str:
    """Return the configured default Git project, or an empty string.

    ``ULTRON_DEFAULT_PROJECT`` wins. Otherwise the allowed project root is
    used only when the root itself is a Git repository; a parent directory of
    several projects is never guessed.
    """
    explicit = os.environ.get("ULTRON_DEFAULT_PROJECT", "").strip()
    candidate = explicit or (project_root or "").strip()
    if not candidate:
        return ""
    try:
        resolved = validate_project_path(candidate, project_root)
    except (WorkspaceError, PolicyViolation):
        return ""
    return resolved if is_git_repository(resolved) else ""


def is_protected_path(path: str, protected: Iterable[str] = ()) -> bool:
    target = Path(path).expanduser()
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError):
        resolved = target.absolute()
    for entry in protected:
        guarded = Path(entry).expanduser()
        try:
            guarded_resolved = guarded.resolve()
        except (OSError, RuntimeError):
            guarded_resolved = guarded.absolute()
        if resolved == guarded_resolved or _is_inside(resolved, guarded_resolved):
            return True
    return False


def run_git(args: list[str], *, cwd: str, timeout: float = 120.0) -> str:
    """Run one git command without a shell. Returns stdout, else raises."""
    git = shutil.which("git")
    if not git:
        raise WorkspaceError("git is not on PATH")
    try:
        completed = subprocess.run(  # noqa: S603 - argv, no shell
            [git, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError(
            f"git {' '.join(args)} timed out after {timeout:.0f} s"
        ) from exc
    if completed.returncode != 0:
        raise WorkspaceError(
            f"git {' '.join(args)} failed ({completed.returncode}): "
            f"{completed.stderr.strip()[:600]}"
        )
    return completed.stdout.strip()


def git_head(project: str) -> str:
    return run_git(["rev-parse", "HEAD"], cwd=project)


def is_git_repository(project: str) -> bool:
    try:
        run_git(["rev-parse", "--is-inside-work-tree"], cwd=project)
        return True
    except WorkspaceError:
        return False


def canonical_is_clean(project: str) -> bool:
    """The canonical tree must have no uncommitted changes before integration."""
    return run_git(["status", "--porcelain"], cwd=project) == ""


@dataclass
class WorkspaceInfo:
    workspace_id: str
    mission_id: str
    path: str
    project_path: str
    branch: str
    base_revision: str
    status: str = "active"
    created_at: float = field(default_factory=time.time)
    has_changes: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "path": self.path,
            "project_path": self.project_path,
            "branch": self.branch,
            "base_revision": self.base_revision,
            "status": self.status,
            "created_at": self.created_at,
            "has_changes": self.has_changes,
        }


class WorkspaceManager:
    """Creates and inspects one Git worktree per mission."""

    def __init__(
        self,
        root: str,
        *,
        protected_paths: Iterable[str] = (),
        allowed_root: str = "",
    ) -> None:
        self.root = Path(root).expanduser()
        self.protected_paths = tuple(protected_paths)
        self.allowed_root = allowed_root

    def _path_for(self, mission_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "-", mission_id)
        return self.root / safe

    def create(self, mission_id: str, project_path: str) -> WorkspaceInfo:
        resolved = validate_project_path(project_path, self.allowed_root)
        if is_protected_path(resolved, self.protected_paths):
            raise PolicyViolation(f"project {resolved} is in a protected location")
        if not is_git_repository(resolved):
            raise WorkspaceError(
                f"{resolved} is not a Git repository. OpenUltron refuses to "
                "copy files for integration; initialise Git or choose another "
                "project before running an implementation mission."
            )
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path_for(mission_id)
        if path.exists():
            raise WorkspaceError(f"workspace {path} already exists for {mission_id}")
        base = git_head(resolved)
        branch = f"ultron/{re.sub(r'[^A-Za-z0-9._-]', '-', mission_id)}"
        run_git(
            ["worktree", "add", "-b", branch, str(path), base],
            cwd=resolved,
        )
        return WorkspaceInfo(
            workspace_id=f"ws-{mission_id}",
            mission_id=mission_id,
            path=str(path),
            project_path=resolved,
            branch=branch,
            base_revision=base,
        )

    def exists(self, path: str) -> bool:
        return bool(path) and Path(path).is_dir()

    def changed_files(self, workspace: str, base_revision: str) -> list[str]:
        self._mark_intent(workspace)
        output = run_git(
            ["diff", "--name-only", base_revision, "--", *_CHANGE_PATHSPECS],
            cwd=workspace,
        )
        return [line.strip() for line in output.splitlines() if line.strip()]

    def _mark_intent(self, workspace: str) -> None:
        """Include untracked files in the diff without staging their content."""
        run_git(
            ["add", "--intent-to-add", "-A", "--", *_CHANGE_PATHSPECS],
            cwd=workspace,
        )

    def diff(
        self, workspace: str, base_revision: str, *, max_chars: int = 400000
    ) -> str:
        self._mark_intent(workspace)
        patch = run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                base_revision,
                "--",
                *_CHANGE_PATHSPECS,
            ],
            cwd=workspace,
        )
        if len(patch) > max_chars:
            raise WorkspaceError(
                f"the diff is larger than {max_chars} characters; split the mission"
            )
        # A unified diff must end with a newline. ``run_git`` strips output, so
        # put the final newline back or ``git apply`` reports a corrupt patch.
        return patch + ("" if patch.endswith("\n") else "\n")

    def has_changes(self, workspace: str, base_revision: str) -> bool:
        return bool(self.changed_files(workspace, base_revision))

    def remove(self, workspace: str, project_path: str, *, force: bool = False) -> bool:
        """Remove a worktree. Refuses while it holds unsubmitted changes."""
        if not self.exists(workspace):
            return False
        if not force:
            dirty = run_git(["status", "--porcelain"], cwd=workspace)
            if dirty:
                raise WorkspaceError(
                    f"workspace {workspace} still has uncommitted work; it is kept"
                )
        run_git(["worktree", "remove", "--force", workspace], cwd=project_path)
        return True

    def status(self, workspace: str, base_revision: str = "") -> dict[str, Any]:
        if not self.exists(workspace):
            return {"path": workspace, "exists": False}
        files = self.changed_files(workspace, base_revision) if base_revision else []
        return {
            "path": workspace,
            "exists": True,
            "changed_files": files,
            "branch": run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=workspace),
            "head": run_git(["rev-parse", "HEAD"], cwd=workspace),
        }

    def last_modified(self, workspace: str) -> float:
        try:
            return os.path.getmtime(workspace)
        except OSError:
            return 0.0


# Caches and test-run leftovers a model leaves in its worktree are not part of
# a change. They are often binary (``.pyc``), which a patch cannot carry, and
# would otherwise cause needless conflicts and revisions.
_SCRATCH_EXCLUDES = (
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/.pytest_cache/**",
    ":(exclude,glob)**/.mypy_cache/**",
    ":(exclude,glob)**/.ruff_cache/**",
    ":(exclude,glob)**/node_modules/**",
    ":(exclude,glob)**/*.pyc",
    ":(exclude,glob)**/*.pyo",
    ":(exclude,glob)**/.coverage",
    ":(exclude,glob)**/.coverage.*",
    ":(exclude,glob)**/.DS_Store",
    ":(exclude,glob)**/Thumbs.db",
)
_CHANGE_PATHSPECS: tuple[str, ...] = (".", *_SCRATCH_EXCLUDES)


def protected_from_config(config: Any) -> tuple[str, ...]:
    return tuple(getattr(config, "protected_paths", ()) or ())


def workspace_facts(path: str) -> Mapping[str, Any]:
    return {
        "path": path,
        "exists": Path(path).is_dir(),
        "protected": is_protected_path(path),
    }


__all__ = [
    "CommandRefused",
    "WorkspaceError",
    "WorkspaceInfo",
    "WorkspaceManager",
    "canonical_is_clean",
    "default_project_path",
    "git_head",
    "is_git_repository",
    "is_protected_path",
    "protected_from_config",
    "run_git",
    "validate_command",
    "validate_project_path",
    "workspace_facts",
]
