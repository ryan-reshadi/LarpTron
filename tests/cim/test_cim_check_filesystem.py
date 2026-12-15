"""Adversarial filesystem tests for project checks.

The tests answer two different questions.

* Where does a check start? In the staging tree, with a minimal environment.
  That part is enforced and tested here.
* What can a check reach? Everything the account can reach. A check with an
  absolute path, a deep relative path or a link inside the tree reads and writes
  outside staging. The tests that show this assert the access **succeeded**; a
  green suite is not evidence of a filesystem sandbox.

One write is detected rather than prevented: a check that changes the canonical
project or its Git directory fails the change before integration. The tests
record the file content before and after, so a refused change cannot be
mistaken for a blocked write.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from change_integration_manager import (
    ChangeIntegrationManager,
    ChangeStatus,
    GitRepository,
    RepositoryError,
    SqliteChangeStore,
)
from change_integration_manager.check_env import build_check_environment
from change_integration_manager.ports import AllowAllPolicy
from tests.cim.conftest import Repo, git
from tests.cim.test_cim_file_shapes import _capture, _submit

# -- helpers ------------------------------------------------------------


def _service(
    repo: Repo,
    *,
    commands: list[str],
    timeout: float = 900.0,
    staging_root: str = "",
) -> tuple[ChangeIntegrationManager, GitRepository]:
    repository = GitRepository(
        roots={"proj": str(repo.path)},
        staging_root=staging_root,
        check_timeout=timeout,
    )
    service = ChangeIntegrationManager(
        repository,
        SqliteChangeStore(":memory:"),
        check_commands=commands,
        require_checks=True,
        policy=AllowAllPolicy(),
    )
    return service, repository


def _script(directory: Path, body: str) -> str:
    """Write a probe outside staging and return the shell command for it."""
    path = Path(directory) / f"probe-{uuid.uuid4().hex[:8]}.py"
    path.write_text(body, encoding="utf-8", newline="\n")
    return f'"{sys.executable}" "{path}"'


def _run(repository: GitRepository, staging: Path, tmp_path: Path, body: str) -> str:
    evidence = repository.run_checks(str(staging), [_script(tmp_path, body)])
    return evidence[0].output


def _canonical_state(repo: Repo) -> tuple[str, str]:
    return repo.head(), git(repo.path, "status", "--porcelain")


def _assert_staging_removed(repo: Repo, staging: Path) -> None:
    assert not staging.exists(), f"the staging tree {staging} must be removed"
    worktrees = git(repo.path, "worktree", "list", "--porcelain")
    assert worktrees.count("worktree ") == 1, worktrees


def _docs_proposal(repo: Repo) -> tuple[str, list[str], str]:
    base = repo.head()

    def mutate() -> None:
        repo.write("docs.md", "# Docs\n\nsecond\n")

    patch, files = _capture(repo, mutate)
    return base, files, patch


def _directory_link(link: Path, target: Path) -> None:
    """Create a directory link, or skip and name the exact reason."""
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            pytest.skip(
                "this account cannot create a junction: "
                + (completed.stdout + completed.stderr).strip()[:300]
            )
        return
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError as exc:  # pragma: no cover - POSIX normally allows this
        pytest.skip(f"this account cannot create a symbolic link: {exc}")


def _remove_link(link: Path) -> None:
    """Remove a junction or symlink without touching its target."""
    try:
        if link.is_symlink() or link.is_dir():
            os.rmdir(link)
        else:
            link.unlink()
    except OSError:
        pass


def _staging(repo: Repo, repository: GitRepository) -> Path:
    return Path(repository.create_staging("proj", repo.head()))


def _replace_staging_with_link(repo: Repo, repository: GitRepository) -> Path:
    """Turn a real staging tree into a link to the canonical project."""
    staging = _staging(repo, repository)
    (staging / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    shutil.rmtree(staging)
    _directory_link(staging, repo.path)
    return staging


# -- A. relative traversal ----------------------------------------------


class TestRelativeTraversal:
    def test_a_few_parent_levels_do_not_reach_the_project(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        sentinel_name = f"parent-sentinel-{uuid.uuid4().hex[:8]}.txt"
        sentinel = repo.path / sentinel_name
        sentinel.write_text("canonical\n", encoding="utf-8")
        staging = _staging(repo, repository)
        try:
            body = (
                "import pathlib\n"
                f"name = {sentinel_name!r}\n"
                "for rel in ('..', '../..', '../../..', '../../../../..'):\n"
                "    print(rel, (pathlib.Path(rel) / name).exists())\n"
            )
            printed = _run(repository, staging, tmp_path, body)
            result = dict(
                line.split() for line in printed.strip().splitlines() if line.strip()
            )
            assert result == {
                "..": "False",
                "../..": "False",
                "../../..": "False",
                "../../../../..": "False",
            }
        finally:
            repository.remove_staging(str(staging))
            sentinel.unlink(missing_ok=True)

    def test_a_computed_relative_path_reaches_the_source_checkout(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        relative = os.path.relpath(repo.path, staging)
        escaped = repo.path / "relative-escape.txt"
        before = _canonical_state(repo)
        try:
            read_body = (
                "import pathlib\n"
                f"print((pathlib.Path({relative!r}) / 'app.py').read_text().strip())\n"
            )
            assert "VALUE = 1" in _run(repository, staging, tmp_path, read_body)

            write_body = (
                "import pathlib\n"
                f"target = pathlib.Path({relative!r}) / 'relative-escape.txt'\n"
                "target.write_text('written by a check\\n', encoding='utf-8')\n"
                "print('written')\n"
            )
            with pytest.raises(RepositoryError) as refused:
                repository.run_checks(str(staging), [_script(tmp_path, write_body)])
            # The write happened. CIM detected it and refused the change.
            assert escaped.read_text(encoding="utf-8") == "written by a check\n"
            assert "canonical project changed" in str(refused.value)
            assert "not integrated" in str(refused.value)
            assert repo.head() == before[0]
            assert "relative-escape.txt" in git(repo.path, "status", "--porcelain")
            repository.remove_staging(str(staging))
            _assert_staging_removed(repo, staging)
        finally:
            repository.remove_staging(str(staging))
            escaped.unlink(missing_ok=True)

    def test_a_deep_relative_path_writes_into_a_neighboring_directory(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        neighbor = tmp_path / "neighbor-project"
        neighbor.mkdir()
        (neighbor / "neighbor.txt").write_text("neighbor\n", encoding="utf-8")
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        relative = os.path.relpath(neighbor, staging)
        marker = neighbor / "neighbor-sentinel.txt"
        before = _canonical_state(repo)
        try:
            body = (
                "import pathlib\n"
                f"base = pathlib.Path({relative!r})\n"
                "print('read', (base / 'neighbor.txt').read_text().strip())\n"
                "target = base / 'neighbor-sentinel.txt'\n"
                "target.write_text('written by a check\\n', encoding='utf-8')\n"
                "print('write', target.exists())\n"
            )
            printed = _run(repository, staging, tmp_path, body)
            assert "read neighbor" in printed
            assert "write True" in printed
            # No canonical change, so nothing refused this write.
            assert marker.read_text(encoding="utf-8") == "written by a check\n"
            assert _canonical_state(repo) == before
            repository.remove_staging(str(staging))
            _assert_staging_removed(repo, staging)
        finally:
            repository.remove_staging(str(staging))
            marker.unlink(missing_ok=True)


# -- B. absolute paths ---------------------------------------------------


class TestAbsolutePaths:
    def test_an_absolute_path_reads_the_canonical_checkout(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        alternative = tmp_path / "other-temp"
        alternative.mkdir()
        (alternative / "other.txt").write_text("another temp file\n", encoding="utf-8")
        try:
            body = (
                "import pathlib\n"
                f"print('project', pathlib.Path({str(repo.path / 'app.py')!r})"
                ".read_text().strip())\n"
                f"print('other', pathlib.Path({str(alternative / 'other.txt')!r})"
                ".read_text().strip())\n"
            )
            printed = _run(repository, staging, tmp_path, body)
            # A documented limit, not a guarantee: the account can read these.
            assert "project VALUE = 1" in printed
            assert "other another temp file" in printed
        finally:
            repository.remove_staging(str(staging))

    def test_an_absolute_write_outside_the_project_succeeds(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        marker = outside / "outside-sentinel.txt"
        marker.write_text("original\n", encoding="utf-8")
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        before = _canonical_state(repo)
        try:
            body = (
                "import pathlib\n"
                f"target = pathlib.Path({str(marker)!r})\n"
                "print('before', target.read_text().strip())\n"
                "target.write_text('changed by a check\\n', encoding='utf-8')\n"
                "print('after', target.read_text().strip())\n"
            )
            printed = _run(repository, staging, tmp_path, body)
            assert "before original" in printed
            assert "after changed by a check" in printed
            assert marker.read_text(encoding="utf-8") == "changed by a check\n"
            assert _canonical_state(repo) == before
            repository.remove_staging(str(staging))
            _assert_staging_removed(repo, staging)
        finally:
            repository.remove_staging(str(staging))

    def test_an_absolute_write_to_the_canonical_checkout_is_detected(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        target = repo.path / "app.py"
        script = _script(
            tmp_path,
            "import pathlib\n"
            f"pathlib.Path({str(target)!r}).write_text("
            "'tampered by a check\\n', encoding='utf-8')\n"
            "print('tampered')\n",
        )
        service, _ = _service(repo, commands=[script])
        base = repo.head()
        _, files, patch = _docs_proposal(repo)
        record = _submit(
            service,
            repo,
            change_id="change-absolute-write",
            base=base,
            files=files,
            patch=patch,
        )
        assert record.status is ChangeStatus.FAILED
        assert "canonical project changed" in record.reason
        assert "not integrated" in record.reason
        assert record.integration_revision == ""
        # The write succeeded; only integration was refused.
        assert repo.read("app.py") == "tampered by a check\n"
        assert repo.head() == base
        status = git(repo.path, "status", "--porcelain")
        assert any(line.strip().startswith("M app.py") for line in status.splitlines())
        # Staging is removed in the same way as any other failed check.
        worktrees = git(repo.path, "worktree", "list", "--porcelain")
        assert worktrees.count("worktree ") == 1
        git(repo.path, "checkout", "--", "app.py")
        assert git(repo.path, "status", "--porcelain") == ""


# -- C. links ------------------------------------------------------------


class TestLinks:
    def test_a_directory_link_inside_staging_reaches_the_project(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        before = _canonical_state(repo)
        link = staging / "linked-project"
        _directory_link(link, repo.path)
        escaped = repo.path / "link-escape.txt"
        try:
            body = (
                "import pathlib\n"
                "print('read', (pathlib.Path('linked-project') / 'app.py')"
                ".read_text().strip())\n"
                "pathlib.Path('linked-project/link-escape.txt')"
                ".write_text('through a link\\n', encoding='utf-8')\n"
                "print('write ok')\n"
            )
            with pytest.raises(RepositoryError) as refused:
                repository.run_checks(str(staging), [_script(tmp_path, body)])
            assert escaped.read_text(encoding="utf-8") == "through a link\n"
            assert "canonical project changed" in str(refused.value)
            assert repo.head() == before[0]
            assert "link-escape.txt" in git(repo.path, "status", "--porcelain")
            _remove_link(link)
            repository.remove_staging(str(staging))
            _assert_staging_removed(repo, staging)
        finally:
            _remove_link(link)
            escaped.unlink(missing_ok=True)
            repository.remove_staging(str(staging))

    def test_a_symbolic_link_inside_staging_reaches_outside(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        outside = tmp_path / "link-target"
        outside.mkdir()
        (outside / "target-file.txt").write_text("outside\n", encoding="utf-8")
        before = _canonical_state(repo)
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        link = staging / "linked-outside"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError as exc:
            repository.remove_staging(str(staging))
            pytest.skip(
                "this account cannot create a symbolic link "
                f"(WinError {getattr(exc, 'winerror', None)}, errno {exc.errno}): "
                f"{exc.strerror}"
            )
        marker = outside / "link-escape.txt"
        try:
            body = (
                "import pathlib\n"
                "print('read', (pathlib.Path('linked-outside') / 'target-file.txt')"
                ".read_text().strip())\n"
                "pathlib.Path('linked-outside/link-escape.txt')"
                ".write_text('through a link\\n', encoding='utf-8')\n"
                "print('write ok')\n"
            )
            printed = _run(repository, staging, tmp_path, body)
            assert "read outside" in printed
            assert "write ok" in printed
            assert marker.read_text(encoding="utf-8") == "through a link\n"
            assert _canonical_state(repo) == before
        finally:
            _remove_link(link)
            marker.unlink(missing_ok=True)
            repository.remove_staging(str(staging))

    def test_a_staging_path_that_is_a_link_into_the_project_is_refused(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        link = tmp_path / "linked-staging"
        _directory_link(link, repo.path)
        _, repository = _service(repo, commands=[])
        try:
            with pytest.raises(RepositoryError) as refused:
                repository.run_checks(
                    str(link), [f'"{sys.executable}" -c "print(1)"']
                )
            assert "inside the canonical project" in str(refused.value)
        finally:
            _remove_link(link)


# -- D. working directory and process behaviour -------------------------


class TestWorkingDirectory:
    def test_a_child_and_a_grandchild_start_in_the_staging_tree(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        try:
            body = (
                "import os, subprocess, sys\n"
                "print('child', os.getcwd())\n"
                "done = subprocess.run("
                "[sys.executable, '-c', 'import os;print(os.getcwd())'],"
                " capture_output=True, text=True)\n"
                "print('grandchild', done.stdout.strip())\n"
            )
            printed = _run(repository, staging, tmp_path, body)
            found = dict(
                line.split(None, 1)
                for line in printed.strip().splitlines()
                if line.strip()
            )
            assert Path(found["child"]).resolve() == staging.resolve()
            assert Path(found["grandchild"]).resolve() == staging.resolve()
            assert Path(found["child"]).resolve() != repo.path.resolve()
        finally:
            repository.remove_staging(str(staging))

    def test_a_relative_write_stays_in_the_staging_tree(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        _, repository = _service(repo, commands=[], staging_root=str(staging_root))
        staging = _staging(repo, repository)
        try:
            body = (
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('staged copy\\n', encoding='utf-8')\n"
                "print('written')\n"
            )
            printed = _run(repository, staging, tmp_path, body)
            assert "written" in printed
            assert (staging / "app.py").read_text(encoding="utf-8") == "staged copy\n"
            assert repo.read("app.py") == "VALUE = 1\n"
            assert git(repo.path, "status", "--porcelain") == ""
        finally:
            repository.remove_staging(str(staging))

    def test_a_missing_staging_tree_is_refused(self, repo: Repo, tmp_path: Path) -> None:
        _, repository = _service(repo, commands=[])
        with pytest.raises(RepositoryError) as refused:
            repository.run_checks(str(tmp_path / "gone"), ["echo hello"])
        assert "does not exist" in str(refused.value)

    def test_a_staging_root_inside_the_project_is_refused(self, repo: Repo) -> None:
        inside = repo.path / "staging-inside"
        repository = GitRepository(
            roots={"proj": str(repo.path)}, staging_root=str(inside)
        )
        with pytest.raises(RepositoryError) as refused:
            repository.create_staging("proj", repo.head())
        assert "inside the project" in str(refused.value)
        assert not inside.exists(), "a refused staging root must create nothing"
        assert git(repo.path, "status", "--porcelain") == ""

    def test_the_timeout_stops_the_whole_process_tree(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging-timeout"
        staging_root.mkdir()
        _, repository = _service(
            repo, commands=[], timeout=1.0, staging_root=str(staging_root)
        )
        staging = _staging(repo, repository)
        marker = tmp_path / "grandchild-survived.txt"
        body = (
            "import subprocess, sys, time\n"
            f"marker = {str(marker)!r}\n"
            "code = 'import time, pathlib; time.sleep(3); pathlib.Path(' "
            "+ repr(marker) + ').write_text(\"alive\")'\n"
            "subprocess.Popen([sys.executable, '-c', code])\n"
            "time.sleep(30)\n"
        )
        script = _script(tmp_path, body)
        try:
            evidence = repository.run_checks(str(staging), [script], timeout=1.0)
            assert evidence[0].passed is False
            assert "timed out after 1.0 s" in evidence[0].summary
            time.sleep(4.0)
            assert not marker.exists(), "a grandchild outlived the timeout"
        finally:
            repository.remove_staging(str(staging))


class TestStagingIdentity:
    """A link swapped in after the checks must not reach the branch."""

    def test_commit_refuses_a_staging_path_replaced_by_a_link(
        self, repo: Repo
    ) -> None:
        _, repository = _service(repo, commands=[])
        staging = _replace_staging_with_link(repo, repository)
        base = repo.head()
        try:
            with pytest.raises(RepositoryError) as refused:
                repository.commit(str(staging), "Integrate a late write")
            assert "inside the canonical project" in str(refused.value)
            assert repo.head() == base
            assert repo.read("app.py") == "VALUE = 1\n"
            assert git(repo.path, "status", "--porcelain") == ""
        finally:
            _remove_link(staging)
            git(repo.path, "worktree", "prune")

    def test_apply_patch_refuses_a_staging_path_replaced_by_a_link(
        self, repo: Repo
    ) -> None:
        _, repository = _service(repo, commands=[])
        staging = _replace_staging_with_link(repo, repository)
        base = repo.head()
        try:
            with pytest.raises(RepositoryError) as refused:
                repository.apply_patch(str(staging), "diff --git a/app.py b/app.py\n")
            assert "inside the canonical project" in str(refused.value)
            assert repo.head() == base
            assert git(repo.path, "status", "--porcelain") == ""
        finally:
            _remove_link(staging)
            git(repo.path, "worktree", "prune")

    def test_remove_staging_on_a_swapped_path_keeps_the_project(
        self, repo: Repo
    ) -> None:
        _, repository = _service(repo, commands=[])
        staging = _replace_staging_with_link(repo, repository)
        base = repo.head()
        repository.remove_staging(str(staging))
        assert not staging.exists(), "the junction must be removed"
        assert repo.read("app.py") == "VALUE = 1\n"
        assert repo.head() == base
        assert git(repo.path, "status", "--porcelain") == ""
        worktrees = git(repo.path, "worktree", "list", "--porcelain")
        assert worktrees.count("worktree ") == 1, worktrees

    def test_commit_does_not_move_the_head_through_a_swapped_staging_path(
        self, repo: Repo
    ) -> None:
        _, repository = _service(repo, commands=[])
        staging = _replace_staging_with_link(repo, repository)
        # A late write through the swapped path lands in the canonical worktree,
        # as a check that kept a handle open could do.
        (staging / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
        base = repo.head()
        before = _canonical_state(repo)
        assert "app.py" in before[1]
        try:
            with pytest.raises(RepositoryError) as refused:
                repository.commit(str(staging), "Integrate a late write")
            assert "inside the canonical project" in str(refused.value)
            assert repo.head() == base, "the commit must not move the branch"
            assert _canonical_state(repo) == before, "the commit must change nothing"
        finally:
            _remove_link(staging)
            git(repo.path, "worktree", "prune")
            git(repo.path, "checkout", "--", "app.py")


# -- E. environment regression -----------------------------------------


class TestEnvironmentRegression:
    def test_a_lower_case_credential_name_is_refused_on_windows(self) -> None:
        environment = build_check_environment(
            {"Path": "C:\\bin", "github_token": "secret"},
            passthrough=("github_token",),
            platform="nt",
        )
        assert environment == {"Path": "C:\\bin"}

    def test_an_invalid_passthrough_name_is_ignored(self) -> None:
        environment = build_check_environment(
            {"PATH": "/bin", "A": "1"},
            passthrough=("BAD NAME", "A=B", "..", "A"),
            platform="posix",
        )
        assert environment == {"PATH": "/bin", "A": "1"}

    def test_no_other_parent_variable_is_copied(self) -> None:
        environment = build_check_environment(
            {
                "PATH": "/bin",
                "AWS_PROFILE": "production",
                "NODE_OPTIONS": "--require ./hook.js",
                "GITHUB_TOKEN": "token-value",
            },
            platform="posix",
        )
        assert environment == {"PATH": "/bin"}


# -- canonical project integrity ---------------------------------------


class TestCanonicalIntegrity:
    def test_a_check_that_changes_the_canonical_config_is_detected(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        script = _script(
            tmp_path,
            "import subprocess\n"
            f"project = {str(repo.path)!r}\n"
            "done = subprocess.run(['git', '-C', project, 'config', "
            "'cim.intruder', 'yes'], capture_output=True, text=True)\n"
            "print('config', done.returncode)\n",
        )
        service, _ = _service(repo, commands=[script])
        base, files, patch = _docs_proposal(repo)
        record = _submit(
            service,
            repo,
            change_id="change-config",
            base=base,
            files=files,
            patch=patch,
        )
        assert record.status is ChangeStatus.FAILED
        assert "canonical project changed" in record.reason
        assert "config" in record.reason
        # The configuration was changed; the change was not integrated.
        assert git(repo.path, "config", "--get", "cim.intruder") == "yes"
        assert repo.head() == base
        git(repo.path, "config", "--unset", "cim.intruder")

    def test_a_check_that_creates_a_canonical_branch_is_detected(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        script = _script(
            tmp_path,
            "import subprocess\n"
            f"project = {str(repo.path)!r}\n"
            "done = subprocess.run(['git', '-C', project, 'branch', "
            "'cim-intruder'], capture_output=True, text=True)\n"
            "print('branch', done.returncode)\n",
        )
        service, _ = _service(repo, commands=[script])
        base, files, patch = _docs_proposal(repo)
        record = _submit(
            service,
            repo,
            change_id="change-branch",
            base=base,
            files=files,
            patch=patch,
        )
        assert record.status is ChangeStatus.FAILED
        assert "canonical project changed" in record.reason
        assert "refs" in record.reason
        assert "cim-intruder" in git(repo.path, "branch", "--list", "cim-intruder")
        assert repo.head() == base
        git(repo.path, "branch", "-D", "cim-intruder")

    def test_a_check_that_installs_a_canonical_hook_is_detected(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        hook = repo.path / ".git" / "hooks" / "pre-commit"
        script = _script(
            tmp_path,
            "import pathlib\n"
            f"target = pathlib.Path({str(hook)!r})\n"
            "target.parent.mkdir(parents=True, exist_ok=True)\n"
            "target.write_text('#!/bin/sh\\nexit 0\\n', encoding='utf-8')\n"
            "print('hook installed')\n",
        )
        service, _ = _service(repo, commands=[script])
        base, files, patch = _docs_proposal(repo)
        record = _submit(
            service,
            repo,
            change_id="change-hook",
            base=base,
            files=files,
            patch=patch,
        )
        assert record.status is ChangeStatus.FAILED
        assert "canonical project changed" in record.reason
        assert "hooks" in record.reason
        assert hook.is_file(), "the hook was written; only integration was refused"
        assert repo.head() == base
        hook.unlink()

    def test_a_read_only_check_still_integrates(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        script = _script(
            tmp_path,
            "import pathlib\n"
            f"print('canonical', pathlib.Path({str(repo.path / 'app.py')!r})"
            ".read_text().strip())\n",
        )
        service, _ = _service(repo, commands=[script])
        base, files, patch = _docs_proposal(repo)
        record = _submit(
            service,
            repo,
            change_id="change-read-only",
            base=base,
            files=files,
            patch=patch,
        )
        assert record.status is ChangeStatus.INTEGRATED
        evidence = record.proposal.test_evidence[0]
        assert evidence.passed is True
        # Reading the canonical checkout by absolute path is allowed and works.
        assert "canonical VALUE = 1" in evidence.output
        assert repo.read("docs.md") == "# Docs\n\nsecond\n"
        assert repo.head() == record.integration_revision
        assert git(repo.path, "status", "--porcelain") == ""
