"""Checks run with a bounded environment, working directory and timeout.

Each check is a command line, so project code can run inside it. These tests
prove that the command does not inherit the server's credentials, starts in the
staging tree, and does not hang forever. They do not prove filesystem
confinement: `tests/cim/test_cim_check_filesystem.py` shows that absolute, deep
relative and junction access all reach outside staging.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from change_integration_manager import (
    ChangeIntegrationManager,
    ChangeStatus,
    GitRepository,
    SqliteChangeStore,
)
from change_integration_manager.check_env import build_check_environment
from change_integration_manager.ports import AllowAllPolicy
from tests.cim.conftest import Repo, git
from tests.cim.test_cim_file_shapes import _capture, _submit


def _probe_names() -> str:
    code = (
        "import os,json;"
        "print(json.dumps({"
        "'names': sorted(os.environ),"
        "'flag': os.environ.get('CIM_TEST_BUILD_FLAG'),"
        "'marker': os.environ.get('ULTRON_CHECK_MARKER'),"
        "'secret': os.environ.get('CIM_TEST_SECRET_TOKEN')"
        "}))"
    )
    return f'"{sys.executable}" -c "{code}"'


def _service(
    repo: Repo,
    *,
    commands: list[str],
    timeout: float = 900.0,
    passthrough: tuple[str, ...] = (),
    staging_root: str = "",
) -> tuple[ChangeIntegrationManager, GitRepository]:
    repository = GitRepository(
        roots={"proj": str(repo.path)},
        staging_root=staging_root,
        check_timeout=timeout,
        check_env_passthrough=passthrough,
    )
    service = ChangeIntegrationManager(
        repository,
        SqliteChangeStore(":memory:"),
        check_commands=commands,
        require_checks=True,
        policy=AllowAllPolicy(),
    )
    return service, repository


def _edit_proposal(repo: Repo) -> tuple[str, list[str], str]:
    base = repo.head()

    def mutate() -> None:
        repo.write("app.py", "VALUE = 2\n")

    patch, files = _capture(repo, mutate)
    return base, files, patch


class TestEnvironmentBuilder:
    def test_windows_names_match_without_case(self) -> None:
        environment = build_check_environment(
            {
                "Path": "C:\\bin",
                "SystemRoot": "C:\\Windows",
                "USERPROFILE": "C:\\Users\\me",
            },
            platform="nt",
        )
        assert environment["Path"] == "C:\\bin"
        assert environment["SystemRoot"] == "C:\\Windows"
        assert environment["USERPROFILE"] == "C:\\Users\\me"

    def test_posix_names_are_case_sensitive(self) -> None:
        environment = build_check_environment(
            {"path": "/wrong", "HOME": "/home/me"}, platform="posix"
        )
        assert "path" not in environment
        assert environment["HOME"] == "/home/me"

    def test_a_secret_name_is_skipped_even_when_listed(self) -> None:
        environment = build_check_environment(
            {"MY_API_KEY": "x", "MY_SECRET": "y", "MY_VAR": "z"},
            passthrough=("MY_API_KEY", "MY_VAR"),
            platform="posix",
        )
        assert environment == {"MY_VAR": "z"}


class TestCheckEnvironment:
    def test_a_secret_in_the_server_environment_is_not_visible(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CIM_TEST_SECRET_TOKEN", "swordfish-do-not-leak-42")
        monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "another-secret-value")
        service, _ = _service(repo, commands=[_probe_names()])
        base, files, patch = _edit_proposal(repo)
        record = _submit(
            service, repo, change_id="change-env", base=base, files=files, patch=patch
        )
        assert record.status is ChangeStatus.INTEGRATED
        evidence = record.proposal.test_evidence[0]
        assert evidence.passed is True, evidence.output
        body = json.loads(evidence.output.strip().splitlines()[-1])
        assert "CIM_TEST_SECRET_TOKEN" not in body["names"]
        assert "OPENCODE_SERVER_PASSWORD" not in body["names"]
        assert body["secret"] is None
        assert "swordfish-do-not-leak-42" not in evidence.output
        assert "another-secret-value" not in evidence.output

    def test_system_essentials_are_visible(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, _ = _service(repo, commands=[_probe_names()])
        base, files, patch = _edit_proposal(repo)
        record = _submit(
            service, repo, change_id="change-path", base=base, files=files, patch=patch
        )
        body = json.loads(
            record.proposal.test_evidence[0].output.strip().splitlines()[-1]
        )
        assert "PATH" in body["names"]
        if sys.platform == "win32":
            assert "SYSTEMROOT" in body["names"]
            assert "TEMP" in body["names"]
        else:
            assert "HOME" in body["names"]

    def test_ultron_variables_are_visible(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ULTRON_CHECK_MARKER", "visible-marker")
        service, _ = _service(repo, commands=[_probe_names()])
        base, files, patch = _edit_proposal(repo)
        record = _submit(
            service, repo, change_id="change-ultron", base=base, files=files, patch=patch
        )
        body = json.loads(
            record.proposal.test_evidence[0].output.strip().splitlines()[-1]
        )
        assert body["marker"] == "visible-marker"

    def test_an_explicit_passthrough_is_visible_and_others_are_not(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CIM_TEST_BUILD_FLAG", "on")
        monkeypatch.setenv("CIM_TEST_UNLISTED_VAR", "hidden-value")
        service, _ = _service(
            repo, commands=[_probe_names()], passthrough=("CIM_TEST_BUILD_FLAG",)
        )
        base, files, patch = _edit_proposal(repo)
        record = _submit(
            service, repo, change_id="change-flag", base=base, files=files, patch=patch
        )
        body = json.loads(
            record.proposal.test_evidence[0].output.strip().splitlines()[-1]
        )
        assert body["flag"] == "on"
        assert "CIM_TEST_UNLISTED_VAR" not in body["names"]

    def test_a_secret_named_passthrough_is_still_refused(
        self, repo: Repo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CIM_TEST_API_KEY", "never-copy-this")
        service, _ = _service(
            repo, commands=[_probe_names()], passthrough=("CIM_TEST_API_KEY",)
        )
        base, files, patch = _edit_proposal(repo)
        record = _submit(
            service, repo, change_id="change-key", base=base, files=files, patch=patch
        )
        body = json.loads(
            record.proposal.test_evidence[0].output.strip().splitlines()[-1]
        )
        assert "CIM_TEST_API_KEY" not in body["names"]
        assert "never-copy-this" not in record.proposal.test_evidence[0].output


class TestCheckWorkingDirectory:
    def test_the_working_directory_is_the_staging_tree(self, repo: Repo) -> None:
        _, repository = _service(repo, commands=[])
        staging = repository.create_staging("proj", repo.head())
        try:
            evidence = repository.run_checks(
                staging, [f'"{sys.executable}" -c "import os;print(os.getcwd())"']
            )
            printed = evidence[0].output.strip().splitlines()[-1]
            assert Path(printed).resolve() == Path(staging).resolve()
        finally:
            repository.remove_staging(staging)

    def test_a_few_parent_levels_do_not_reach_the_source_checkout(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging"
        staging_root.mkdir()
        # A file that exists in the canonical checkout but nowhere near staging.
        sentinel = repo.path / "outside-sentinel.txt"
        sentinel.write_text("not for the check\n", encoding="utf-8")
        try:
            _, repository = _service(
                repo, commands=[], staging_root=str(staging_root)
            )
            staging = repository.create_staging("proj", repo.head())
            try:
                probe = (
                    f'"{sys.executable}" -c "'
                    "import pathlib;"
                    "parent = pathlib.Path('..');"
                    "print((parent/'outside-sentinel.txt').exists(), "
                    "(parent/'README.md').exists(), "
                    "pathlib.Path('app.py').exists())"
                    '"'
                )
                evidence = repository.run_checks(staging, [probe])
                printed = evidence[0].output.strip().splitlines()[-1].split()
                # A single `..` from staging does not reach the project files,
                # while the staging copy itself is there (app.py is part of it).
                # A deep constructed path does reach the checkout; see the
                # filesystem suite.
                assert printed == ["False", "False", "True"]
            finally:
                repository.remove_staging(staging)
        finally:
            sentinel.unlink()


class TestCheckTimeout:
    def test_a_hanging_check_fails_the_change_with_a_timeout_reason(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        staging_root = tmp_path / "staging-timeout"
        staging_root.mkdir()
        base = repo.head()
        sleep_command = (
            f'"{sys.executable}" -c "import time;time.sleep(30)"'
        )
        service, repository = _service(
            repo,
            commands=[sleep_command],
            timeout=1.0,
            staging_root=str(staging_root),
        )
        _, files, patch = _edit_proposal(repo)
        started = time.monotonic()
        record = _submit(
            service,
            repo,
            change_id="change-timeout",
            base=base,
            files=files,
            patch=patch,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 20, "the timeout must bound the check, not the test"
        assert record.status is ChangeStatus.FAILED
        assert "timed out" in record.reason
        assert sleep_command in record.reason
        # The canonical project and its files are untouched.
        assert repo.head() == base
        assert repo.read("app.py") == "VALUE = 1\n"
        assert git(repo.path, "status", "--porcelain") == ""
        # The staging worktree and its directory are gone.
        worktrees = git(repo.path, "worktree", "list", "--porcelain")
        assert worktrees.count("worktree ") == 1
        assert list(staging_root.iterdir()) == []
