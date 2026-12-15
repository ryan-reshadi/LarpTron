"""Background acknowledgement, completion packets, notifications and follow-ups."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.orchestrator.conftest import (
    Harness,
    Project,
    git,
    json_reply,
    make_config,
    mission_reply,
    review_reply,
    task_reply,
)
from tests.orchestrator.local_helpers import (
    close_local,
    interp,
    make_local,
    op_create_work_item,
)
from ultron.orchestrator import Orchestrator
from ultron.orchestrator.models import MissionState
from ultron.orchestrator.notifications import (
    ensure_terminal_notification,
    notification_id_for,
)
from ultron.orchestrator.recovery import reconcile
from ultron.orchestrator.store import OrchestratorStore
from ultron.server.mission_routes import create_mission_router


def _write_file(harness: Harness, name: str, text: str = "hello\n"):
    def handler(request):
        (Path(request.workspace) / name).write_text(text, encoding="utf-8")
        return f"Created {name}."

    return handler


def _wire_harness(orchestrator: Orchestrator, project: Project) -> Harness:
    harness = Harness(orchestrator=orchestrator, project=project)
    orchestrator.runtime_factory = harness.factory
    orchestrator.sessions.runtime_factory = harness.factory
    orchestrator.supervisor.runtime_factory = harness.factory
    orchestrator.reviewer.runtime_factory = harness.factory
    if orchestrator.cim.reviewer is not None:
        orchestrator.cim.reviewer.reviewer = orchestrator.reviewer
    return harness


def _client_for(orchestrator: Orchestrator) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_mission_router(orchestrator_factory=lambda: orchestrator)
    )
    return TestClient(app)


def _run_accepted_mission(
    harness: Harness,
    conversation: str,
    *,
    goal: str = "Add a greeting file",
    name: str = "greet.txt",
) -> str:
    harness.set_implementer(_write_file(harness, name))
    harness.set_supervisor(mission_reply(goal, [f"Add {name}"]))
    harness.set_reviewer(review_reply("pass"))
    result = harness.say(conversation, f"run mission {goal}")
    mission_id = result["mission_id"]
    assert mission_id
    assert (
        harness.orchestrator.store.require_mission(mission_id).state
        == MissionState.ACCEPTED.value
    )
    return mission_id


class TestBackgroundAcknowledgement:
    def test_normal_task_does_not_get_background_ack(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor(task_reply("Quick task"))
        result = harness.say(conversation, "create a task")
        assert result["state"] == "completed"
        replies = [
            message.content
            for message in harness.orchestrator.store.list_messages(conversation)
            if message.role == "assistant"
        ]
        assert replies
        assert all("background" not in item.lower() for item in replies)
        assert all("let you know" not in item.lower() for item in replies)

    def test_mission_request_gets_immediate_ack_before_completion(
        self, harness: Harness, conversation: str
    ) -> None:
        orchestrator = harness.orchestrator
        harness.set_implementer(_write_file(harness, "greet.txt"))
        harness.set_supervisor(mission_reply("Add a greeting", ["Add greet.txt"]))
        harness.set_reviewer(review_reply("pass"))
        submitted = orchestrator.say(conversation, "add a greeting")
        assert submitted["queued"] is True
        orchestrator.scheduler.drain(limit=5, run_kinds=["interpret_message"])
        mission = orchestrator.store.list_missions(limit=5)[0]
        assert MissionState(mission.state) not in {
            MissionState.ACCEPTED,
            MissionState.FAILED,
            MissionState.CANCELLED,
            MissionState.REJECTED,
        }
        replies = [
            message.content
            for message in orchestrator.store.list_messages(conversation)
            if message.role == "assistant"
        ]
        assert replies
        assert "Created mission" in replies[0]
        assert "background" in replies[0].lower()
        assert "let you know" in replies[0].lower()
        assert len(replies) == 1

    def test_prompts_continue_while_a_mission_runs(
        self, harness: Harness
    ) -> None:
        orchestrator = harness.orchestrator
        entered = threading.Event()
        release = threading.Event()

        def implementer(request):
            entered.set()
            assert release.wait(20)
            (Path(request.workspace) / "blocked.txt").write_text(
                "done\n", encoding="utf-8"
            )
            return "Created blocked.txt."

        harness.set_implementer(implementer)
        harness.set_supervisor(
            mission_reply("Run blocked work", ["Add blocked.txt"]),
            task_reply("Quick task while running"),
        )
        harness.set_reviewer(review_reply("pass"))
        conversation = orchestrator.start_conversation(
            "continuous", str(harness.project.path)
        )["conversation_id"]
        try:
            orchestrator.start()
            orchestrator.say(conversation, "add blocked work")
            assert entered.wait(20), "the mission never reached the implementer"
            assert harness.wait_for(
                lambda: orchestrator.store.list_missions(limit=5)
                and orchestrator.store.list_missions(limit=5)[0].state
                == MissionState.RUNNING.value,
                timeout=10,
            )
            orchestrator.say(conversation, "create a quick task")
            assert harness.wait_for(
                lambda: any(
                    task.title == "Quick task while running"
                    for task in orchestrator.store.list_tasks(
                        conversation_id=conversation, limit=20
                    )
                ),
                timeout=20,
            ), "a prompt was blocked by running background work"
            mission = orchestrator.store.list_missions(limit=5)[0]
            assert mission.state == MissionState.RUNNING.value
            status = orchestrator.say(
                conversation, "what is the status of the mission?"
            )
            assert status["state"] == "completed"
            assert "Run blocked work" in status["reply"]
            assert "running" in status["reply"].lower()
            assert "no duplicate job" in status["reply"].lower()
            assert len(orchestrator.store.list_missions(limit=10)) == 1
            assert len(harness.runtimes["supervisor"].requests) == 2
            release.set()
            assert harness.wait_for(
                lambda: orchestrator.store.require_mission(mission.mission_id).state
                == MissionState.ACCEPTED.value,
                timeout=20,
            )
            assert harness.wait_for(
                lambda: bool(
                    orchestrator.store.list_notifications(
                        conversation_id=conversation, limit=5
                    )
                ),
                timeout=10,
            )
            notes = orchestrator.store.list_notifications(
                conversation_id=conversation, limit=5
            )
            assert len(notes) == 1
            assert notes[0]["mission_id"] == mission.mission_id
        finally:
            release.set()
            orchestrator.stop(timeout=10)


class TestCompletionPacketsAndNotifications:
    def test_accepted_mission_produces_one_usable_packet_and_notice(
        self, harness: Harness, conversation: str
    ) -> None:
        mission_id = _run_accepted_mission(harness, conversation)
        store = harness.orchestrator.store
        mission = store.require_mission(mission_id)
        packet = mission.result["completion_packet"]
        assert packet["job_id"] == mission_id
        assert packet["job_type"] == "mission"
        assert packet["status"] == "completed"
        assert packet["mission_state"] == "accepted"
        assert packet["title"] == "Add a greeting file"
        assert "completed" in packet["summary"].lower()
        assert packet["executive_summary"] == (
            "The change was reviewed and the verdict is pass."
        )
        details = {item["key"]: item for item in packet["details"]}
        assert {"change", "tests", "review", "tasks"} <= set(details)
        assert "greet.txt" in details["change"]["content"]
        assert "PASS" in details["tests"]["content"]
        assert "pass" in details["review"]["content"].lower()
        assert "done" in details["tasks"]["content"].lower()
        assert all(
            len(item["content"]) <= 500 for item in packet["details"]
        )
        notes = store.list_notifications(
            conversation_id=conversation, limit=10
        )
        assert len(notes) == 1
        note = notes[0]
        assert note["notification_id"] == notification_id_for(mission_id)
        assert note["status"] == "completed"
        assert note["read"] is False
        assert "finished" in note["body"].lower()
        assert packet["executive_summary"] in note["body"]
        assert note["data"]["executive_summary"] == packet["executive_summary"]
        assert mission_id not in note["body"]
        assert len(note["body"]) <= 300
        assert note["data"]["job_id"] == mission_id
        assert store.unread_notification_count(conversation) == 1
        messages = [
            message
            for message in store.list_messages(conversation)
            if message.role == "assistant"
        ]
        assert messages[-1].content == note["body"]
        assert messages[-1].modality == "system"
        assert messages[-1].mission_ids == [mission_id]
        # A retry does not create a duplicate notification, message or audit.
        ensure_terminal_notification(store, mission_id)
        ensure_terminal_notification(store, mission_id)
        assert (
            len(store.list_notifications(conversation_id=conversation, limit=10)) == 1
        )
        assert (
            len(
                [
                    message
                    for message in store.list_messages(conversation)
                    if message.role == "assistant"
                ]
            )
            == len(messages)
        )
        audits = [
            event
            for event in harness.orchestrator.audit(limit=200)
            if event["event_type"] == "completion_notification"
        ]
        assert len(audits) == 1
        # Read state is durable, and reads do not delete the retained notice.
        read = store.mark_notification_read(note["notification_id"])
        assert read["read"] is True
        assert (
            store.list_notifications(
                conversation_id=conversation, unread_only=True, limit=10
            )
            == []
        )
        assert (
            len(store.list_notifications(conversation_id=conversation, limit=10))
            == 1
        )

    def test_notification_body_does_not_paste_raw_agent_output(
        self, harness: Harness, conversation: str
    ) -> None:
        raw = "RAW-AGENT-OUTPUT " * 100
        harness.set_implementer(_write_file(harness, "raw.txt", raw))
        harness.set_supervisor(mission_reply("Write raw", ["Add raw.txt"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "write raw")
        note = harness.orchestrator.store.list_notifications(
            conversation_id=conversation, limit=5
        )[0]
        assert result["mission_id"]
        assert "RAW-AGENT-OUTPUT" not in note["body"]
        assert len(note["body"]) <= 300
        packet = note["data"]
        assert len(packet["summary"]) <= 500
        assert all(len(item["content"]) <= 500 for item in packet["details"])

    def test_failed_cancelled_and_rejected_have_distinct_notices(
        self, harness: Harness, conversation: str
    ) -> None:
        orchestrator = harness.orchestrator
        store = orchestrator.store
        # Failed: the implementer makes no change.
        harness.set_implementer(lambda request: "did nothing")
        harness.set_supervisor(mission_reply("Fail to change", ["Do nothing"]))
        harness.set_reviewer(review_reply("pass"))
        failed = harness.say(conversation, "fail to change")
        failed_note = store.list_notifications(
            mission_id=failed["mission_id"], limit=5
        )[0]
        assert failed_note["status"] == "failed"
        assert "failed" in failed_note["body"].lower()
        assert "finished" not in failed_note["body"].lower()
        assert failed_note["data"]["status"] == "failed"
        # Cancelled: a paused mission is cancelled.
        cancelled = orchestrator.create_mission(
            "Cancel me",
            project_path=str(harness.project.path),
            conversation_id=conversation,
            plan=["Do not run"],
            acceptance_criteria=["never"],
            run=False,
        )
        orchestrator.cancel(cancelled["mission_id"], "user changed their mind")
        cancel_note = store.list_notifications(
            mission_id=cancelled["mission_id"], limit=5
        )[0]
        assert cancel_note["status"] == "cancelled"
        assert "cancelled" in cancel_note["body"].lower()
        assert "user changed their mind" in cancel_note["summary"]
        # Rejected: a high-risk mission is rejected before it runs.
        harness.set_supervisor(
            json_reply(
                {
                    "operation": "create_mission",
                    "mission": {
                        "goal": "Risky mission",
                        "plan": ["Do it"],
                        "acceptance_criteria": ["it exists"],
                        "risk": "high",
                    },
                }
            )
        )
        rejected = harness.say(conversation, "do the risky thing")
        orchestrator.reject(rejected["mission_id"], "not allowed")
        reject_note = store.list_notifications(
            mission_id=rejected["mission_id"], limit=5
        )[0]
        assert reject_note["status"] == "rejected"
        assert "rejected" in reject_note["body"].lower()
        assert "not allowed" in reject_note["summary"]
        assert store.require_mission(rejected["mission_id"]).state == "rejected"

    def test_concurrent_missions_get_correctly_associated_notices(
        self, harness: Harness
    ) -> None:
        orchestrator = harness.orchestrator

        def implementer(request):
            time.sleep(0.1)
            name = f"{request.mission_id}.txt"
            (Path(request.workspace) / name).write_text(
                "done\n", encoding="utf-8"
            )
            return f"Created {name}."

        harness.set_implementer(implementer)
        harness.set_supervisor(
            mission_reply("First mission", ["Add first"]),
            mission_reply("Second mission", ["Add second"]),
        )
        harness.set_reviewer(review_reply("pass"), review_reply("pass"))
        one = orchestrator.start_conversation("one", str(harness.project.path))
        two = orchestrator.start_conversation("two", str(harness.project.path))
        orchestrator.start()
        orchestrator.say(one["conversation_id"], "add first")
        orchestrator.say(two["conversation_id"], "add second")
        assert harness.wait_for(
            lambda: len(orchestrator.store.list_missions(limit=10)) == 2
            and all(
                mission.state == MissionState.ACCEPTED.value
                for mission in orchestrator.store.list_missions(limit=10)
            ),
            timeout=60,
        )
        assert harness.wait_for(
            lambda: len(orchestrator.store.list_notifications(limit=10)) == 2,
            timeout=10,
        )
        by_conversation = {
            note["conversation_id"]: note
            for note in orchestrator.store.list_notifications(limit=10)
        }
        assert set(by_conversation) == {
            one["conversation_id"],
            two["conversation_id"],
        }
        for mission in orchestrator.store.list_missions(limit=10):
            note = by_conversation[mission.conversation_id]
            assert note["mission_id"] == mission.mission_id
            assert note["data"]["job_id"] == mission.mission_id
            assert note["data"]["title"] == mission.goal
            assert note["status"] == "completed"

    def test_recovery_backfills_once_and_pending_notice_survives_reopen(
        self, tmp_path: Path
    ) -> None:
        store = OrchestratorStore(tmp_path / "notifications.db")
        conversation = store.create_conversation("recover")
        mission = store.create_mission(
            goal="Recovered mission",
            conversation_id=conversation.conversation_id,
            project_path=str(tmp_path),
        )
        for state in (
            MissionState.READY,
            MissionState.SCHEDULED,
            MissionState.RUNNING,
            MissionState.IMPLEMENTATION_COMPLETE,
            MissionState.INTEGRATION_PENDING,
            MissionState.ACCEPTANCE_PENDING,
            MissionState.ACCEPTED,
        ):
            store.transition_mission(mission.mission_id, state)
        first = reconcile(store)
        assert first["notifications_created"] == 1
        notes = store.list_notifications(
            conversation_id=conversation.conversation_id, unread_only=True
        )
        assert len(notes) == 1
        assert notes[0]["mission_id"] == mission.mission_id
        assert store.require_mission(mission.mission_id).result[
            "completion_packet"
        ]["job_id"] == mission.mission_id
        second = reconcile(store)
        assert second["notifications_created"] == 0
        assert (
            len(
                store.list_notifications(
                    conversation_id=conversation.conversation_id, limit=10
                )
            )
            == 1
        )
        db_path = store.path
        store.close()
        reopened = OrchestratorStore(db_path)
        try:
            pending = reopened.list_notifications(
                conversation_id=conversation.conversation_id, unread_only=True
            )
            assert len(pending) == 1
            again = ensure_terminal_notification(reopened, mission.mission_id)
            assert again is not None
            assert (
                len(
                    reopened.list_notifications(
                        conversation_id=conversation.conversation_id, limit=10
                    )
                )
                == 1
            )
            assert reopened.unread_notification_count(
                conversation.conversation_id
            ) == 1
        finally:
            reopened.close()


class TestConcurrentBackgroundWork:
    def test_two_missions_finish_out_of_order_while_prompts_continue(
        self, harness: Harness
    ) -> None:
        orchestrator = harness.orchestrator
        orchestrator.config.lane_concurrency = {
            "interactive": 2,
            "planning": 2,
            "implementation": 2,
            "review": 2,
            "integration": 2,
            "maintenance": 1,
        }
        store = orchestrator.store
        slow_entered = threading.Event()
        release = threading.Event()

        def implementer(request):
            if "Slow mission" in request.prompt:
                slow_entered.set()
                assert release.wait(20)
                (Path(request.workspace) / "slow.txt").write_text(
                    "slow\n", encoding="utf-8"
                )
                return "Created slow.txt."
            (Path(request.workspace) / "fast.txt").write_text(
                "fast\n", encoding="utf-8"
            )
            return "Created fast.txt."

        harness.set_implementer(implementer)
        supervisor = harness.set_supervisor(
            mission_reply("Slow mission", ["Add slow.txt"]),
            mission_reply("Fast mission", ["Add fast.txt"]),
            task_reply("Quick task while slow runs"),
        )
        harness.set_reviewer(review_reply("pass"), review_reply("pass"))
        one = orchestrator.start_conversation("slow", str(harness.project.path))
        two = orchestrator.start_conversation("fast", str(harness.project.path))
        c1 = one["conversation_id"]
        c2 = two["conversation_id"]

        def mission_with_goal(goal: str):
            return next(
                mission
                for mission in store.list_missions(limit=20)
                if mission.goal == goal
            )

        orchestrator.start()
        try:
            orchestrator.say(c1, "start slow")
            assert slow_entered.wait(20), "slow mission did not start"
            orchestrator.say(c2, "start fast")
            assert harness.wait_for(
                lambda: any(
                    mission.goal == "Fast mission"
                    and mission.state == MissionState.ACCEPTED.value
                    for mission in store.list_missions(limit=20)
                ),
                timeout=30,
            ), "fast mission failed to finish first"
            slow = mission_with_goal("Slow mission")
            fast = mission_with_goal("Fast mission")
            assert slow.state == MissionState.RUNNING.value
            slow_notices = store.list_notifications(
                conversation_id=c1, limit=10
            )
            assert slow_notices == []
            assert harness.wait_for(
                lambda: len(
                    store.list_notifications(conversation_id=c2, limit=10)
                )
                == 1,
                timeout=10,
            )
            fast_note = store.list_notifications(
                conversation_id=c2, limit=10
            )[0]
            assert fast_note["mission_id"] == fast.mission_id
            # A retained follow-up on the finished job works while another
            # mission is still running.
            followup = orchestrator.say(c2, "did the tests pass?")
            assert followup["state"] == "completed"
            assert "PASS" in followup["reply"]
            assert "Fast mission" in followup["reply"]
            # An ordinary prompt on the busy conversation still runs.
            orchestrator.say(c1, "create a quick task")
            assert harness.wait_for(
                lambda: any(
                    task.title == "Quick task while slow runs"
                    for task in store.list_tasks(
                        conversation_id=c1, limit=20
                    )
                ),
                timeout=20,
            ), "prompt was blocked while a mission ran"
            # An active-job status question associates with the running job
            # and does not launch duplicate work or call the supervisor.
            status = orchestrator.say(c1, "how is the mission going?")
            assert status["state"] == "completed"
            assert "Slow mission" in status["reply"]
            assert "running" in status["reply"].lower()
            assert "no duplicate job" in status["reply"].lower()
            assert len(store.list_missions(limit=20)) == 2
            assert len(supervisor.requests) == 3
            release.set()
            assert harness.wait_for(
                lambda: any(
                    mission.goal == "Slow mission"
                    and mission.state == MissionState.ACCEPTED.value
                    for mission in store.list_missions(limit=20)
                ),
                timeout=30,
            )
            assert harness.wait_for(
                lambda: len(store.list_notifications(limit=10)) == 2,
                timeout=10,
            )
            slow_final = mission_with_goal("Slow mission")
            slow_note = store.list_notifications(
                mission_id=slow_final.mission_id, limit=5
            )[0]
            fast_again = store.get_notification(fast_note["notification_id"])
            assert fast_again == fast_note
            assert fast_note["created_at"] <= slow_note["created_at"]
            assert fast_note["mission_id"] == fast.mission_id
            assert slow_note["mission_id"] == slow_final.mission_id
            assert len(store.list_notifications(conversation_id=c1, limit=10)) == 1
            assert len(store.list_notifications(conversation_id=c2, limit=10)) == 1
            assert all(
                message.content != slow_note["body"]
                for message in store.list_messages(c2, limit=50)
            )
        finally:
            release.set()
            orchestrator.stop(timeout=10)

    def test_restart_preserves_pending_notice_and_retained_followup_via_http(
        self, tmp_path: Path, project: Project
    ) -> None:
        config, _ = make_config(tmp_path, project.path)
        orchestrator = Orchestrator(config)
        harness = _wire_harness(orchestrator, project)
        harness.set_supervisor(
            mission_reply("Restart mission", ["Add restart.txt"])
        )
        harness.set_implementer(_write_file(harness, "restart.txt"))
        harness.set_reviewer(review_reply("pass"))
        client = _client_for(orchestrator)
        closed = False
        try:
            conversation_id = client.post(
                "/api/conversations",
                json={"title": "restart", "project_path": str(project.path)},
            ).json()["conversation_id"]
            posted = client.post(
                f"/api/conversations/{conversation_id}/messages",
                json={"text": "start restart mission"},
            )
            assert posted.status_code == 202
            harness.drain()
            missions = client.get("/api/missions").json()["missions"]
            assert len(missions) == 1
            mission_id = missions[0]["mission_id"]
            assert missions[0]["state"] == "accepted"
            listed = client.get(
                f"/api/conversations/{conversation_id}/notifications"
            ).json()
            assert listed["unread"] == 1
            assert len(listed["notifications"]) == 1
            notification_id = listed["notifications"][0]["notification_id"]
            messages_before = client.get(
                f"/api/conversations/{conversation_id}/messages"
            ).json()["messages"]
            assert any(
                "background" in item["content"].lower()
                for item in messages_before
                if item["role"] == "assistant"
            )
            assert (
                sum(
                    1
                    for item in messages_before
                    if item["content"] == listed["notifications"][0]["body"]
                )
                == 1
            )
            sessions_before = len(
                orchestrator.store.list_sessions(mission_id=mission_id, limit=20)
            )
            message_count_before = len(messages_before)
            client.close()
            orchestrator.close()
            closed = True

            restarted = Orchestrator(config)
            restarted.start()
            client2 = _client_for(restarted)
            try:
                assert restarted.recovery_report["notifications_created"] == 0
                listed2 = client2.get(
                    f"/api/conversations/{conversation_id}/notifications"
                ).json()
                assert listed2["unread"] == 1
                assert len(listed2["notifications"]) == 1
                assert listed2["notifications"][0]["notification_id"] == (
                    notification_id
                )
                messages_after = client2.get(
                    f"/api/conversations/{conversation_id}/messages"
                ).json()["messages"]
                assert len(messages_after) == message_count_before
                assert (
                    sum(
                        1
                        for item in messages_after
                        if item["content"] == listed2["notifications"][0]["body"]
                    )
                    == 1
                )
                detail = client2.get(
                    f"/api/missions/{mission_id}"
                ).json()
                assert len(detail["notifications"]) == 1
                packet = detail["mission"]["result"]["completion_packet"]
                assert packet["job_id"] == mission_id
                assert {"kind": "file", "path": "restart.txt"} in packet["artifacts"]
                status = client2.get("/api/missions/status").json()
                assert status["notifications"] == {"unread": 1, "total": 1}
                assert status["recovery"]["notifications_created"] == 0
                followup = client2.post(
                    f"/api/conversations/{conversation_id}/messages",
                    json={"text": "show me the test results"},
                )
                assert followup.status_code == 202
                payload = followup.json()
                assert payload["state"] == "completed"
                assert "PASS" in payload["reply"]
                assert "Restart mission" in payload["reply"]
                assert len(restarted.store.list_missions(limit=10)) == 1
                assert (
                    len(
                        restarted.store.list_sessions(
                            mission_id=mission_id, limit=20
                        )
                    )
                    == sessions_before
                )
                first_read = client2.post(
                    f"/api/conversations/{conversation_id}/notifications/"
                    f"{notification_id}/read"
                ).json()
                assert first_read["read"] is True
                second_read = client2.post(
                    f"/api/conversations/{conversation_id}/notifications/"
                    f"{notification_id}/read"
                ).json()
                assert second_read["read_at"] == first_read["read_at"]
                status2 = client2.get("/api/missions/status").json()
                assert status2["notifications"] == {"unread": 0, "total": 1}
                unread = client2.get(
                    "/api/notifications",
                    params={
                        "conversation_id": conversation_id,
                        "unread_only": True,
                    },
                ).json()
                assert unread == {"notifications": [], "unread": 0}
            finally:
                client2.close()
                restarted.close()
        finally:
            if not closed:
                client.close()
                orchestrator.close()

    def test_restart_backfills_missing_notice_and_http_routes_report_it(
        self, tmp_path: Path, project: Project
    ) -> None:
        config, _ = make_config(tmp_path, project.path)
        store = OrchestratorStore(config.db_path)
        conversation = store.create_conversation("backfill")
        mission = store.create_mission(
            goal="Backfill mission",
            conversation_id=conversation.conversation_id,
            project_path=str(project.path),
        )
        for state in (
            MissionState.READY,
            MissionState.SCHEDULED,
            MissionState.RUNNING,
            MissionState.IMPLEMENTATION_COMPLETE,
            MissionState.INTEGRATION_PENDING,
            MissionState.ACCEPTANCE_PENDING,
            MissionState.ACCEPTED,
        ):
            store.transition_mission(mission.mission_id, state)
        store.close()
        cid = conversation.conversation_id
        mid = mission.mission_id
        orchestrator = Orchestrator(config)
        client = _client_for(orchestrator)
        orchestrator.start()
        try:
            assert orchestrator.recovery_report["notifications_created"] == 1
            status = client.get("/api/missions/status").json()
            assert status["recovery"]["notifications_created"] == 1
            assert status["notifications"] == {"unread": 1, "total": 1}
            listed = client.get(
                f"/api/conversations/{cid}/notifications"
            ).json()
            assert listed["unread"] == 1
            assert len(listed["notifications"]) == 1
            note = listed["notifications"][0]
            assert note["mission_id"] == mid
            assert "finished" in note["body"].lower()
            detail = client.get(f"/api/missions/{mid}").json()
            assert len(detail["notifications"]) == 1
            packet = detail["mission"]["result"]["completion_packet"]
            assert packet["job_id"] == mid
            assert packet["status"] == "completed"
            messages = client.get(
                f"/api/conversations/{cid}/messages"
            ).json()["messages"]
            assert (
                sum(
                    1
                    for item in messages
                    if item["content"] == note["body"]
                )
                == 1
            )
            notification_id = note["notification_id"]
        finally:
            client.close()
            orchestrator.close()

        restarted = Orchestrator(config)
        restarted.start()
        client2 = _client_for(restarted)
        try:
            assert restarted.recovery_report["notifications_created"] == 0
            listed2 = client2.get(
                f"/api/conversations/{cid}/notifications"
            ).json()
            assert listed2["unread"] == 1
            assert len(listed2["notifications"]) == 1
            assert listed2["notifications"][0]["notification_id"] == (
                notification_id
            )
            messages2 = client2.get(
                f"/api/conversations/{cid}/messages"
            ).json()["messages"]
            assert (
                sum(
                    1
                    for item in messages2
                    if item["content"] == note["body"]
                )
                == 1
            )
            status2 = client2.get("/api/missions/status").json()
            assert status2["notifications"] == {"unread": 1, "total": 1}
            assert status2["recovery"]["notifications_created"] == 0
            marked = client2.post(
                f"/api/conversations/{cid}/notifications/"
                f"{notification_id}/read"
            ).json()
            assert marked["read"] is True
            status3 = client2.get("/api/missions/status").json()
            assert status3["notifications"] == {"unread": 0, "total": 1}
            unread = client2.get(
                "/api/notifications",
                params={"conversation_id": cid, "unread_only": True},
            ).json()
            assert unread == {"notifications": [], "unread": 0}
        finally:
            client2.close()
            restarted.close()


class TestRetainedFollowUps:
    def test_follow_up_answers_from_retained_packet_without_new_run(
        self, harness: Harness, conversation: str
    ) -> None:
        mission_id = _run_accepted_mission(harness, conversation)
        orchestrator = harness.orchestrator
        implementer = harness.runtimes["implementer"]
        requests_before = len(implementer.requests)
        calls_before = len(orchestrator.audit(limit=500))
        tests = harness.say(conversation, "show me the test results")
        assert tests["state"] == "completed"
        assert "test" in tests["reply"].lower()
        assert "PASS" in tests["reply"]
        change = harness.say(conversation, "what did it change?")
        assert change["state"] == "completed"
        assert "greet.txt" in change["reply"]
        passed = harness.say(conversation, "did the tests pass?")
        assert passed["state"] == "completed"
        assert "PASS" in passed["reply"]
        assert len(implementer.requests) == requests_before
        assert len(orchestrator.audit(limit=500)) > calls_before
        followups = [
            event
            for event in orchestrator.audit(limit=500)
            if event["event_type"] == "completion_followup_answered"
        ]
        assert len(followups) == 3
        assert all(event["data"]["answered"] for event in followups)
        assert all(event["mission_id"] == mission_id for event in followups)
        messages = orchestrator.store.list_messages(conversation, limit=20)
        answers = [message for message in messages if message.content == tests["reply"]]
        assert answers and answers[-1].mission_ids == [mission_id]

    def test_missing_detail_is_reported_without_retrieval(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_implementer(lambda request: "did not change files")
        harness.set_supervisor(mission_reply("Nothing changed", ["Do nothing"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "do nothing")
        mission = harness.orchestrator.store.require_mission(result["mission_id"])
        assert mission.state == MissionState.FAILED.value
        requests_before = len(harness.runtimes["implementer"].requests)
        sessions_before = len(
            harness.orchestrator.store.list_sessions(
                mission_id=mission.mission_id, limit=20
            )
        )
        reply = harness.say(conversation, "what did it change?")
        assert reply["state"] == "completed"
        assert "does not include change details" in reply["reply"].lower()
        assert "did not start a new run" in reply["reply"].lower()
        assert len(harness.runtimes["implementer"].requests) == requests_before
        assert (
            len(
                harness.orchestrator.store.list_sessions(
                    mission_id=mission.mission_id, limit=20
                )
            )
            == sessions_before
        )

    def test_ambiguous_follow_up_asks_which_job_and_named_follow_up_resolves(
        self, harness: Harness, conversation: str
    ) -> None:
        def implementer(request):
            name = f"{request.mission_id}.txt"
            (Path(request.workspace) / name).write_text(
                "done\n", encoding="utf-8"
            )
            return f"Created {name}."

        harness.set_implementer(implementer)
        harness.set_supervisor(
            mission_reply("Add one", ["Add one"]),
            mission_reply("Add two", ["Add two"]),
        )
        harness.set_reviewer(review_reply("pass"), review_reply("pass"))
        first = harness.say(conversation, "add one")
        second = harness.say(conversation, "add two")
        assert first["mission_id"] and second["mission_id"]
        assert first["mission_id"] != second["mission_id"]
        requests_before = len(harness.runtimes["implementer"].requests)
        question = harness.say(conversation, "show me the test results")
        assert question["state"] == "completed"
        assert "more than one recent job" in question["reply"].lower()
        assert "which one" in question["reply"].lower()
        assert "Add one" in question["reply"]
        assert "Add two" in question["reply"]
        resolved = harness.say(
            conversation, "show me the test results for Add one"
        )
        assert resolved["state"] == "completed"
        assert "Add one" in resolved["reply"]
        assert "PASS" in resolved["reply"]
        assert len(harness.runtimes["implementer"].requests) == requests_before

    def test_local_mode_answers_follow_up_without_model_call(
        self, tmp_path: Path, project: Project
    ) -> None:
        harness, fake = make_local(tmp_path, project)
        try:
            harness.set_implementer(_write_file(harness, "local.txt"))
            harness.set_supervisor(
                mission_reply("Add a local file", ["Add local.txt"])
            )
            harness.set_reviewer(review_reply("pass"))
            conversation = harness.orchestrator.start_conversation(
                "local-notify", str(project.path)
            )["conversation_id"]
            fake.replies = [
                interp(
                    "create_work_item",
                    [
                        op_create_work_item(
                            "Add a local file",
                            runnable=True,
                            acceptance_criteria=["local.txt exists"],
                        )
                    ],
                )
            ]
            result = harness.say(conversation, "Add a local file")
            assert result["state"] == "completed"
            mission_id = result["mission_id"]
            assert mission_id
            replies = [
                message.content
                for message in harness.orchestrator.store.list_messages(
                    conversation
                )
                if message.role == "assistant"
            ]
            assert "background" in replies[0].lower()
            assert "finished" in replies[-1].lower()
            calls_before = fake.calls
            implementer_calls = len(harness.runtimes["implementer"].requests)
            followup = harness.say(conversation, "show me the test results")
            assert followup["state"] == "completed"
            assert "PASS" in followup["reply"]
            assert fake.calls == calls_before
            assert len(harness.runtimes["implementer"].requests) == implementer_calls
        finally:
            close_local(harness)


class TestTerminalOutcomesApi:
    def test_all_terminal_outcomes_have_one_accurate_notice_through_http(
        self, harness: Harness
    ) -> None:
        orchestrator = harness.orchestrator
        project = harness.project
        store = orchestrator.store

        def implementer(request):
            if "Accept through api" in request.prompt:
                (Path(request.workspace) / "api-accepted.txt").write_text(
                    "accepted\n", encoding="utf-8"
                )
                return "Created api-accepted.txt."
            return "did nothing"

        harness.set_implementer(implementer)
        harness.set_reviewer(review_reply("pass"))
        client = _client_for(orchestrator)

        def new_conversation(title: str) -> str:
            response = client.post(
                "/api/conversations", json={"title": title}
            )
            assert response.status_code == 201
            return response.json()["conversation_id"]

        accepted_cid = new_conversation("accepted")
        accepted = client.post(
            "/api/missions",
            json={
                "goal": "Accept through api",
                "project_path": str(project.path),
                "conversation_id": accepted_cid,
                "plan": ["Add api-accepted.txt"],
                "acceptance_criteria": ["the change is in the project"],
            },
        )
        assert accepted.status_code == 201
        accepted_id = accepted.json()["mission_id"]
        failed_cid = new_conversation("failed")
        failed = client.post(
            "/api/missions",
            json={
                "goal": "Fail through api",
                "project_path": str(project.path),
                "conversation_id": failed_cid,
                "plan": ["Do nothing"],
                "acceptance_criteria": ["the change is in the project"],
            },
        )
        assert failed.status_code == 201
        failed_id = failed.json()["mission_id"]
        harness.drain()
        cancelled_cid = new_conversation("cancelled")
        cancelled = client.post(
            "/api/missions",
            json={
                "goal": "Cancel through api",
                "project_path": str(project.path),
                "conversation_id": cancelled_cid,
                "plan": ["Do not run"],
                "acceptance_criteria": ["never"],
                "run": False,
            },
        )
        assert cancelled.status_code == 201
        cancelled_id = cancelled.json()["mission_id"]
        cancelled_response = client.post(
            f"/api/missions/{cancelled_id}/cancel",
            json={"reason": "cancelled via api"},
        )
        assert cancelled_response.status_code == 200
        rejected_cid = new_conversation("rejected")
        rejected = client.post(
            "/api/missions",
            json={
                "goal": "Reject through api",
                "project_path": str(project.path),
                "conversation_id": rejected_cid,
                "plan": ["Risky step"],
                "acceptance_criteria": ["never"],
                "risk": "high",
            },
        )
        assert rejected.status_code == 201
        rejected_id = rejected.json()["mission_id"]
        rejected_response = client.post(
            f"/api/missions/{rejected_id}/reject",
            json={"reason": "rejected via api"},
        )
        assert rejected_response.status_code == 200

        outcomes = [
            ("completed", "accepted", accepted_id, accepted_cid, "finished"),
            ("failed", "failed", failed_id, failed_cid, "failed"),
            ("cancelled", "cancelled", cancelled_id, cancelled_cid, "cancelled"),
            ("rejected", "rejected", rejected_id, rejected_cid, "rejected"),
        ]
        for status, state, mission_id, cid, phrase in outcomes:
            detail = client.get(f"/api/missions/{mission_id}").json()
            assert detail["mission"]["state"] == state
            notices = client.get(
                f"/api/conversations/{cid}/notifications"
            ).json()
            assert notices["unread"] == 1
            assert len(notices["notifications"]) == 1
            note = notices["notifications"][0]
            assert note["notification_id"] == notification_id_for(mission_id)
            assert note["mission_id"] == mission_id
            assert note["status"] == status
            assert phrase in note["body"].lower()
            if status == "completed":
                assert "finished" in note["body"].lower()
            else:
                assert "finished" not in note["body"].lower()
            assert "success" not in note["body"].lower()
            packet = note["data"]
            assert packet["job_id"] == mission_id
            assert packet["status"] == status
            assert packet["mission_state"] == state
            assert packet["title"]
            assert packet["summary"].strip()
            assert packet["details"]
            assert all(
                item["key"] and item["title"] and len(item["content"]) <= 500
                for item in packet["details"]
            )
            assert len(detail["notifications"]) == 1
            if status == "failed":
                assert "no change" in packet["summary"].lower()
            if status == "cancelled":
                assert "cancelled via api" in packet["summary"]
            if status == "rejected":
                assert "rejected via api" in packet["summary"]
            artifacts = packet["artifacts"]
            assert isinstance(artifacts, list)
            if status == "completed":
                assert {
                    "kind": "file",
                    "path": "api-accepted.txt",
                } in artifacts
            for artifact in artifacts:
                kind = artifact["kind"]
                if kind == "workspace":
                    assert Path(artifact["path"]).exists()
                elif kind == "file":
                    assert (project.path / artifact["path"]).exists()
                elif kind == "change":
                    assert any(
                        change["change_id"] == artifact["id"]
                        for change in detail["changes"]
                    )
                elif kind == "revision":
                    assert git(project.path, "cat-file", "-t", artifact["id"]) == (
                        "commit"
                    )
                elif kind == "session":
                    assert any(
                        session["session_id"] == artifact["id"]
                        for session in detail["sessions"]
                    )
                else:
                    raise AssertionError(f"unknown artifact kind {kind}")

        # Repeating a terminal control does not duplicate the notice.
        repeat = client.post(
            f"/api/missions/{cancelled_id}/cancel",
            json={"reason": "again"},
        )
        assert repeat.status_code == 200
        again = client.get(
            f"/api/conversations/{cancelled_cid}/notifications"
        ).json()
        assert len(again["notifications"]) == 1
        assert again["unread"] == 1
        cancel_messages = client.get(
            f"/api/conversations/{cancelled_cid}/messages"
        ).json()["messages"]
        assert (
            sum(
                1
                for item in cancel_messages
                if item["content"] == again["notifications"][0]["body"]
            )
            == 1
        )
        stored = store.list_notifications(
            conversation_id=cancelled_cid, limit=10
        )
        assert len(stored) == 1


class TestNotificationApi:
    def test_notifications_can_be_listed_read_and_survive_reconnect(
        self, harness: Harness, conversation: str
    ) -> None:
        mission_id = _run_accepted_mission(harness, conversation)
        app = FastAPI()
        app.include_router(
            create_mission_router(orchestrator_factory=lambda: harness.orchestrator)
        )
        client = TestClient(app)
        listed = client.get(
            f"/api/conversations/{conversation}/notifications"
        )
        assert listed.status_code == 200
        body = listed.json()
        assert body["unread"] == 1
        assert [item["mission_id"] for item in body["notifications"]] == [mission_id]
        assert body["notifications"][0]["read"] is False
        # A reconnect sees the same pending notice.
        again = client.get(
            f"/api/conversations/{conversation}/notifications?unread_only=true"
        ).json()
        assert again["unread"] == 1
        assert len(again["notifications"]) == 1
        notification_id = body["notifications"][0]["notification_id"]
        marked = client.post(
            f"/api/conversations/{conversation}/notifications/"
            f"{notification_id}/read"
        )
        assert marked.status_code == 200
        assert marked.json()["read"] is True
        unread = client.get(
            f"/api/conversations/{conversation}/notifications?unread_only=true"
        ).json()
        assert unread == {"notifications": [], "unread": 0}
        all_notices = client.get("/api/notifications").json()
        assert all_notices["unread"] == 0
        assert len(all_notices["notifications"]) == 1
        missing = client.post(
            f"/api/conversations/{conversation}/notifications/notif-missing/read"
        )
        assert missing.status_code == 404
        detail = client.get(f"/api/missions/{mission_id}").json()
        assert detail["notifications"][0]["mission_id"] == mission_id
        assert detail["mission"]["result"]["completion_packet"]["job_id"] == mission_id
        status = client.get("/api/missions/status").json()
        assert status["notifications"]["total"] >= 1
