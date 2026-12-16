"""Task readbacks through conversation ingress and persisted follow-up state."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from tests.orchestrator.local_helpers import (
    close_local,
    interp,
    make_local,
    op_cancel_work_item,
    op_update_work_item,
)
from ultron.orchestrator import questions
from ultron.orchestrator.store import MAX_PAGE
from ultron.server.orchestrator_app import create_orchestrator_app


@pytest.fixture
def session(tmp_path, project, monkeypatch):
    h, model = make_local(tmp_path, project, local_compact_context=True)
    monkeypatch.setattr(
        questions, "_search", lambda *_: pytest.fail("unexpected web lookup")
    )
    with TestClient(
        create_orchestrator_app(orchestrator_factory=lambda: h.orchestrator)
    ) as client:
        cid = client.post("/api/conversations", json={}).json()["conversation_id"]
        yield h, model, client, cid
    close_local(h)


@pytest.mark.parametrize(
    "endpoint,key", [("messages", "text"), ("speech", "transcript")]
)
def test_cancel_then_read_in_submission_order(session, endpoint, key, monkeypatch):
    h, model, client, cid = session
    store = h.orchestrator.store
    now = datetime.fromisoformat("2026-12-15T10:00:00-08:00").timestamp()
    monkeypatch.setattr("ultron.orchestrator.store._now", lambda: now)
    item = store.create_work_item(
        conversation_id=cid,
        title="Study for math final",
        due_at="2026-12-16T14:00:00-08:00",
    )
    model.replies.append(
        interp("cancel_work_item", [op_cancel_work_item(item.work_item_id)])
    )

    def send(text, mid):
        return client.post(
            f"/api/conversations/{cid}/{endpoint}",
            headers={"X-OpenJarvis-Timezone": "America/Los_Angeles"},
            json={key: text, "message_id": mid},
        ).json()

    assert "Study for math final" in send("show tasks for tomorrow", "before")["reply"]
    assert send("delete that task.", "cancel")["queued"]
    assert send("what tasks do I have for tomorrow?", "list")["queued"]
    assert send("What task is it?", "follow")["queued"]
    h.drain()
    assert (
        send("what tasks do I have for tomorrow?", "list")["reply"]
        == "You have no tasks due tomorrow."
    )
    assert (
        send("What task is it?", "follow")["reply"]
        == "There isn’t a task due tomorrow."
    )
    for n, text in enumerate(
        (
            "Can I ask some details?",
            "Can you give me the details?",
            "Give me the details.",
        )
    ):
        assert send(text, f"empty-{n}")["reply"] == "There isn’t a task due tomorrow."
    expected = (
        "“Study for math final” was cancelled. It was due December 16 "
        "at 2:00 PM PST. No notes were saved."
    )
    assert (
        send("What were the details of the math task?", "history")["reply"] == expected
    )
    assert send("Tell me about the cancelled math task", "named")["reply"] == expected
    assert send("Can you give me the details?", "again")["reply"] == expected
    assert send("Can you give me the details?", "again")["reply"] == expected
    assert len(store.list_messages(cid)) == 20
    assert store.get_work_item(item.work_item_id).version == 2
    assert len(store.list_work_items(conversation_id=cid)) == 1
    assert store.list_missions(conversation_id=cid) == []
    assert model.calls == 1


def test_calendar_day_and_filters_before_limit(session, monkeypatch):
    h, model, client, cid = session
    store = h.orchestrator.store
    # 23:59:59 Pacific on the day before clocks advance. Tomorrow has 23 hours.
    now = datetime.fromisoformat("2026-03-07T23:59:59-08:00").timestamp()
    monkeypatch.setattr("ultron.orchestrator.store._now", lambda: now)
    with store.transaction():
        for i in range(MAX_PAGE + 1):
            store.create_work_item(
                conversation_id=cid, title=f"undated {i}", priority=90
            )
        for title, due, state in [
            ("Before", "2026-03-08T07:59:59Z", "open"),
            ("Start", "2026-03-08T08:00:00Z", "blocked"),
            ("End", "2026-03-09T06:59:59Z", "in_progress"),
            ("After", "2026-03-09T07:00:00Z", "open"),
            ("Finished", "2026-03-08T12:00:00Z", "done"),
        ]:
            item = store.create_work_item(conversation_id=cid, title=title, due_at=due)
            if state != "open":
                store.update_work_item(item.work_item_id, {"state": state})
        second = store.create_conversation().conversation_id
        store.create_work_item(
            conversation_id=second, title="Private", due_at="2026-03-08T12:00:00Z"
        )

    def ask(text):
        return client.post(
            f"/api/conversations/{cid}/messages",
            headers={"X-OpenJarvis-Timezone": "America/Los_Angeles"},
            json={"text": text},
        ).json()["reply"]

    assert (
        ask("How many tasks do I have for tomorrow?")
        == "You have 2 tasks due tomorrow."
    )
    reply = ask("What's due tomorrow?")
    assert "Start — due March 8 at 12:00 AM PST" in reply
    assert "End — due March 8 at 11:59 PM PDT" in reply
    assert all(x not in reply for x in ("Before", "After", "Finished", "Private"))
    assert "Finished" in ask("Show my completed tasks for tomorrow")
    assert "You have 2 tasks" in ask("Could you show me tomorrow's tasks?")
    assert ask("How many tasks are scheduled?") == "You have 4 tasks with a deadline."
    assert "couldn't find a task" in ask("details of the Private task")
    assert model.calls == 0


def test_read_paraphrases_and_compound_mutation(session):
    h, model, _, cid = session
    store = h.orchestrator.store
    item = store.create_work_item(
        conversation_id=cid, title="Renew passport", description="Bring photos."
    )
    for text in ("my tasks", "show tasks", "tasks", "Give me a list of my tasks"):
        assert "Renew passport" in h.say(cid, text)["reply"]
    for text in (
        "what are the details?",
        "Details for Renew passport",
        "Tell me about the passport task",
        "Can I ask some details?",
    ):
        assert "Bring photos." in h.say(cid, text)["reply"]
    assert model.calls == 0
    model.replies.append(
        interp("cancel_work_item", [op_cancel_work_item(item.work_item_id)])
    )
    h.say(cid, "Tell me about the passport task and then cancel it")
    assert store.require_work_item(item.work_item_id).state == "cancelled"
    assert model.calls == 1


def test_selection_refresh_mutation_and_adjacent_topics(session):
    h, model, _, cid = session
    store = h.orchestrator.store

    def ask(text):
        return h.say(cid, text)["reply"]

    store.create_task(conversation_id=cid, title="Legacy step")
    assert "Legacy step" in ask("/tasks")
    first = store.create_work_item(conversation_id=cid, title="Review", priority=90)
    second = store.create_work_item(
        conversation_id=cid,
        title="Review",
        description="Old notes",
        acceptance_criteria=["Check totals"],
    )
    run = store.create_mission(conversation_id=cid, goal="Build report")
    for state in ("ready", "scheduled", "running"):
        store.transition_mission(run.mission_id, state)
    prior = store.create_mission(conversation_id=cid, goal="Prior report")
    for state in (
        "ready",
        "scheduled",
        "running",
        "implementation_complete",
        "review_pending",
        "integration_pending",
        "acceptance_pending",
        "accepted",
    ):
        store.transition_mission(prior.mission_id, state)
    store.add_notification(
        "done",
        conversation_id=cid,
        mission_id=prior.mission_id,
        title="Prior report",
        status="accepted",
        summary="Delivered report",
    )
    assert "Legacy step" not in ask("my tasks")
    reply = ask("Details of the Review task")
    assert "Which task" in reply
    assert first.work_item_id in reply and second.work_item_id in reply
    store.update_work_item(second.work_item_id, {"description": "New notes"})
    assert "New notes" in ask("the second one")
    reply = ask("Can you give me the details?")
    assert "Check totals" in reply and "New notes" in reply
    assert model.calls == 0
    model.replies.append(
        interp(
            "update_work_item",
            [
                op_update_work_item(
                    second.work_item_id, 2, due_at="2026-12-18T12:00:00-08:00"
                )
            ],
        )
    )
    ask("Can you move it to Friday?")
    assert model.calls == 1 and second.work_item_id in model.prompts[-1]
    assert store.get_work_item(second.work_item_id).version == 3
    assert ask("what is two plus two?") == "4"
    assert "Prior report" in ask("show me the test results")
    store.set_preference(
        cid,
        "local_interpretation_state",
        {
            "pending_clarification": {
                "question": "Which project?",
                "candidate_entities": [],
            }
        },
    )
    model.replies.append(
        interp(
            "clarify",
            clarification_required=True,
            clarification_question="Which project?",
        )
    )
    assert ask("my tasks") == "Which project?"
    assert model.calls == 2


def test_followup_after_restart(tmp_path, project):
    h, _ = make_local(tmp_path, project)
    try:
        store = h.orchestrator.store
        cid = store.create_conversation().conversation_id
        store.create_work_item(
            conversation_id=cid, title="Pay rent", description="Use the portal."
        )
        assert "Pay rent" in h.say(cid, "list tasks")["reply"]
    finally:
        close_local(h)
    h, model = make_local(tmp_path, project)
    try:
        h.orchestrator.conversations.local_interpreter = None
        assert "Use the portal." in h.say(cid, "Give me the details.")["reply"]
        assert model.calls == 0
    finally:
        close_local(h)
