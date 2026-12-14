"""Restart, idempotency and queue-exclusivity tests on real SQLite state."""

from __future__ import annotations

import threading
from pathlib import Path

from tests.orchestrator.conftest import Harness, mission_reply, review_reply
from ultron.orchestrator.models import MissionState
from ultron.orchestrator.store import OrchestratorStore


def _writing_implementer(harness: Harness, calls: list[str], name: str = "greet.txt"):
    def handler(request):
        calls.append(request.workspace)
        target = Path(request.workspace) / name
        target.write_text("hello from the mission\n", encoding="utf-8")
        return f"Created {name}."

    harness.set_implementer(handler)


def _audit_types(harness: Harness, mission_id: str) -> list[str]:
    return [
        event["event_type"]
        for event in harness.orchestrator.audit(mission_id=mission_id, limit=500)
    ]


class TestRestartResume:
    def test_a_crash_after_integration_resumes_review_and_accepts(
        self, harness: Harness, conversation: str
    ) -> None:
        calls: list[str] = []
        _writing_implementer(harness, calls)
        harness.set_supervisor(mission_reply("Add a greeting file", ["Add greet.txt"]))
        harness.set_reviewer(review_reply("pass"), review_reply("pass"))
        scheduler = harness.orchestrator.scheduler
        original = scheduler._accept
        state = {"failed": False}

        def crash_once(mission, record, review):
            if not state["failed"]:
                state["failed"] = True
                raise RuntimeError("simulated crash after integration")
            return original(mission, record, review)

        scheduler._accept = crash_once
        result = harness.say(conversation, "add a greeting file")
        mission_id = result["mission_id"]
        store = harness.orchestrator.store
        mission = store.require_mission(mission_id)
        assert mission.state == MissionState.ACCEPTANCE_PENDING.value
        # The change is already on the canonical project: recovery must not
        # integrate it again, only continue the review.
        assert harness.project.read("greet.txt") == "hello from the mission\n"
        head_after_integration = harness.project.head()

        report = harness.orchestrator.scheduler.recover()
        assert mission_id in report["missions_paused"]
        assert store.require_mission(mission_id).state == MissionState.PAUSED.value

        harness.orchestrator.resume(mission_id)
        harness.drain()
        resumed = store.require_mission(mission_id)
        assert resumed.state == MissionState.ACCEPTED.value
        assert harness.project.head() == head_after_integration
        assert harness.project.is_clean() is True
        assert len(calls) == 1
        assert _audit_types(harness, mission_id).count("change_integrated") == 1

    def test_a_crash_between_submission_and_integration_does_not_reimplement(
        self, harness: Harness, conversation: str
    ) -> None:
        calls: list[str] = []
        _writing_implementer(harness, calls)
        harness.set_supervisor(mission_reply("Add a greeting file", ["Add greet.txt"]))
        harness.set_reviewer(review_reply("pass"))
        scheduler = harness.orchestrator.scheduler
        original = scheduler._integrate
        state = {"failed": False}

        def crash_once(item):
            if not state["failed"]:
                state["failed"] = True
                raise RuntimeError("simulated crash before integration")
            return original(item)

        scheduler._integrate = crash_once
        result = harness.say(conversation, "add a greeting file")
        mission_id = result["mission_id"]
        store = harness.orchestrator.store
        assert store.require_mission(mission_id).state == (
            MissionState.INTEGRATION_PENDING.value
        )
        assert harness.project.exists("greet.txt") is False

        report = harness.orchestrator.scheduler.recover()
        assert mission_id in report["missions_paused"]
        harness.orchestrator.resume(mission_id)
        harness.drain()

        assert store.require_mission(mission_id).state == MissionState.ACCEPTED.value
        assert len(calls) == 1, "the implementer must not run twice for one change"
        assert len(store.list_changes(mission_id=mission_id, limit=10)) == 1
        assert harness.project.read("greet.txt") == "hello from the mission\n"

    def test_an_accepted_mission_is_not_integrated_twice(
        self, harness: Harness, conversation: str
    ) -> None:
        calls: list[str] = []
        _writing_implementer(harness, calls)
        harness.set_supervisor(mission_reply("Add a greeting file", ["Add greet.txt"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "add a greeting file")
        mission_id = result["mission_id"]
        store = harness.orchestrator.store
        mission = store.require_mission(mission_id)
        assert mission.state == MissionState.ACCEPTED.value
        head = harness.project.head()
        changes = store.list_changes(mission_id=mission_id, limit=10)
        assert len(changes) == 1
        original = harness.orchestrator.cim.get(changes[0].change_id)

        # A retried submission after a crash sees the same patch again.
        resumed = harness.orchestrator.scheduler._submit_change(
            mission,
            mission.workspace_id,
            original.proposal.summary,
            "",
            change_id="change-retried-after-crash",
        )
        harness.drain()
        assert resumed.status == "submitted"
        assert resumed.detail == original.change_id
        assert harness.project.head() == head
        assert store.require_mission(mission_id).state == MissionState.ACCEPTED.value
        assert "change_deduplicated" in _audit_types(harness, mission_id)
        integrated = [
            change
            for change in store.list_changes(mission_id=mission_id, limit=10)
            if change.status == "integrated"
        ]
        assert len(integrated) == 1

    def test_a_cancelled_queued_mission_never_starts(
        self, harness: Harness
    ) -> None:
        calls: list[str] = []
        _writing_implementer(harness, calls)
        created = harness.orchestrator.create_mission(
            "Add a greeting file",
            plan=["Add greet.txt"],
            acceptance_criteria=["greet.txt exists"],
        )
        harness.orchestrator.cancel(created["mission_id"], "not needed")
        harness.drain()
        mission = harness.orchestrator.store.require_mission(created["mission_id"])
        assert mission.state == MissionState.CANCELLED.value
        assert calls == []
        assert harness.project.exists("greet.txt") is False
        assert harness.project.is_clean() is True


class TestQueueClaims:
    def test_two_store_instances_cannot_claim_the_same_job(
        self, tmp_path: Path
    ) -> None:
        db = str(tmp_path / "queue.db")
        first = OrchestratorStore(db)
        second = OrchestratorStore(db)
        try:
            for index in range(20):
                first.enqueue(
                    lane="implementation",
                    kind="run_mission",
                    payload={"n": index},
                    dedupe_key=f"job-{index}",
                )
            claimed: list[str] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def worker(store: OrchestratorStore) -> None:
                try:
                    while True:
                        item = store.claim_next("implementation", "worker")
                        if item is None:
                            return
                        with lock:
                            claimed.append(item.id)
                except BaseException as exc:  # noqa: BLE001 - reported below
                    errors.append(exc)

            threads = [
                threading.Thread(target=worker, args=(first,)),
                threading.Thread(target=worker, args=(second,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            assert errors == []
            assert len(claimed) == 20
            assert len(set(claimed)) == 20
            running = [
                item
                for item in first.list_queue(limit=100)
                if item.status == "running"
            ]
            assert len(running) == 20
        finally:
            first.close()
            second.close()
