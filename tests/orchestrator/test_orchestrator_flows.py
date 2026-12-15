"""Conversation, mission and end-to-end flow tests."""

from __future__ import annotations

import time
from pathlib import Path

from tests.orchestrator.conftest import (
    Harness,
    Project,
    json_reply,
    make_config,
    mission_reply,
    review_reply,
    task_reply,
    update_reply,
)
from ultron.orchestrator import Orchestrator
from ultron.orchestrator.models import (
    MessageState,
    MissionState,
    SessionState,
)
from ultron.orchestrator.proposals import parse_proposal


def audit_types(harness: Harness, mission_id: str = "") -> list[str]:
    events = harness.orchestrator.audit(mission_id=mission_id, limit=200)
    return [event["event_type"] for event in events]


class TestDeterministicCommands:
    def test_status_is_handled_without_a_model(
        self, harness: Harness, conversation: str
    ) -> None:
        supervisor = harness.set_supervisor()
        result = harness.say(conversation, "/status")
        assert result["state"] == "completed"
        assert "OpenUltron status" in result["reply"]
        assert supervisor.requests == []
        events = [item["event_type"] for item in harness.orchestrator.audit(limit=50)]
        assert "command_handled" in events

    def test_mute_changes_the_conversation_preference(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor()
        harness.say(conversation, "/mute")
        assert harness.orchestrator.conversations.speech_muted(conversation) is True
        harness.say(conversation, "/unmute")
        assert harness.orchestrator.conversations.speech_muted(conversation) is False

    def test_an_unknown_mission_is_a_clear_refusal(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor()
        result = harness.say(conversation, "/mission mission-nope")
        assert result["state"] == "failed"
        assert "mission-nope" in result["reply"]

    def test_ordinary_text_goes_to_the_supervisor(
        self, harness: Harness, conversation: str
    ) -> None:
        supervisor = harness.set_supervisor(task_reply("A task"))
        result = harness.say(conversation, "please cancel the meeting tomorrow")
        assert result["task_id"]
        assert len(supervisor.requests) == 1


class TestTaskExtraction:
    def test_a_task_is_created_from_natural_language(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor(
            task_reply(
                "Finish the dashboard",
                due_at="2026-12-14T14:00:00-08:00",
                timezone="America/Los_Angeles",
                acceptance_criteria=["the dashboard loads"],
            )
        )
        result = harness.say(
            conversation, "Create a task to finish the dashboard by 2 PM"
        )
        assert result["state"] == "completed"
        task = harness.orchestrator.store.require_task(result["task_id"])
        assert task.title == "Finish the dashboard"
        assert task.due_at.endswith("-08:00")
        assert task.acceptance_criteria == ["the dashboard loads"]
        assert task.version == 1
        assert result["reply"].startswith("Created task-")
        assert "task_created" in audit_types(harness)

    def test_a_follow_up_updates_the_same_task(
        self, harness: Harness, conversation: str
    ) -> None:
        store = harness.orchestrator.store
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return task_reply(
                    "Finish the dashboard", due_at="2026-12-14T14:00:00-08:00"
                )
            task = store.list_tasks(conversation_id=conversation)[0]
            return update_reply(
                task.task_id, task.version, due_at="2026-12-14T15:00:00-08:00"
            )

        harness.set_implementer(lambda request: "unused")
        harness.set_supervisor()
        harness.runtimes["supervisor"].handler = handler
        first = harness.say(conversation, "Finish the dashboard by 2 PM")
        task_id = first["task_id"]
        second = harness.say(
            conversation, "Actually, make that task due at 3 PM instead"
        )
        tasks = store.list_tasks(conversation_id=conversation)
        assert len(tasks) == 1
        assert tasks[0].task_id == task_id
        assert tasks[0].version == 2
        assert tasks[0].due_at == "2026-12-14T15:00:00-08:00"
        assert second["task_id"] == task_id
        assert "Updated" in second["reply"]
        assert "task_updated" in audit_types(harness)

    def test_a_stale_version_is_refused_without_touching_the_task(
        self, harness: Harness, conversation: str
    ) -> None:
        store = harness.orchestrator.store
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return task_reply("Deploy the site")
            task = store.list_tasks(conversation_id=conversation)[0]
            return update_reply(task.task_id, 99, title="Hijacked")

        harness.set_supervisor()
        harness.runtimes["supervisor"].handler = handler
        first = harness.say(conversation, "Deploy the site")
        second = harness.say(conversation, "Rename that task")
        assert second["state"] == "failed"
        task = store.require_task(first["task_id"])
        assert task.title == "Deploy the site"
        assert task.version == 1


class TestConversationIndependence:
    def test_two_conversations_do_not_block_each_other(self, harness: Harness) -> None:
        orchestrator = harness.orchestrator
        first = orchestrator.start_conversation("one", str(harness.project.path))
        second = orchestrator.start_conversation("two", str(harness.project.path))
        harness.set_supervisor(task_reply("from one"), task_reply("from two"))
        orchestrator.say(first["conversation_id"], "task one")
        orchestrator.say(second["conversation_id"], "task two")
        harness.drain()
        one = orchestrator.store.list_tasks(conversation_id=first["conversation_id"])
        two = orchestrator.store.list_tasks(conversation_id=second["conversation_id"])
        assert [task.title for task in one] == ["from one"]
        assert [task.title for task in two] == ["from two"]
        assert len(orchestrator.store.list_messages(first["conversation_id"])) == 2
        assert len(orchestrator.store.list_messages(second["conversation_id"])) == 2

    def test_a_newer_message_supersedes_a_pending_interpretation(
        self, harness: Harness, conversation: str
    ) -> None:
        orchestrator = harness.orchestrator
        harness.set_supervisor()
        harness.runtimes["supervisor"].handler = lambda request: task_reply(
            "second" if "second" in request.prompt else "first"
        )
        first = orchestrator.say(conversation, "make the first task")
        orchestrator.say(conversation, "make the second task")
        harness.drain()
        message = orchestrator.store.get_message(first["message"]["message_id"])
        assert message.state == "failed"
        assert "superseded" in message.error
        tasks = orchestrator.store.list_tasks(conversation_id=conversation)
        assert [task.title for task in tasks] == ["second"]

    def test_a_replayed_message_is_not_interpreted_twice(
        self, harness: Harness, conversation: str
    ) -> None:
        orchestrator = harness.orchestrator
        supervisor = harness.set_supervisor(task_reply("once"))
        first = orchestrator.say(conversation, "a task", message_id="msg-fixed")
        orchestrator.say(conversation, "a task", message_id="msg-fixed")
        harness.drain()
        assert len(supervisor.requests) == 1
        assert len(orchestrator.store.list_tasks(conversation_id=conversation)) == 1
        assert first["state"] == "interpretation_pending"

    def test_speech_enters_the_same_pipeline(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor(task_reply("from speech"))
        orchestrator = harness.orchestrator
        orchestrator.conversations.submit_speech(conversation, "make a task")
        harness.drain()
        tasks = orchestrator.store.list_tasks(conversation_id=conversation)
        assert [task.title for task in tasks] == ["from speech"]
        user_messages = [
            message
            for message in orchestrator.store.list_messages(conversation)
            if message.role == "user"
        ]
        assert user_messages[0].modality == "speech"
        request = harness.runtimes["supervisor"].requests[0]
        assert "make a task" in request.prompt
        assert "wav" not in request.prompt.lower()


class TestMissionPipeline:
    def _implementer(self, harness: Harness, name: str = "greet.txt") -> None:
        def handler(request):
            target = Path(request.workspace) / name
            target.write_text("hello from the mission\n", encoding="utf-8")
            return f"Created {name}."

        harness.set_implementer(handler)

    def test_a_mission_runs_end_to_end(
        self, harness: Harness, conversation: str
    ) -> None:
        self._implementer(harness)
        harness.set_supervisor(mission_reply("Add a greeting file", ["Add greet.txt"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "Add a greeting file to the project")
        mission_id = result["mission_id"]
        assert mission_id
        mission = harness.orchestrator.store.require_mission(mission_id)
        assert mission.state == MissionState.ACCEPTED.value
        assert harness.project.read("greet.txt") == "hello from the mission\n"
        assert harness.project.is_clean() is True
        tasks = harness.orchestrator.store.list_tasks(mission_id=mission_id)
        assert tasks and all(task.state == "done" for task in tasks)
        detail = harness.orchestrator.mission_detail(mission_id)
        assert detail["changes"][0]["status"] == "integrated"
        assert detail["changes"][0]["integration_revision"]
        assert detail["sessions"]
        assert {session["role"] for session in detail["sessions"]} >= {
            "implementer",
            "reviewer",
        }
        events = set(audit_types(harness, mission_id))
        assert {
            "mission_created",
            "workspace_created",
            "change_submitted",
            "change_integrated",
            "review_completed",
            "mission_accepted",
        } <= events
        assert mission.result["integration_revision"]

    def test_the_implementer_never_touches_the_canonical_project(
        self, harness: Harness, conversation: str
    ) -> None:
        seen: dict[str, bool] = {}

        def handler(request):
            seen["canonical_has_file"] = harness.project.exists("greet.txt")
            seen["workspace_is_other"] = Path(request.workspace) != harness.project.path
            (Path(request.workspace) / "greet.txt").write_text(
                "hello\n", encoding="utf-8"
            )
            return "done"

        harness.set_implementer(handler)
        harness.set_supervisor(mission_reply("Add greet", ["Add greet.txt"]))
        harness.set_reviewer(review_reply("pass"))
        harness.say(conversation, "add a greeting")
        assert seen == {"canonical_has_file": False, "workspace_is_other": True}
        assert harness.project.read("greet.txt") == "hello\n"

    def test_a_high_risk_mission_waits_for_approval(
        self, harness: Harness, conversation: str
    ) -> None:
        self._implementer(harness)
        harness.set_supervisor(
            json_reply(
                {
                    "operation": "create_mission",
                    "mission": {
                        "goal": "Rewrite the deployment",
                        "plan": ["Rewrite it"],
                        "acceptance_criteria": ["deploy works"],
                        "risk": "high",
                    },
                }
            )
        )
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "rewrite the deployment")
        mission = harness.orchestrator.store.require_mission(result["mission_id"])
        assert mission.state == MissionState.AWAITING_USER_APPROVAL.value
        assert harness.project.exists("greet.txt") is False
        harness.orchestrator.approve(mission.mission_id)
        harness.drain()
        assert (
            harness.orchestrator.store.require_mission(mission.mission_id).state
            == MissionState.ACCEPTED.value
        )

    def test_a_rejected_mission_does_not_run(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_implementer(lambda request: "unused")
        harness.set_supervisor(
            json_reply(
                {
                    "operation": "create_mission",
                    "mission": {
                        "goal": "Delete production",
                        "plan": ["do it"],
                        "risk": "high",
                    },
                }
            )
        )
        result = harness.say(conversation, "delete production")
        harness.orchestrator.reject(result["mission_id"], "do not do that")
        harness.drain()
        mission = harness.orchestrator.store.require_mission(result["mission_id"])
        assert mission.state == MissionState.REJECTED.value
        assert set(harness.project.files()) == {"README.md", ".gitattributes"}

    def test_a_cancelled_mission_does_not_start(
        self, harness: Harness, conversation: str
    ) -> None:
        from ultron.orchestrator.actions import ProposalApplier

        harness.set_implementer(lambda request: "unused")
        store = harness.orchestrator.store
        applier = ProposalApplier(store, harness.orchestrator.config)
        applied = applier.apply(
            parse_proposal(
                {
                    "operation": "create_mission",
                    "mission": {
                        "goal": "Add a file",
                        "plan": ["Add it"],
                        "acceptance_criteria": ["file exists"],
                    },
                }
            ),
            conversation_id=conversation,
            message_id="msg-cancel",
        )
        mission_id = applied.mission_id
        harness.orchestrator.cancel(mission_id)
        harness.drain()
        mission = store.require_mission(mission_id)
        assert mission.state == MissionState.CANCELLED.value
        assert harness.orchestrator.workspaces.exists(mission.workspace_id) is False
        assert harness.project.is_clean() is True

    def test_a_review_revision_reverts_and_retries(
        self, harness: Harness, conversation: str
    ) -> None:
        versions = {"n": 0}

        def implementer(request):
            versions["n"] += 1
            text = f"version {versions['n']}\n"
            (Path(request.workspace) / "feature.txt").write_text(text, encoding="utf-8")
            return f"version {versions['n']}"

        harness.set_implementer(implementer)
        harness.set_supervisor(mission_reply("Add a feature file", ["Add feature.txt"]))
        harness.set_reviewer(
            review_reply(
                "revise",
                [
                    {
                        "issue": "the file is incomplete",
                        "evidence": "feature.txt",
                        "severity": "medium",
                        "required_change": "write a fuller version",
                    }
                ],
            ),
            review_reply("pass"),
        )
        result = harness.say(conversation, "add a feature file")
        mission = harness.orchestrator.store.require_mission(result["mission_id"])
        assert mission.state == MissionState.ACCEPTED.value
        assert harness.project.read("feature.txt") == "version 2\n"
        assert mission.metadata["review_revisions"] == 1
        events = audit_types(harness, mission.mission_id)
        assert "change_reverted" in events
        assert events.count("review_completed") >= 2
        changes = harness.orchestrator.store.list_changes(
            mission_id=mission.mission_id, limit=10
        )
        assert len(changes) >= 2

    def test_projects_without_checks_are_not_called_verified(
        self, harness: Harness, conversation: str
    ) -> None:
        orchestrator = harness.orchestrator
        orchestrator.config.project_checks = []
        orchestrator.cim.check_commands = []
        orchestrator.cim.allow_unverified_checks = False

        def implementer(request):
            (Path(request.workspace) / "x.txt").write_text("x\n", encoding="utf-8")
            return "done"

        harness.set_implementer(implementer)
        harness.set_supervisor(mission_reply("Add x", ["Add x.txt"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "add x")
        mission = orchestrator.store.require_mission(result["mission_id"])
        assert mission.state == MissionState.FAILED.value
        assert "no checks" in mission.blocked_reason
        assert harness.project.exists("x.txt") is False


class TestConcurrency:
    def test_two_missions_run_concurrently_in_separate_workspaces(
        self, tmp_path: Path, project: Project
    ) -> None:
        config, _ = make_config(tmp_path, project.path)
        config.lane_concurrency = {
            "interactive": 2,
            "planning": 2,
            "implementation": 2,
            "review": 2,
            "integration": 2,
            "maintenance": 1,
        }
        orchestrator = Orchestrator(config)
        harness = Harness(orchestrator=orchestrator, project=project)
        orchestrator.runtime_factory = harness.factory
        orchestrator.sessions.runtime_factory = harness.factory
        orchestrator.supervisor.runtime_factory = harness.factory
        orchestrator.reviewer.runtime_factory = harness.factory
        if orchestrator.cim.reviewer is not None:
            orchestrator.cim.reviewer.reviewer = orchestrator.reviewer

        active = {"now": 0, "peak": 0}

        def implementer(request):
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
            time.sleep(0.4)
            name = f"{request.mission_id}.txt"
            (Path(request.workspace) / name).write_text("done\n", encoding="utf-8")
            active["now"] -= 1
            return f"created {name}"

        harness.set_implementer(implementer)
        harness.set_supervisor(
            mission_reply("Add one", ["Add one"]),
            mission_reply("Add two", ["Add two"]),
        )
        harness.set_reviewer(review_reply("pass"), review_reply("pass"))
        first = orchestrator.start_conversation("one", str(project.path))
        second = orchestrator.start_conversation("two", str(project.path))
        try:
            orchestrator.start()
            orchestrator.say(first["conversation_id"], "add one")
            orchestrator.say(second["conversation_id"], "add two")
            finished = harness.wait_for(
                lambda: (
                    all(
                        state == MissionState.ACCEPTED.value
                        for state in harness.mission_states()
                    )
                    and len(harness.mission_states()) == 2
                ),
                timeout=60,
            )
            assert finished, harness.mission_states()
            assert active["peak"] >= 2
            missions = orchestrator.missions.list(limit=10)
            assert len({mission.workspace_id for mission in missions}) == 2
            assert len(project.files()) >= 3
        finally:
            orchestrator.stop(timeout=10)
            cim_store = getattr(orchestrator.cim, "store", None)
            if cim_store is not None:
                cim_store.close()
            orchestrator.store.close()


class TestProviderOutage:
    def test_no_eligible_model_blocks_the_interpretation(
        self, tmp_path: Path, project: Project
    ) -> None:
        config, models = make_config(tmp_path, project.path)
        models.write_text('{"models": []}', encoding="utf-8")
        orchestrator = Orchestrator(config)
        harness = Harness(orchestrator=orchestrator, project=project)
        orchestrator.runtime_factory = harness.factory
        orchestrator.sessions.runtime_factory = harness.factory
        orchestrator.supervisor.runtime_factory = harness.factory
        orchestrator.reviewer.runtime_factory = harness.factory
        if orchestrator.cim.reviewer is not None:
            orchestrator.cim.reviewer.reviewer = orchestrator.reviewer
        harness.set_supervisor(task_reply("never"))
        conversation = orchestrator.start_conversation("c", str(project.path))
        try:
            orchestrator.say(conversation["conversation_id"], "make a task")
            processed = harness.drain()
            assert processed[0]["status"] == "blocked_provider_unavailable"
            message = orchestrator.store.list_messages(conversation["conversation_id"])[
                0
            ]
            assert message.state == MessageState.INTERPRETATION_PENDING.value
            assert harness.runtimes["supervisor"].requests == []
            blocked = [
                item
                for item in orchestrator.audit(limit=50)
                if item["event_type"] == "interpretation_blocked"
            ]
            assert blocked
            assert (
                orchestrator.store.list_tasks(
                    conversation_id=conversation["conversation_id"]
                )
                == []
            )
            status = orchestrator.providers()
            assert status["zero_spend"]["default_state"] == "ZERO_COST_ONLY"
            assert status["zero_spend"]["paid_inference"] == "disabled"
            assert orchestrator.store.list_sessions() == []
        finally:
            orchestrator.store.close()
            orchestrator.cim.store.close()

    def test_a_mission_without_a_model_is_blocked_not_failed(
        self, harness: Harness, conversation: str
    ) -> None:
        from ultron.orchestrator.actions import ProposalApplier

        orchestrator = harness.orchestrator
        registry = orchestrator.registry
        orchestrator.registry.set_entries([])
        applier = ProposalApplier(orchestrator.store, orchestrator.config)
        applied = applier.apply(
            parse_proposal(
                {
                    "operation": "create_mission",
                    "mission": {
                        "goal": "Add a file",
                        "plan": ["Add it"],
                        "acceptance_criteria": ["file exists"],
                    },
                }
            ),
            conversation_id=conversation,
            message_id="msg-blocked",
        )
        harness.drain()
        mission = orchestrator.store.require_mission(applied.mission_id)
        assert mission.state == MissionState.BLOCKED_PROVIDER_UNAVAILABLE.value
        assert "no eligible free hosted model" in mission.blocked_reason
        events = audit_types(harness, mission.mission_id)
        assert "provider_blocked" in events
        orchestrator.registry.set_entries(registry.entries())


class TestRecovery:
    def test_a_running_session_becomes_lost_and_the_mission_pauses(
        self, harness: Harness
    ) -> None:
        store = harness.orchestrator.store
        mission = store.create_mission(
            goal="recover me", project_path=str(harness.project.path)
        )
        store.transition_mission(mission.mission_id, MissionState.READY)
        store.transition_mission(mission.mission_id, MissionState.SCHEDULED)
        store.transition_mission(mission.mission_id, MissionState.RUNNING)
        session = store.create_session(
            role="implementer", mission_id=mission.mission_id
        )
        store.update_session(session.session_id, state=SessionState.ACTIVE.value)
        report = harness.orchestrator.scheduler.recover()
        assert mission.mission_id in report["missions_paused"]
        assert report["sessions_lost"] == 1
        assert store.require_mission(mission.mission_id).state == "paused"
        assert store.get_session(session.session_id).state == "lost"

    def test_claimed_jobs_are_requeued(self, harness: Harness) -> None:
        store = harness.orchestrator.store
        job = store.enqueue(lane="review", kind="review_mission", mission_id="m-1")
        store.claim_next("review", "dead-worker")
        report = harness.orchestrator.scheduler.recover()
        assert report["jobs_requeued"] >= 1
        assert store.get_queue_item(job.id).status == "queued"

    def test_a_pending_interpretation_is_requeued(
        self, harness: Harness, conversation: str
    ) -> None:
        orchestrator = harness.orchestrator
        orchestrator.say(conversation, "an unanswered message")
        store = orchestrator.store
        job = store.list_queue(limit=10)[0]
        store.claim_next(job.lane, "dead-worker")
        orchestrator.scheduler.recover()
        pending = [
            item
            for item in store.list_queue(limit=20)
            if item.kind == "interpret_message" and item.status == "queued"
        ]
        assert pending


class TestStatusAndDiagnostics:
    def test_status_reports_lanes_models_and_zero_spend(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor(task_reply("a task"))
        harness.say(conversation, "make a task")
        status = harness.orchestrator.status()
        assert status["runtime"] == "opencode"
        assert status["lanes"]["interactive"]["queued"] == 0
        assert status["models"][0]["cost_class"] == "free"
        assert status["zero_spend"]["paid_inference"] == "disabled"
        assert status["counts"]["tasks"] == 1
        assert status["config"]["require_review"] is True

    def test_providers_lists_the_cost_decision(self, harness: Harness) -> None:
        providers = harness.orchestrator.providers()
        entry = providers["models"][0]
        assert entry["cost"]["allowed"] is True
        assert entry["cost"]["decision"] == "allowed"

    def test_mission_detail_includes_audit_and_sessions(
        self, harness: Harness, conversation: str
    ) -> None:
        def implementer(request):
            (Path(request.workspace) / "a.txt").write_text("a\n", encoding="utf-8")
            return "done"

        harness.set_implementer(implementer)
        harness.set_supervisor(mission_reply("Add a", ["Add a.txt"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "add a")
        detail = harness.orchestrator.mission_detail(result["mission_id"])
        assert detail["tasks"]
        assert detail["audit"]
        assert detail["mission"]["state"] == "accepted"
