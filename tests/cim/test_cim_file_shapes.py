"""Integration safety for file shapes: delete, rename and binary content."""

from __future__ import annotations

from pathlib import Path

from change_integration_manager import (
    ChangeIntegrationManager,
    ChangeProposal,
    GitRepository,
    SqliteChangeStore,
)
from change_integration_manager.ports import AllowAllPolicy
from tests.cim.conftest import Repo, git
from tests.cim.test_cim_integration import Dispatcher


def _capture(repo: Repo, mutate) -> tuple[str, list[str]]:
    """Make a working-tree change, capture its diff, then restore the repo."""
    base = repo.head()
    mutate()
    patch = git(repo.path, "diff", "-M", "--no-color", "--no-ext-diff", base, "--")
    # The git helper strips output; a unified diff must end with a newline.
    patch = patch + ("\n" if patch and not patch.endswith("\n") else "")
    files = git(repo.path, "diff", "-M", "--name-only", base, "--").splitlines()
    # A rename is staged by ``git mv``, so restore the exact base state.
    git(repo.path, "reset", "-q", "--hard", base)
    git(repo.path, "clean", "-fdq")
    return patch, [item for item in files if item]


def _build(repo: Repo, dispatcher=None):
    store = SqliteChangeStore(":memory:")
    repository = GitRepository(roots={"proj": str(repo.path)})
    service = ChangeIntegrationManager(
        repository,
        store,
        dispatcher=dispatcher,
        policy=AllowAllPolicy(),
        allow_unverified_checks=True,
    )
    return service, repository


def _submit(service, repo, *, change_id: str, base: str, files, patch: str):
    record = service.submit(
        ChangeProposal.from_mapping(
            {
                "change_id": change_id,
                "project_id": "proj",
                "mission_id": "mission-1",
                "origin_agent_id": "agent-a",
                "workspace_id": "ws-a",
                "base_revision": base,
                "changed_files": files,
                "patch": patch,
                "summary": f"{change_id}",
            }
        )
    )
    service.process_queue("proj", limit=5)
    return service.get(record.change_id)


class TestFileShapes:
    def test_check_artifacts_are_not_committed(self, repo: Repo) -> None:
        repository = GitRepository(roots={"proj": str(repo.path)})
        staging = Path(repository.create_staging("proj", repo.head()))
        (staging / "new.txt").write_text("hello\n", encoding="utf-8")
        (staging / "__pycache__").mkdir()
        (staging / "__pycache__" / "test_app.cpython-311.pyc").write_bytes(
            b"\x00\x01\xffbinary"
        )
        (staging / ".pytest_cache").mkdir()
        (staging / ".pytest_cache" / "README.md").write_text(
            "cache\n", encoding="utf-8"
        )
        try:
            revision = repository.commit(str(staging), "Integrate new.txt")
        finally:
            repository.remove_staging(str(staging))
        committed = git(
            repo.path, "show", "--name-only", "--format=", revision
        ).splitlines()
        assert [item.strip() for item in committed if item.strip()] == ["new.txt"]
        assert not any("__pycache__" in item for item in committed)
        assert not any("pytest_cache" in item for item in committed)

    def test_a_deleted_file_is_integrated(self, repo: Repo) -> None:
        base = repo.head()

        def mutate() -> None:
            (repo.path / "docs.md").unlink()

        patch, files = _capture(repo, mutate)
        assert files == ["docs.md"]
        service, _ = _build(repo)
        record = _submit(
            service, repo, change_id="change-delete", base=base, files=files, patch=patch
        )
        assert record.status.value == "integrated"
        assert not (repo.path / "docs.md").exists()
        assert git(repo.path, "status", "--porcelain") == ""
        assert repo.head() == record.integration_revision

    def test_a_renamed_file_is_integrated_without_losing_content(
        self, repo: Repo
    ) -> None:
        base = repo.head()

        def mutate() -> None:
            git(repo.path, "mv", "docs.md", "guide.md")

        patch, files = _capture(repo, mutate)
        assert "guide.md" in files
        service, _ = _build(repo)
        record = _submit(
            service, repo, change_id="change-rename", base=base, files=files, patch=patch
        )
        assert record.status.value == "integrated"
        assert (repo.path / "guide.md").exists()
        assert not (repo.path / "docs.md").exists()
        assert repo.read("guide.md") == "# Docs\n\nfirst\n"
        assert git(repo.path, "status", "--porcelain") == ""

    def test_binary_content_fails_without_touching_the_project(
        self, repo: Repo
    ) -> None:
        base = repo.head()
        (repo.path / "image.bin").write_bytes(b"\x00\x01\x02binary\x00")
        repo.commit("add binary")
        base = repo.head()

        def mutate() -> None:
            (repo.path / "image.bin").write_bytes(b"\x00\x01\x02changed\x00")

        patch, files = _capture(repo, mutate)
        assert "Binary files" in patch
        dispatcher = Dispatcher()
        service, _ = _build(repo, dispatcher=dispatcher)
        record = _submit(
            service, repo, change_id="change-binary", base=base, files=files, patch=patch
        )
        # The text contract cannot carry binary content, so integration must
        # fail cleanly and keep the accepted tree exactly as it was.
        assert record.status.value in {"conflicted", "revision_requested", "failed"}
        assert repo.head() == base
        assert (repo.path / "image.bin").read_bytes() == b"\x00\x01\x02binary\x00"
        assert git(repo.path, "status", "--porcelain") == ""

    def test_a_patch_for_a_missing_base_is_refused(self, repo: Repo) -> None:
        service, _repository = _build(repo)
        head = repo.head()
        patch = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 1\n"
            "+VALUE = 2\n"
        )
        record = _submit(
            service,
            repo,
            change_id="change-bad-base",
            base="0" * 40,
            files=["app.py"],
            patch=patch,
        )
        assert record.status.value == "failed"
        assert repo.read("app.py") == "VALUE = 1\n"
        assert repo.head() == head
        assert git(repo.path, "status", "--porcelain") == ""

    def test_a_check_fails_the_change_and_keeps_the_project(
        self, repo: Repo
    ) -> None:
        base = repo.head()

        def mutate() -> None:
            repo.write("app.py", "VALUE = 2\n")

        patch, files = _capture(repo, mutate)
        store = SqliteChangeStore(":memory:")
        service = ChangeIntegrationManager(
            GitRepository(roots={"proj": str(repo.path)}),
            store,
            check_commands=["exit 1"],
            require_checks=True,
            policy=AllowAllPolicy(),
        )
        record = _submit(
            service, repo, change_id="change-failing-check", base=base, files=files, patch=patch
        )
        assert record.status.value == "failed"
        assert repo.read("app.py") == "VALUE = 1\n"
        assert repo.head() == base
        assert git(repo.path, "status", "--porcelain") == ""
