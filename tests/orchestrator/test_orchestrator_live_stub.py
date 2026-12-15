"""Real missions through the real OpenCode HTTP adapter.

A local stub server speaks the documented OpenCode routes. Everything else is
production code: the adapter, scheduler, Git worktrees, CIM, checks, review and
acceptance. Only the model is scripted.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from change_integration_manager import InvalidProposal
from tests.orchestrator.conftest import Project
from tests.orchestrator.stub_opencode import (
    StubCall,
    StubOpenCode,
    write_in_workspace,
)
from ultron.orchestrator import Orchestrator, OrchestratorConfig


def _models_file(tmp_path: Path) -> Path:
    path = tmp_path / "models.json"
    path.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "provider": "opencode",
                        "model": "free-model-1",
                        "cost_class": "free",
                        "source": "stub-opencode",
                        "tools": True,
                        "streaming": True,
                        "context_size": 200000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


def _config(tmp_path: Path, base_url: str) -> OrchestratorConfig:
    config = OrchestratorConfig(
        db_path=str(tmp_path / "orchestrator.db"),
        workspace_root=str(tmp_path / "workspaces"),
        project_root=str(tmp_path),
        models_path=str(_models_file(tmp_path)),
        runtime="opencode",
        opencode_base_url=base_url,
        opencode_start_server=False,
        project_checks=[f'"{sys.executable}" -c "pass"'],
        require_review=True,
        session_timeout=60.0,
        lane_poll_seconds=0.01,
        max_conflict_revisions=2,
    )
    config.validate()
    return config


def _drain(orchestrator: Orchestrator, rounds: int = 40) -> list[dict]:
    seen: list[dict] = []
    for _ in range(rounds):
        batch = orchestrator.scheduler.drain(limit=200)
        seen.extend(batch)
        if not batch:
            break
    return seen


def _review_pass() -> str:
    return json.dumps(
        {
            "verdict": "pass",
            "findings": [],
            "summary": "the change matches the request",
            "executive_summary": (
                "Created the requested file and verified it matches "
                "the acceptance criteria."
            ),
        }
    )


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "stub-password")
    server = StubOpenCode(password="stub-password")
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def live(tmp_path: Path, project: Project, stub: StubOpenCode):
    orchestrator = Orchestrator(_config(tmp_path, stub.url))
    try:
        yield orchestrator
    finally:
        orchestrator.stop(timeout=5)
        orchestrator.cim.store.close()
        orchestrator.store.close()


class TestHappyPath:
    def test_a_real_mission_is_accepted(
        self, live: Orchestrator, project: Project, stub: StubOpenCode
    ) -> None:
        stub.on(
            "implementer",
            lambda call: (
                write_in_workspace(call, "greet.txt", "hello from opencode\n"),
                "Created greet.txt with a greeting.",
            )[1],
        )
        stub.script("reviewer", _review_pass())
        created = live.create_mission(
            "Add a greeting file",
            project_path=str(project.path),
            plan=["Add greet.txt"],
            acceptance_criteria=["greet.txt exists"],
        )
        _drain(live)
        mission = live.store.require_mission(created["mission_id"])
        assert mission.state == "accepted", mission.blocked_reason
        assert project.read("greet.txt") == "hello from opencode\n"
        assert project.is_clean() is True
        assert project.head() == mission.result["integration_revision"]
        detail = live.mission_detail(mission.mission_id)
        assert detail["changes"][0]["status"] == "integrated"
        assert all(check["passed"] for check in mission.result["checks"])
        # These are real sessions of the OpenCode runtime, not a fake.
        assert {row["runtime"] for row in detail["sessions"]} == {"opencode"}
        events = {row["event_type"] for row in detail["audit"]}
        assert {
            "workspace_created",
            "change_submitted",
            "change_integrated",
            "review_completed",
            "acceptance_checked",
            "mission_accepted",
        } <= events
        # The real adapter talked to the stub over HTTP, per role.
        assert [call.role for call in stub.calls] == ["implementer", "reviewer"]
        assert len(stub.sessions) == 2
        assert stub.unscripted == []

    def test_a_message_drives_the_same_pipeline(
        self, live: Orchestrator, project: Project, stub: StubOpenCode
    ) -> None:
        stub.script(
            "supervisor",
            json.dumps(
                {
                    "schema": "openultron.proposal.v1",
                    "operation": "create_mission",
                    "mission": {
                        "goal": "Add a notes file",
                        "plan": [{"title": "Add notes.txt"}],
                        "acceptance_criteria": ["notes.txt exists"],
                    },
                }
            ),
        )
        stub.on(
            "implementer",
            lambda call: (
                write_in_workspace(call, "notes.txt", "notes\n"),
                "Created notes.txt.",
            )[1],
        )
        stub.script("reviewer", _review_pass())
        conversation = live.start_conversation("live", str(project.path))
        live.say(conversation["conversation_id"], "Add a notes file to the project")
        _drain(live)
        missions = live.store.list_missions(limit=5)
        assert len(missions) == 1
        mission = missions[0]
        assert mission.state == "accepted", mission.blocked_reason
        assert project.read("notes.txt") == "notes\n"
        assert project.is_clean() is True
        messages = live.store.list_messages(conversation["conversation_id"])
        assert [row.state for row in messages if row.role == "user"] == ["completed"]
        replies = [row.content for row in messages if row.role == "assistant"]
        assert replies and "mission" in replies[-1].lower()
        assert [call.role for call in stub.calls] == [
            "supervisor",
            "implementer",
            "reviewer",
        ]


class TestConflictRevision:
    def test_a_conflict_is_revised_until_it_integrates(
        self, live: Orchestrator, project: Project, stub: StubOpenCode
    ) -> None:
        state: dict[str, object] = {}

        def first_implementation(call: StubCall) -> str:
            write_in_workspace(call, "conflict.txt", "from the implementer\n")
            # The user edits the same file while the mission runs.
            project.write("conflict.txt", "from the user meanwhile\n")
            project.commit("user edit during the mission")
            state["head_moved"] = project.head()
            return "Created conflict.txt."

        def revision(call: StubCall) -> str:
            mission_id = str(state["mission_id"])
            change = live.store.list_changes(mission_id=mission_id, limit=5)[0]
            record = live.cim.get(change.change_id)
            # The change really did conflict, and nothing was integrated yet.
            assert any(step.get("to") == "conflicted" for step in record.history)
            assert record.conflict.detail
            assert record.status.value in {"conflicted", "revision_requested"}
            assert live.cim.repository.head(record.project_id) == state["head_moved"]
            identical = record.proposal.to_dict()
            # A stale base is refused first, so build the same patch on the
            # new head: only the patch-equality rule can refuse it now.
            identical["base_revision"] = live.cim.repository.head(record.project_id)
            with pytest.raises(InvalidProposal) as refused:
                live.cim.submit_revision(change.change_id, identical)
            assert "same patch" in str(refused.value)
            state["identical_refused"] = True
            state["first_patch"] = record.proposal.patch
            write_in_workspace(call, "conflict.txt", "revised for the new head\n")
            return "Rewrote conflict.txt against the new head."

        stub.on("implementer", first_implementation)
        stub.on("implementer", revision)
        stub.script("reviewer", _review_pass())
        created = live.create_mission(
            "Add a conflicting file",
            project_path=str(project.path),
            plan=["Add conflict.txt"],
            acceptance_criteria=["conflict.txt exists"],
        )
        state["mission_id"] = created["mission_id"]
        _drain(live)
        mission = live.store.require_mission(created["mission_id"])
        assert mission.state == "accepted", mission.blocked_reason
        assert state.get("identical_refused") is True
        assert project.read("conflict.txt") == "revised for the new head\n"
        assert project.is_clean() is True
        assert project.head() == mission.result["integration_revision"]
        changes = live.store.list_changes(mission_id=mission.mission_id, limit=10)
        assert len(changes) == 1
        record = live.cim.get(changes[0].change_id)
        assert record.status.value == "integrated"
        assert record.proposal.revision_attempt == 1
        assert record.proposal.patch != state["first_patch"]
        assert record.proposal.base_revision == str(state["head_moved"])
        events = [
            row["event_type"]
            for row in live.audit(mission_id=mission.mission_id, limit=200)
        ]
        assert "change_conflicted" in events
        assert "revision_requested" in events
        assert events.count("change_integrated") == 1
        assert events.count("mission_accepted") == 1
        workspaces = mission.metadata.get("workspaces") or []
        assert len(workspaces) == 2
        assert [call.role for call in stub.calls] == [
            "implementer",
            "implementer",
            "reviewer",
        ]
        # The first change really did conflict, not merely get delayed.
        conflicted = [
            row
            for row in live.audit(mission_id=mission.mission_id, limit=200)
            if row["event_type"] == "change_conflicted"
        ]
        assert conflicted and "conflict.txt" in conflicted[0]["message"]


class TestStubServer:
    def test_two_stubs_bind_distinct_ephemeral_ports(self) -> None:
        first = StubOpenCode()
        second = StubOpenCode()
        try:
            first_port = int(first.url.rsplit(":", 1)[1])
            second_port = int(second.url.rsplit(":", 1)[1])
            assert first_port > 0 and second_port > 0
            assert first_port != second_port
        finally:
            first.stop()
            second.stop()


class TestAdapterContract:
    def test_the_adapter_sends_role_sessions_and_model_ids(
        self, live: Orchestrator, project: Project, stub: StubOpenCode
    ) -> None:
        stub.script("implementer", "no change")
        stub.script("reviewer", _review_pass())
        stub.script("supervisor", "{}")
        runner = live.sessions
        run = runner.run(
            "implementer",
            prompt="Work only inside /tmp/nowhere.\nAdd a file.",
            system="You are the Implementer inside OpenUltron.",
            workspace=str(project.path),
        )
        assert run.text == "no change"
        assert run.model == "opencode/free-model-1"
        call = stub.calls[-1]
        assert call.model == {"providerID": "opencode", "id": "free-model-1"}
        assert call.session_id.startswith("stub-session-")
        assert call.agent == "build"
        assert call.location == {
            "directory": str(project.path.resolve())
        }
        assert "Implementer" in call.system
        assert "Work only inside /tmp/nowhere." in call.prompt
        assert stub.unscripted == []

    def test_an_http_error_is_reported_not_invented(
        self, live: Orchestrator, project: Project, stub: StubOpenCode
    ) -> None:
        def broken(call: StubCall) -> str:
            raise RuntimeError("the stub failed on purpose")

        stub.on("implementer", broken)
        created = live.create_mission(
            "Add a file",
            project_path=str(project.path),
            plan=["Add y.txt"],
            acceptance_criteria=["y.txt exists"],
        )
        _drain(live)
        mission = live.store.require_mission(created["mission_id"])
        assert mission.state == "blocked_provider_unavailable"
        assert "500" in mission.blocked_reason
        assert project.exists("y.txt") is False

    def test_an_unscripted_role_is_reported_not_invented(
        self, live: Orchestrator, project: Project, stub: StubOpenCode
    ) -> None:
        # No reviewer reply: the adapter must surface the error, not accept.
        stub.on(
            "implementer",
            lambda call: (
                write_in_workspace(call, "x.txt", "x\n"),
                "Created x.txt.",
            )[1],
        )
        created = live.create_mission(
            "Add a file",
            project_path=str(project.path),
            plan=["Add x.txt"],
            acceptance_criteria=["x.txt exists"],
        )
        _drain(live)
        mission = live.store.require_mission(created["mission_id"])
        assert mission.state != "accepted"
        assert stub.unscripted == ["reviewer"]
        assert mission.state == "blocked_provider_unavailable"
        assert "no reply for reviewer" in mission.blocked_reason
