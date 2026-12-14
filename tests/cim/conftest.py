"""Fixtures for the standalone CIM tests.

These tests need only git and the CIM package. They never import ultron and
never call a model provider.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

GIT_ENV = {
    "GIT_AUTHOR_NAME": "CIM Test",
    "GIT_AUTHOR_EMAIL": "cim-test@example.invalid",
    "GIT_COMMITTER_NAME": "CIM Test",
    "GIT_COMMITTER_EMAIL": "cim-test@example.invalid",
}


def git(path: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
        env={**dict(__import__("os").environ), **GIT_ENV},
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {completed.stderr}{completed.stdout}"
        )
    return completed.stdout.strip()


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.name", "CIM Test")
        git(path, "config", "user.email", "cim-test@example.invalid")
        git(path, "config", "commit.gpgsign", "false")
        # A patch with LF endings must match the working tree on Windows too.
        git(path, "config", "core.autocrlf", "false")
        (path / ".gitattributes").write_bytes(b"* text=auto eol=lf\n")

    def write(self, rel: str, text: str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def read(self, rel: str) -> str:
        return (self.path / rel).read_text(encoding="utf-8")

    def commit(self, message: str = "commit") -> str:
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", message)
        return self.head()

    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD")

    def files(self) -> list[str]:
        return git(self.path, "ls-files").splitlines()


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    project = Repo(tmp_path / "project")
    project.write("app.py", "VALUE = 1\n")
    project.write("docs.md", "# Docs\n\nfirst\n")
    project.commit("initial")
    return project


@pytest.fixture
def other_repo(tmp_path: Path) -> Repo:
    project = Repo(tmp_path / "other")
    project.write("main.c", "int main(void) { return 0; }\n")
    project.commit("initial")
    return project
