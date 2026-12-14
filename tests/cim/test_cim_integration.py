"""End-to-end tests for the standalone CIM, using real temporary Git repos."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from change_integration_manager import (
    ChangeIntegrationManager,
    ChangeStatus,
    ConflictReport,
    DuplicateChange,
    GitRepository,
    InvalidProposal,
    InvalidTransition,
    ReviewVerdict,
    SqliteChangeStore,
)
from change_integration_manager.contracts import ChangeProposal
from change_integration_manager.ports import AllowAllPolicy
from tests.cim.conftest import Repo


def proposal(
    repo: Repo,
    *,
    change_id: str,
    path: str = "app.py",
    old: str | None = None,
    new: str,
    base: str | None = None,
    agent: str = "agent-a",
    workspace: str = "ws-a",
    summary: str = "",
) -> ChangeProposal:
    current = repo.read(path) if old is None else old
    return ChangeProposal.from_mapping(
        {
            "change_id": change_id,
            "project_id": "proj",
            "mission_id": "mission-1",
            "task_id": "task-1",
            "origin_agent_id": agent,
            "workspace_id": workspace,
            "base_revision": base or repo.head(),
            "changed_files": [path],
            "patch": _patch(path, current, new),
            "summary": summary or f"edit {path}",
            "acceptance_criteria": ["the file contains the new text"],
        }
    )


def _patch(path: str, old: str, new: str) -> str:
    import difflib

    diff = "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=3,
        )
    )
    return f"diff --git a/{path} b/{path}\n" + diff


class Dispatcher:
    def __init__(self, deliver: bool = True) -> None:
        self.requests = []
        self.deliver = deliver

    def request_revision(self, request):
        self.requests.append(request)
        return self.deliver


class Reviewer:
    def __init__(self, verdict: str = "pass") -> None:
        self.verdict = verdict
        self.requests = []

    def review(self, request):
        self.requests.append(request)
        return ReviewVerdict(
            verdict=self.verdict,
            findings=[]
            if self.verdict == "pass"
            else [
                {
                    "issue": "a caller was not updated",
                    "evidence": "src/a.py:10",
                    "severity": "medium",
                    "required_change": "update the caller",
                }
            ],
            summary=self.verdict,
            reviewer="test",
        )


class SlowChecks:
    """A check runner that changes the canonical project while it runs once."""

    def __init__(
        self, repo: Repo, *, pass_checks: bool = True, race: bool = True
    ) -> None:
        self.repo = repo
        self.pass_checks = pass_checks
        self.race = race
        self.seen = []

    def run(self, staging_path, commands):
        from change_integration_manager import TestEvidence

        self.seen.append(staging_path)
        if not self.pass_checks:
            return [TestEvidence(command="pytest", passed=False, summary="exit 1")]
        if self.race:
            self.race = False
            self.repo.write("concurrent.txt", "another agent got here first\n")
            self.repo.commit("concurrent change")
        return [TestEvidence(command="pytest", passed=True, summary="exit 0")]


def build(
    repo: Repo,
    *,
    checks=None,
    check_commands=(),
    require_checks: bool = False,
    require_review: bool = False,
    reviewer=None,
    dispatcher=None,
    policy=None,
    store=None,
    max_revision_attempts: int = 3,
    allow_unverified_checks: bool = True,
):
    store = store or SqliteChangeStore(":memory:")
    repository = GitRepository(roots={"proj": str(repo.path)})
    service = ChangeIntegrationManager(
        repository,
        store,
        checks=checks,
        check_commands=check_commands,
        require_checks=require_checks,
        require_review=require_review,
        reviewer=reviewer,
        dispatcher=dispatcher,
        policy=policy or AllowAllPolicy(),
        max_revision_attempts=max_revision_attempts,
        allow_unverified_checks=allow_unverified_checks,
    )
    return service, store, repository


class TestSubmission:
    def test_a_valid_proposal_is_stored_and_audited(self, repo: Repo) -> None:
        service, store, _ = build(repo)
        record = service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        assert record.status is ChangeStatus.QUEUED
        assert service.get("change-1").proposal.summary == "edit app.py"
        events = [item["event"] for item in service.audit("change-1")]
        assert "submitted" in events
        assert store.counts() == {"queued": 1}

    def test_a_duplicate_change_id_is_refused(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        with pytest.raises(DuplicateChange):
            service.submit(proposal(repo, change_id="change-1", new="VALUE = 3\n"))

    def test_a_malformed_proposal_is_refused(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        with pytest.raises(InvalidProposal):
            service.submit({"change_id": "change-1", "project_id": "proj"})

    def test_an_unauthorized_path_is_refused(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        payload = proposal(repo, change_id="change-1", new="X = 1\n").to_dict()
        payload["changed_files"] = ["../escape.py"]
        with pytest.raises(InvalidProposal):
            service.submit(payload)

    def test_the_same_patch_twice_is_refused(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        first = proposal(repo, change_id="change-1", new="VALUE = 2\n")
        service.submit(first)
        service.process_queue("proj")
        assert service.get("change-1").status is ChangeStatus.INTEGRATED
        second = dict(first.to_dict(), change_id="change-2")
        with pytest.raises(DuplicateChange):
            service.submit(second)


class TestAutomaticIntegration:
    def test_two_changes_to_different_files_integrate(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        head = repo.head()
        service.submit(
            proposal(
                repo, change_id="change-1", path="app.py", new="VALUE = 2\n", base=head
            )
        )
        service.submit(
            proposal(
                repo,
                change_id="change-2",
                path="docs.md",
                new="# Docs\n\nsecond\n",
                base=head,
            )
        )
        results = service.process_queue("proj")
        assert [item.status for item in results] == [
            ChangeStatus.INTEGRATED,
            ChangeStatus.INTEGRATED,
        ]
        assert repo.read("app.py") == "VALUE = 2\n"
        assert "second" in repo.read("docs.md")
        assert repo.head() != head

    def test_two_non_overlapping_hunks_in_one_file_merge(self, repo: Repo) -> None:
        repo.write(
            "app.py", "".join(f"LINE_{index} = {index}\n" for index in range(1, 21))
        )
        repo.commit("twenty lines")
        base = repo.head()
        old = repo.read("app.py")
        first = old.replace("LINE_3 = 3", "LINE_3 = 'three'")
        second = old.replace("LINE_18 = 18", "LINE_18 = 'eighteen'")
        service, _, _ = build(repo)
        service.submit(
            proposal(repo, change_id="change-1", old=old, new=first, base=base)
        )
        service.submit(
            proposal(repo, change_id="change-2", old=old, new=second, base=base)
        )
        results = service.process_queue("proj")
        assert all(item.status is ChangeStatus.INTEGRATED for item in results), results
        merged = repo.read("app.py")
        assert "LINE_3 = 'three'" in merged
        assert "LINE_18 = 'eighteen'" in merged

    def test_a_stale_base_still_integrates_when_the_merge_is_clean(
        self, repo: Repo
    ) -> None:
        base = repo.head()
        repo.write("unrelated.md", "moved on\n")
        repo.commit("another change")
        service, _, _ = build(repo)
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.INTEGRATED
        assert results[0].stale is True
        assert repo.read("app.py") == "VALUE = 2\n"

    def test_the_accepted_tree_must_be_clean(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        repo.write("app.py", "VALUE = 99\n")
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.FAILED
        assert "uncommitted" in results[0].reason


class TestConflictAndRevision:
    def test_overlapping_changes_conflict_and_keep_the_accepted_state(
        self, repo: Repo
    ) -> None:
        base = repo.head()
        dispatcher = Dispatcher()
        service, _, _ = build(repo, dispatcher=dispatcher)
        service.submit(
            proposal(
                repo, change_id="change-1", new="VALUE = 2\n", base=base, agent="a"
            )
        )
        service.submit(
            proposal(
                repo, change_id="change-2", new="VALUE = 3\n", base=base, agent="b"
            )
        )
        first, second = service.process_queue("proj")
        assert first.status is ChangeStatus.INTEGRATED
        assert second.status is ChangeStatus.REVISION_REQUESTED
        assert repo.read("app.py") == "VALUE = 2\n"
        assert len(dispatcher.requests) == 1
        request = dispatcher.requests[0]
        assert request.change_id == "change-2"
        assert request.origin_agent_id == "b"
        assert request.attempt == 1
        assert request.base_revision == repo.head()
        assert "conflict" in request.instructions.lower()
        record = service.get("change-2")
        assert record.conflict.files == ["app.py"]
        assert record.status is ChangeStatus.REVISION_REQUESTED

    def test_a_conflict_leaves_the_accepted_tree_unchanged(self, repo: Repo) -> None:
        base = repo.head()
        service, _, _ = build(repo, dispatcher=Dispatcher())
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        service.submit(
            proposal(repo, change_id="change-2", new="VALUE = 3\n", base=base)
        )
        service.process_queue("proj")
        before = repo.head()
        service.process_queue("proj")
        assert repo.head() == before
        assert repo.read("app.py") == "VALUE = 2\n"
        assert not (repo.path / "app.py").read_text().startswith("<<<<<<<")

    def test_a_staging_tree_is_removed_after_a_conflict(self, repo: Repo) -> None:
        base = repo.head()
        service, _, repository = build(repo, dispatcher=Dispatcher())
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        service.submit(
            proposal(repo, change_id="change-2", new="VALUE = 4\n", base=base)
        )
        service.process_queue("proj")
        worktrees = (
            __import__("subprocess")
            .run(
                ["git", "worktree", "list", "--porcelain"],
                cwd=repo.path,
                capture_output=True,
                text=True,
                check=True,
            )
            .stdout
        )
        assert worktrees.count("worktree ") == 1

    def test_a_revision_is_accepted_only_from_the_latest_base(self, repo: Repo) -> None:
        base = repo.head()
        service, _, _ = build(repo, dispatcher=Dispatcher())
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        service.submit(
            proposal(repo, change_id="change-2", new="VALUE = 3\n", base=base)
        )
        service.process_queue("proj")
        stale_revision = proposal(
            repo, change_id="change-2", new="VALUE = 5\n", base=base
        )
        with pytest.raises(InvalidProposal):
            service.submit_revision("change-2", stale_revision)
        fresh = proposal(repo, change_id="change-2", new="VALUE = 6\n")
        record = service.submit_revision("change-2", fresh)
        assert record.status is ChangeStatus.QUEUED
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.INTEGRATED
        assert repo.read("app.py") == "VALUE = 6\n"

    def test_an_unchanged_revision_is_refused(self, repo: Repo) -> None:
        base = repo.head()
        service, _, _ = build(repo, dispatcher=Dispatcher())
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        losing = proposal(repo, change_id="change-2", new="VALUE = 3\n", base=base)
        service.submit(losing)
        service.process_queue("proj")
        assert service.get("change-2").status is ChangeStatus.REVISION_REQUESTED
        same = dict(losing.to_dict(), base_revision=repo.head())
        with pytest.raises(InvalidProposal):
            service.submit_revision("change-2", same)

    def test_revision_attempts_are_capped_and_escalate(self, repo: Repo) -> None:
        reviewer = Reviewer("revise")
        dispatcher = Dispatcher()
        service, _, _ = build(
            repo,
            require_review=True,
            reviewer=reviewer,
            dispatcher=dispatcher,
            max_revision_attempts=1,
        )
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        service.process_queue("proj")
        assert service.get("change-1").status is ChangeStatus.REVISION_REQUESTED
        assert len(dispatcher.requests) == 1
        revised = proposal(
            repo, change_id="change-1", old="VALUE = 1\n", new="VALUE = 8\n"
        )
        service.submit_revision("change-1", revised)
        service.process_queue("proj")
        record = service.get("change-1")
        assert record.status is ChangeStatus.ESCALATED
        assert len(dispatcher.requests) == 1

    def test_a_revision_cannot_change_its_mission_or_agent(self, repo: Repo) -> None:
        base = repo.head()
        service, _, _ = build(repo, dispatcher=Dispatcher())
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        service.submit(
            proposal(repo, change_id="change-2", new="VALUE = 3\n", base=base)
        )
        service.process_queue("proj")
        other = proposal(
            repo, change_id="change-2", new="VALUE = 4\n", agent="impostor"
        )
        with pytest.raises(InvalidProposal):
            service.submit_revision("change-2", other)

    def test_an_undeliverable_revision_is_escalated(self, repo: Repo) -> None:
        base = repo.head()
        service, _, _ = build(repo, dispatcher=Dispatcher(deliver=False))
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        service.submit(
            proposal(repo, change_id="change-2", new="VALUE = 3\n", base=base)
        )
        service.process_queue("proj")
        assert service.get("change-2").status is ChangeStatus.ESCALATED


class TestGates:
    def test_failing_checks_block_integration(self, repo: Repo) -> None:
        service, _, _ = build(
            repo,
            checks=SlowChecks(repo, pass_checks=False),
            check_commands=["pytest -q"],
            require_checks=True,
        )
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        before = repo.head()
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.FAILED
        assert "checks failed" in results[0].reason
        assert repo.head() == before
        assert repo.read("app.py") == "VALUE = 1\n"

    def test_missing_checks_are_refused_unless_allowed(self, repo: Repo) -> None:
        service, _, _ = build(repo, require_checks=True, allow_unverified_checks=False)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.FAILED
        assert "no checks" in results[0].reason

    def test_a_review_must_pass_before_integration(self, repo: Repo) -> None:
        reviewer = Reviewer("pass")
        dispatcher = Dispatcher()
        service, _, _ = build(
            repo, require_review=True, reviewer=reviewer, dispatcher=dispatcher
        )
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.INTEGRATED
        assert reviewer.requests[0].diff
        assert results[0].review is not None
        assert results[0].review.passed

    def test_a_revise_verdict_returns_the_change_to_its_agent(self, repo: Repo) -> None:
        reviewer = Reviewer("revise")
        dispatcher = Dispatcher()
        service, _, _ = build(
            repo, require_review=True, reviewer=reviewer, dispatcher=dispatcher
        )
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        before = repo.head()
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.REVISION_REQUESTED
        assert repo.head() == before
        assert dispatcher.requests[0].change_id == "change-1"
        assert "reviewer" in dispatcher.requests[0].instructions.lower()

    def test_a_missing_reviewer_cannot_pass(self, repo: Repo) -> None:
        service, _, _ = build(repo, require_review=True, allow_unverified_checks=False)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.ESCALATED

    def test_policy_can_refuse_a_change(self, repo: Repo) -> None:
        class Deny:
            def allow_change(self, record):
                return False, "policy says no"

        service, _, _ = build(repo, policy=Deny())
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.REJECTED
        assert repo.read("app.py") == "VALUE = 1\n"


class TestRevisionControlSafety:
    def test_the_revision_is_rechecked_before_the_commit(self, repo: Repo) -> None:
        service, _, _ = build(
            repo,
            checks=SlowChecks(repo, pass_checks=True),
            check_commands=["pytest -q"],
            require_checks=True,
        )
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        results = service.process_queue("proj", limit=1)
        assert results[0].status is ChangeStatus.QUEUED
        assert repo.read("app.py") == "VALUE = 1\n"
        assert repo.read("concurrent.txt") == "another agent got here first\n"
        # The retry then integrates against the new head.
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.INTEGRATED
        assert repo.read("app.py") == "VALUE = 2\n"

    def test_cancel_stops_a_queued_change(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        assert service.cancel("change-1") is True
        assert service.get("change-1").status is ChangeStatus.CANCELLED
        assert service.process_queue("proj") == []
        assert repo.read("app.py") == "VALUE = 1\n"

    def test_a_terminal_change_cannot_be_cancelled_again(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        service.process_queue("proj")
        assert service.cancel("change-1") is False

    def test_revert_restores_the_previous_content(self, repo: Repo) -> None:
        service, _, repository = build(repo)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        results = service.process_queue("proj")
        revision = results[0].revision
        assert repo.read("app.py") == "VALUE = 2\n"
        repository.revert("proj", revision, "undo")
        assert repo.read("app.py") == "VALUE = 1\n"


class TestConcurrencyAndRecovery:
    def test_two_changes_integrate_under_concurrent_processing(
        self, repo: Repo
    ) -> None:
        service, _, _ = build(repo)
        head = repo.head()
        service.submit(
            proposal(
                repo, change_id="change-1", path="app.py", new="VALUE = 2\n", base=head
            )
        )
        service.submit(
            proposal(
                repo,
                change_id="change-2",
                path="docs.md",
                new="# Docs\n\nthird\n",
                base=head,
            )
        )
        errors: list[BaseException] = []

        def drain() -> None:
            try:
                for _ in range(5):
                    service.process_queue("proj")
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=drain) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not errors, errors
        assert service.get("change-1").status is ChangeStatus.INTEGRATED
        assert service.get("change-2").status is ChangeStatus.INTEGRATED
        assert repo.read("app.py") == "VALUE = 2\n"
        assert "third" in repo.read("docs.md")

    def test_unrelated_projects_integrate_independently(
        self, repo: Repo, other_repo: Repo
    ) -> None:
        store = SqliteChangeStore(":memory:")
        repository = GitRepository(
            roots={"proj": str(repo.path), "other": str(other_repo.path)}
        )
        service = ChangeIntegrationManager(
            repository,
            store,
            require_checks=False,
            allow_unverified_checks=True,
        )
        first = proposal(repo, change_id="change-1", new="VALUE = 2\n")
        second = ChangeProposal.from_mapping(
            {
                **proposal(repo, change_id="change-x", new="VALUE = 9\n").to_dict(),
                "change_id": "change-2",
                "project_id": "other",
                "base_revision": other_repo.head(),
                "changed_files": ["main.c"],
                "patch": _patch(
                    "main.c",
                    "int main(void) { return 0; }\n",
                    "int main(void) { return 1; }\n",
                ),
            }
        )
        service.submit(first)
        service.submit(second)
        results = {}
        threads = [
            threading.Thread(
                target=lambda pid=pid: results.setdefault(
                    pid, service.process_queue(pid)
                )
            )
            for pid in ("proj", "other")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert results["proj"][0].status is ChangeStatus.INTEGRATED
        assert results["other"][0].status is ChangeStatus.INTEGRATED
        assert repo.read("app.py") == "VALUE = 2\n"
        assert "return 1" in other_repo.read("main.c")

    def test_records_and_audit_survive_a_restart(
        self, repo: Repo, tmp_path: Path
    ) -> None:
        database = tmp_path / "cim.db"
        service, store, _ = build(repo, store=SqliteChangeStore(str(database)))
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        service.process_queue("proj")
        store.close()
        reopened = SqliteChangeStore(str(database))
        service2, _, _ = build(repo, store=reopened)
        assert service2.get("change-1").status is ChangeStatus.INTEGRATED
        events = [item["event"] for item in service2.audit("change-1")]
        assert "submitted" in events and "integrated" in events
        reopened.close()

    def test_an_unfinished_integration_is_requeued(self, repo: Repo) -> None:
        service, store, _ = build(repo)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        claimed = store.claim_next("proj", worker_id="crashy")
        assert claimed.status is ChangeStatus.CHECKING
        recovered = service.recover()
        assert [item.change_id for item in recovered] == ["change-1"]
        assert service.get("change-1").status is ChangeStatus.QUEUED
        results = service.process_queue("proj")
        assert results[0].status is ChangeStatus.INTEGRATED

    def test_status_reports_the_queue(self, repo: Repo) -> None:
        base = repo.head()
        service, _, _ = build(repo, dispatcher=Dispatcher())
        service.submit(
            proposal(repo, change_id="change-1", new="VALUE = 2\n", base=base)
        )
        service.submit(
            proposal(repo, change_id="change-2", new="VALUE = 3\n", base=base)
        )
        service.process_queue("proj")
        status = service.status("proj")
        assert status["counts"]["integrated"] == 1
        assert status["counts"]["revision_requested"] == 1
        assert status["conflicted"][0]["change_id"] == "change-2"
        assert status["head"] == repo.head()

    def test_unknown_change_raises(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        with pytest.raises(Exception) as error:
            service.get("change-missing")
        assert "change-missing" in str(error.value)

    def test_process_queue_is_empty_for_an_unknown_project(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        assert service.process_queue("proj") == []
        assert service.process_queue("proj") == []

    def test_request_revision_needs_an_eligible_change(self, repo: Repo) -> None:
        service, _, _ = build(repo)
        service.submit(proposal(repo, change_id="change-1", new="VALUE = 2\n"))
        with pytest.raises(InvalidTransition):
            service.request_revision("change-1", ConflictReport(files=["app.py"]))
