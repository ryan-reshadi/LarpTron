"""Contract and transition tests for the standalone CIM."""

from __future__ import annotations

import pytest

from change_integration_manager import (
    ChangeProposal,
    ChangeRecord,
    ChangeStatus,
    ConflictReport,
    InvalidProposal,
    InvalidTransition,
    affected_paths,
    ensure_transition,
    new_change_id,
    propose_patch,
    validate_path,
)


class TestPaths:
    @pytest.mark.parametrize(
        "path",
        ["src/app.py", "tests/test_x.py", "a/b/c/d.txt"],
    )
    def test_relative_paths_are_accepted(self, path: str) -> None:
        assert validate_path(path) == path

    @pytest.mark.parametrize(
        "path",
        [
            "/etc/passwd",
            "C:/Windows/system32",
            "../outside.txt",
            "src/../../outside.txt",
            ".env",
            "config/cloud-keys.env",
            ".ssh/id_rsa",
            ".git/config",
            "node_modules/pkg/index.js",
            "src\\windows\\path.py",
            "",
        ],
    )
    def test_unsafe_paths_are_refused(self, path: str) -> None:
        with pytest.raises(InvalidProposal):
            validate_path(path)

    def test_patch_paths_are_found_and_checked(self) -> None:
        patch = (
            "diff --git a/src/a.py b/src/a.py\n"
            "--- a/src/a.py\n"
            "+++ b/src/a.py\n"
            "@@ -1 +1 @@\n-old\n+new\n"
        )
        assert affected_paths(patch) == ["src/a.py"]

    def test_patch_without_files_is_refused(self) -> None:
        with pytest.raises(InvalidProposal):
            affected_paths("not a patch at all")

    def test_patch_that_names_a_secret_is_refused(self) -> None:
        patch = (
            "diff --git a/.env b/.env\n"
            "--- a/.env\n"
            "+++ b/.env\n"
            "@@ -1 +1 @@\n-A=1\n+A=2\n"
        )
        with pytest.raises(InvalidProposal):
            affected_paths(patch)


class TestProposalValidation:
    def _proposal(self, **overrides):
        base = dict(
            change_id=new_change_id(),
            project_id="proj",
            mission_id="mission-1",
            agent_id="implementer",
            workspace_id="ws-1",
            base_revision="a" * 40,
            path="src/a.py",
            old="one\n",
            new="two\n",
            summary="change it",
        )
        base.update(overrides)
        return propose_patch(**base)

    def test_a_declared_patch_is_valid(self) -> None:
        proposal = self._proposal()
        assert proposal.changed_files == ["src/a.py"]
        assert proposal.base_revision == "a" * 40

    def test_declared_files_must_match_the_patch(self) -> None:
        proposal = self._proposal()
        proposal.changed_files = ["src/other.py"]
        with pytest.raises(InvalidProposal):
            proposal.validate()

    def test_a_patch_that_touches_an_undeclared_file_is_refused(self) -> None:
        proposal = self._proposal()
        proposal.changed_files = ["src/a.py"]
        proposal.patch += (
            "diff --git a/src/b.py b/src/b.py\n"
            "--- a/src/b.py\n"
            "+++ b/src/b.py\n"
            "@@ -1 +1 @@\n-x\n+y\n"
        )
        with pytest.raises(InvalidProposal):
            proposal.validate()

    def test_an_unparsable_base_revision_is_refused(self) -> None:
        with pytest.raises(InvalidProposal):
            self._proposal(base_revision="not a revision")

    def test_from_mapping_applies_the_same_rules(self) -> None:
        payload = self._proposal().to_dict()
        payload["patch"] = payload["patch"]
        record = ChangeProposal.from_mapping(payload)
        assert record.change_id == payload["change_id"]

    def test_unknown_schema_is_refused(self) -> None:
        payload = self._proposal().to_dict()
        payload["schema"] = "cim.change.v99"
        with pytest.raises(InvalidProposal):
            ChangeProposal.from_mapping(payload)


class TestLifecycle:
    def test_happy_path_transitions_are_allowed(self) -> None:
        path = [
            ChangeStatus.QUEUED,
            ChangeStatus.CHECKING,
            ChangeStatus.AUTO_MERGE_READY,
            ChangeStatus.TESTING,
            ChangeStatus.INTEGRATING,
            ChangeStatus.INTEGRATED,
        ]
        for current, target in zip(path, path[1:]):
            ensure_transition(current, target)

    def test_integrated_is_terminal(self) -> None:
        with pytest.raises(InvalidTransition):
            ensure_transition(ChangeStatus.INTEGRATED, ChangeStatus.QUEUED)

    def test_revision_loop_transitions_are_allowed(self) -> None:
        path = [
            ChangeStatus.CHECKING,
            ChangeStatus.CONFLICTED,
            ChangeStatus.REVISION_REQUESTED,
            ChangeStatus.REVISION_IN_PROGRESS,
            ChangeStatus.QUEUED,
        ]
        for current, target in zip(path, path[1:]):
            ensure_transition(current, target)

    def test_status_is_not_settable_out_of_order(self) -> None:
        with pytest.raises(InvalidTransition):
            ensure_transition(ChangeStatus.QUEUED, ChangeStatus.INTEGRATED)

    def test_record_round_trip_keeps_patch_and_status(self) -> None:
        proposal = propose_patch(
            change_id=new_change_id(),
            project_id="proj",
            mission_id="m-1",
            agent_id="agent",
            workspace_id="ws",
            base_revision="b" * 40,
            path="src/a.py",
            old="one\n",
            new="two\n",
        )
        record = ChangeRecord(proposal=proposal, status=ChangeStatus.CONFLICTED)
        record.conflict = ConflictReport(files=["src/a.py"], hunks=["line 1"])
        payload = dict(record.to_dict(), patch=record.proposal.patch)
        restored = ChangeRecord.from_dict(payload)
        assert restored.status is ChangeStatus.CONFLICTED
        assert restored.conflict.files == ["src/a.py"]
        assert restored.proposal.patch == record.proposal.patch
