"""A Git implementation of ``RepositoryPort``.

Staging is a detached worktree at the accepted revision. A failed check
removes the worktree and leaves the accepted branch untouched. Integration is
a fast-forward only: if the accepted branch moved, the fast-forward fails and
the change is revalidated instead of overwriting another agent's work.

A check starts in the staging tree, but that is not a filesystem boundary: the
same account can still reach absolute paths, and a relative path with enough
levels reaches any directory the account can reach. What this module adds is
detection of the one write that matters most: a check that changes the
canonical project or its Git directory fails the change before integration.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Mapping, Sequence

from change_integration_manager.check_env import build_check_environment
from change_integration_manager.contracts import PatchOutcome, TestEvidence

CONFLICT_MARKERS = ("CONFLICT", "patch does not apply", "does not exist in index")
_SHA = re.compile(r"^[0-9a-f]{7,64}$")
# Test and tool caches left in the staging tree by a project check are never
# part of the change. Without these excludes `git add -A` commits them.
_STAGING_EXCLUDES = (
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


def _digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _digest_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "absent"


def _inside(path: str | Path, parent: str | Path) -> bool:
    """True when ``path`` is ``parent`` or below it. Case-aware on Windows."""
    child = os.path.normcase(os.path.normpath(str(Path(path).resolve())))
    base = os.path.normcase(os.path.normpath(str(Path(parent).resolve())))
    if child == base:
        return True
    return child.startswith(base.rstrip("\\/") + os.sep)


def _is_link(path: Path) -> bool:
    """True for a symbolic link or a Windows junction. Never follows it."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if os.path.islink(path):
        return True
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _kill_process_tree(process: subprocess.Popen) -> None:
    """Stop a check and every process it started.

    ``subprocess.run(timeout=...)`` kills only the shell. The check's own child
    (a test runner, a compiler) keeps the pipe open and the call waits for it,
    so a one-second timeout can run for a minute. The shell is started in its
    own group and the whole tree is stopped here.
    """
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(  # noqa: S603 - constant argv, no shell
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        process.kill()


def _group_flags() -> dict[str, object]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


class RepositoryError(RuntimeError):
    """A version-control operation failed."""


class GitRepository:
    """Project paths plus Git commands. No shell, no interactive prompts."""

    def __init__(
        self,
        roots: Mapping[str, str] | None = None,
        *,
        git: str = "git",
        staging_root: str = "",
        author_name: str = "OpenUltron CIM",
        author_email: str = "cim@openultron.local",
        timeout: float = 300.0,
        check_timeout: float = 900.0,
        check_env_passthrough: Sequence[str] = (),
    ) -> None:
        self.roots = dict(roots or {})
        self.git = git
        self.staging_root = staging_root
        self.author_name = author_name
        self.author_email = author_email
        self.timeout = timeout
        self.check_timeout = max(0.1, float(check_timeout))
        self.check_env_passthrough = tuple(str(item) for item in check_env_passthrough)

    # -- helpers --------------------------------------------------------
    def project_root(self, project_id: str) -> str:
        root = self.roots.get(project_id)
        if root is None and os.path.isdir(project_id):
            root = project_id
        if not root:
            raise RepositoryError(f"unknown project {project_id!r}")
        resolved = str(Path(root).expanduser().resolve())
        if not os.path.isdir(resolved):
            raise RepositoryError(f"project path {resolved} does not exist")
        return resolved

    def _run(
        self,
        args: Sequence[str],
        *,
        cwd: str,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        executable = shutil.which(self.git) or self.git
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_ASKPASS"] = "echo"
        try:
            completed = subprocess.run(  # noqa: S603 - argv, no shell
                [executable, *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise RepositoryError(
                f"git {' '.join(args)} timed out after {self.timeout:.0f} s"
            ) from exc
        except OSError as exc:
            raise RepositoryError(f"git is not runnable: {exc}") from exc
        if check and completed.returncode != 0:
            raise RepositoryError(
                f"git {' '.join(args)} failed ({completed.returncode}): "
                f"{(completed.stderr or completed.stdout).strip()[:800]}"
            )
        return completed

    # -- RepositoryPort -------------------------------------------------
    def head(self, project_id: str) -> str:
        stdout = self._run(
            ["rev-parse", "HEAD"], cwd=self.project_root(project_id)
        ).stdout.strip()
        if not _SHA.match(stdout):
            raise RepositoryError(f"unexpected HEAD value {stdout!r}")
        return stdout

    def is_clean(self, project_id: str) -> bool:
        stdout = self._run(
            ["status", "--porcelain"], cwd=self.project_root(project_id)
        ).stdout
        return stdout.strip() == ""

    def has_revision(self, project_id: str, revision: str) -> bool:
        """A base revision must be a real commit, not just a SHA-shaped string."""
        if not _SHA.match(revision or ""):
            return False
        completed = self._run(
            ["cat-file", "-e", f"{revision}^{{commit}}"],
            cwd=self.project_root(project_id),
            check=False,
        )
        return completed.returncode == 0

    def create_staging(self, project_id: str, base_revision: str) -> str:
        if not _SHA.match(base_revision):
            raise RepositoryError(f"invalid base revision {base_revision!r}")
        project = self.project_root(project_id)
        root = self.staging_root
        if root:
            resolved_root = Path(root).expanduser().resolve()
            # ``..`` from a worktree reaches the staging root. Inside the project
            # that would put the source checkout one level up from the check.
            # Check before mkdir so a refused setting leaves nothing behind.
            if _inside(resolved_root, project):
                raise RepositoryError(
                    f"the staging root {resolved_root} is inside the project "
                    f"{project}; staging must live outside the canonical "
                    "checkout, otherwise a plain `..` from the check reaches "
                    "project files"
                )
            Path(root).mkdir(parents=True, exist_ok=True)
        path = tempfile.mkdtemp(
            prefix=f"cim-{project_id.replace('/', '-')[:20]}-",
            dir=root or None,
        )
        # ``git worktree add`` refuses an existing directory that is not empty.
        shutil.rmtree(path, ignore_errors=True)
        try:
            self._run(
                ["worktree", "add", "--detach", path, base_revision],
                cwd=project,
            )
        except RepositoryError:
            shutil.rmtree(path, ignore_errors=True)
            raise
        return path

    def apply_patch(self, staging_path: str, patch: str) -> PatchOutcome:
        if not patch.strip():
            return PatchOutcome(ok=False, detail="the patch is empty")
        # A link swapped in after staging was created must not redirect the
        # patch into the canonical checkout.
        resolved = str(self._verified_staging(staging_path))
        # Binary mode: a text-mode write would turn LF into CRLF on Windows and
        # the patch would no longer match an LF working tree.
        handle = tempfile.NamedTemporaryFile("wb", suffix=".patch", delete=False)
        try:
            handle.write(patch.encode("utf-8", "replace"))
            handle.close()
            completed = self._run(
                ["apply", "--3way", "--whitespace=nowarn", handle.name],
                cwd=resolved,
                check=False,
            )
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
        detail = f"{completed.stdout}\n{completed.stderr}".strip()
        if completed.returncode == 0:
            files = self._changed_files(resolved)
            return PatchOutcome(ok=True, files=files, detail=detail)
        conflicts: list[str] = []
        for line in detail.splitlines():
            if any(marker in line for marker in CONFLICT_MARKERS):
                conflicts.append(line.strip()[:300])
        return PatchOutcome(ok=False, conflicts=conflicts[:20], detail=detail[:4000])

    def _changed_files(self, staging_path: str) -> list[str]:
        completed = self._run(["status", "--porcelain"], cwd=staging_path, check=False)
        files: list[str] = []
        for line in completed.stdout.splitlines():
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            if path:
                files.append(path)
        return files

    def commit(self, staging_path: str, message: str) -> str:
        # Verified again directly before Git writes: a staging tree replaced by
        # a link to the project would otherwise commit onto the branch.
        resolved = str(self._verified_staging(staging_path))
        self._run(
            ["add", "-A", "--", ".", *_STAGING_EXCLUDES], cwd=resolved
        )
        staged = self._run(
            ["diff", "--cached", "--name-only"], cwd=resolved
        ).stdout.strip()
        if not staged:
            raise RepositoryError("there is nothing to commit in the staging tree")
        self._run(
            [
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "commit",
                "--no-verify",
                "-m",
                message[:2000] or "Integrate a change proposal",
            ],
            cwd=resolved,
        )
        revision = self._run(["rev-parse", "HEAD"], cwd=resolved).stdout.strip()
        if not _SHA.match(revision):
            raise RepositoryError(f"unexpected commit id {revision!r}")
        return revision

    def remove_staging(self, staging_path: str) -> None:
        if not staging_path:
            return
        path = Path(staging_path)
        if not path.exists() and not _is_link(path):
            return
        if _is_link(path):
            # Never follow a link here: removing it must not touch its target.
            # The worktree it replaced is gone, so drop its stale registration.
            try:
                project = self._project_for_staging(staging_path)
            except RepositoryError:
                project = ""
            try:
                os.rmdir(path)
            except OSError:
                try:
                    path.unlink()
                except OSError:
                    pass
            if project:
                self._run(["worktree", "prune"], cwd=project, check=False)
            return
        project = self._project_for_staging(staging_path)
        if project:
            completed = self._run(
                ["worktree", "remove", "--force", staging_path],
                cwd=project,
                check=False,
            )
            if completed.returncode == 0:
                return
        shutil.rmtree(staging_path, ignore_errors=True)

    def _project_for_staging(self, staging_path: str) -> str:
        common = self._run(
            ["rev-parse", "--git-common-dir"],
            cwd=staging_path,
            check=False,
        )
        if common.returncode != 0:
            return ""
        git_dir = common.stdout.strip()
        if not git_dir:
            return ""
        resolved = Path(git_dir)
        if not resolved.is_absolute():
            resolved = Path(staging_path) / resolved
        # <project>/.git  -> <project>. Resolve first: when the staging path is a
        # link, git reports a relative common directory and the link is about to
        # be removed, so the raw join would name a path that no longer exists.
        return str(resolved.resolve().parent)

    def fast_forward(self, project_id: str, revision: str) -> bool:
        project = self.project_root(project_id)
        before = self.head(project_id)
        if before == revision:
            return True
        completed = self._run(
            ["merge", "--ff-only", revision], cwd=project, check=False
        )
        if completed.returncode != 0:
            return False
        return self.head(project_id) == revision

    def diff(self, project_id: str, base_revision: str, revision: str) -> str:
        completed = self._run(
            ["diff", "--no-color", "--no-ext-diff", base_revision, revision, "--"],
            cwd=self.project_root(project_id),
            check=False,
        )
        if completed.returncode != 0:
            return ""
        return completed.stdout

    def revert(self, project_id: str, revision: str, message: str) -> str:
        project = self.project_root(project_id)
        self._run(
            [
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "revert",
                "--no-edit",
                revision,
            ],
            cwd=project,
        )
        return self.head(project_id)

    # -- canonical project integrity -------------------------------------
    def _git_dir(self, project: str) -> Path:
        stdout = self._run(
            ["rev-parse", "--git-dir"], cwd=project, check=False
        ).stdout.strip()
        if not stdout:
            raise RepositoryError(f"cannot read the Git directory of {project}")
        location = Path(stdout)
        if not location.is_absolute():
            location = Path(project) / location
        return location

    def project_fingerprint(self, project: str) -> dict[str, str]:
        """Observable state of the canonical checkout and its Git directory.

        A staging worktree shares the project's object store, config and hooks,
        so a check can change the canonical repository even when its own working
        directory is elsewhere. Each value is cheap to read before and after a
        check. The index file and loose objects are not covered: a check that
        only writes objects, or hides a change from ``git status`` through the
        index, is not detected.
        """
        git_dir = self._git_dir(project)
        hooks = git_dir / "hooks"
        hook_digest = hashlib.sha256()
        if hooks.is_dir():
            for entry in sorted(hooks.iterdir()):
                if entry.is_file():
                    hook_digest.update(entry.name.encode("utf-8", "replace"))
                    hook_digest.update(_digest_file(entry).encode("ascii"))
        return {
            "head": self._run(
                ["rev-parse", "HEAD"], cwd=project, check=False
            ).stdout.strip(),
            "worktree": _digest_text(
                self._run(
                    ["status", "--porcelain=v1"], cwd=project, check=False
                ).stdout
            ),
            "refs": _digest_text(
                self._run(
                    ["for-each-ref", "--format=%(refname) %(objectname)"],
                    cwd=project,
                    check=False,
                ).stdout
            ),
            "worktrees": _digest_text(
                self._run(
                    ["worktree", "list", "--porcelain"], cwd=project, check=False
                ).stdout
            ),
            "config": _digest_file(git_dir / "config"),
            "hooks": hook_digest.hexdigest(),
        }

    def _check_workspace(self, staging_path: str) -> tuple[Path, str]:
        """Resolve a staging tree that is safe to write to.

        Fails closed: the path must be a real directory that is a worktree of a
        known project, and it must not be the project, sit inside it, or contain
        it. Every operation that writes to staging uses this check, so a link
        swapped in later cannot redirect a write into the canonical checkout.
        """
        staging = Path(staging_path)
        if not staging.is_dir():
            raise RepositoryError(
                f"the staging tree {staging_path} does not exist; refusing to use it"
            )
        resolved = staging.resolve()
        project = self._project_for_staging(str(resolved))
        if not project:
            raise RepositoryError(
                f"the staging tree {resolved} is not a worktree of a known "
                "project; refusing to use it"
            )
        if _inside(resolved, project):
            raise RepositoryError(
                f"the staging tree {resolved} resolves inside the canonical "
                f"project {project}; refusing to use it there"
            )
        if _inside(project, resolved):
            raise RepositoryError(
                f"the staging tree {resolved} contains the canonical project "
                f"{project}; refusing to use it"
            )
        return resolved, project

    def _verified_staging(self, staging_path: str) -> Path:
        resolved, _ = self._check_workspace(staging_path)
        return resolved

    def _assert_staging_identity(self, staging_path: str, resolved: Path) -> None:
        if not Path(staging_path).is_dir():
            raise RepositoryError(
                f"the staging tree {staging_path} disappeared during the "
                "checks; refusing to continue"
            )
        current = Path(staging_path).resolve()
        if current != resolved:
            raise RepositoryError(
                f"the staging tree moved from {resolved} to {current} during "
                "the checks; refusing to continue"
            )

    def _refuse_if_project_changed(
        self, before: Mapping[str, str], project: str
    ) -> None:
        after = self.project_fingerprint(project)
        changed = sorted(name for name in before if before[name] != after[name])
        if not changed:
            return
        raise RepositoryError(
            "the canonical project changed while a check ran "
            f"({', '.join(changed)}); a check must not write to the project "
            "or its Git directory. Run `git -C "
            f"{project} status`, undo the change, and resubmit; the change "
            "was not integrated"
        )

    # -- test/CI helper -------------------------------------------------
    def run_checks(
        self,
        staging_path: str,
        commands: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> list[TestEvidence]:
        """Run configured checks with a shell, one at a time.

        Each check starts in the staging tree, with the minimal allowlisted
        environment from ``check_env`` and a bounded timeout. The working
        directory is not a filesystem boundary: an absolute path, a deep
        relative path or a link inside the tree still reaches whatever the
        account can reach. Two things are enforced here instead: the check
        cannot start in the canonical project, and the canonical project plus
        its Git directory must be unchanged after each check, or the change
        fails before integration.
        """
        limit = self.check_timeout if timeout is None else max(0.1, float(timeout))
        resolved, project = self._check_workspace(staging_path)
        before = self.project_fingerprint(project)
        environment = build_check_environment(
            passthrough=self.check_env_passthrough
        )
        evidence: list[TestEvidence] = []
        for command in commands:
            self._assert_staging_identity(staging_path, resolved)
            started = time.monotonic()
            process = subprocess.Popen(  # noqa: S602 - configured project checks
                command,
                cwd=staging_path,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=environment,
                **_group_flags(),
            )
            try:
                stdout, stderr = process.communicate(timeout=limit)
                returncode = process.returncode
                passed = returncode == 0
                output = (stdout or "") + (stderr or "")
                summary = f"exit {returncode}"
            except subprocess.TimeoutExpired:
                _kill_process_tree(process)
                try:
                    stdout, stderr = process.communicate(timeout=5)
                except subprocess.TimeoutExpired:  # pragma: no cover - last resort
                    stdout, stderr = "", ""
                passed = False
                output = (stdout or "") + (stderr or "")
                summary = f"timed out after {limit:.1f} s"
            evidence.append(
                TestEvidence(
                    command=command,
                    passed=passed,
                    summary=summary,
                    output=output[-8000:],
                    duration_seconds=time.monotonic() - started,
                )
            )
            self._refuse_if_project_changed(before, project)
        self._assert_staging_identity(staging_path, resolved)
        return evidence


__all__ = ["CONFLICT_MARKERS", "GitRepository", "RepositoryError"]
