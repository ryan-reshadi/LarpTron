"""Follow-up, reference and cross-conversation isolation tests."""

from __future__ import annotations

import json

import pytest

from tests.orchestrator.conftest import (
    Harness,
    task_reply,
    update_reply,
)
from ultron.orchestrator.context import build_context, resolve_reference
from ultron.orchestrator.models import OrchestratorError
from ultron.orchestrator.proposals import parse_proposal


def _cancel_reply(task_id: str, reason: str = "") -> str:
    return json.dumps(
        {
            "operation": "cancel_task",
            "target_task_id": task_id,
            "reason": reason,
        }
    )


class TestFollowUps:
    def test_a_priority_follow_up_keeps_the_same_task(
        self, harness: Harness, conversation: str
    ) -> None:
        store = harness.orchestrator.store
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return task_reply("Finish the dashboard")
            task = store.list_tasks(conversation_id=conversation)[0]
            return update_reply(task.task_id, task.version, priority=90)

        harness.set_supervisor()
        harness.runtimes["supervisor"].handler = handler
        first = harness.say(conversation, "Create a task to finish the dashboard")
        second = harness.say(conversation, "Change the priority to high")
        assert second["task_id"] == first["task_id"]
        tasks = store.list_tasks(conversation_id=conversation)
        assert len(tasks) == 1
        assert tasks[0].priority == 90
        assert tasks[0].version == 2

    def test_an_added_criterion_keeps_the_same_task(
        self, harness: Harness, conversation: str
    ) -> None:
        store = harness.orchestrator.store
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            task = store.list_tasks(conversation_id=conversation)
            if calls["n"] == 1:
                return task_reply(
                    "Publish the notes", acceptance_criteria=["it is live"]
                )
            return update_reply(
                task[0].task_id,
                task[0].version,
                acceptance_criteria=["it is live", "the link works"],
            )

        harness.set_supervisor()
        harness.runtimes["supervisor"].handler = handler
        first = harness.say(conversation, "Publish the notes")
        second = harness.say(
            conversation, "Add one more acceptance criterion: the link works"
        )
        task = store.require_task(first["task_id"])
        assert second["task_id"] == first["task_id"]
        assert task.acceptance_criteria == ["it is live", "the link works"]
        assert len(store.list_tasks(conversation_id=conversation)) == 1

    def test_dropping_a_task_cancels_it_instead_of_dropping_the_update(
        self, harness: Harness, conversation: str
    ) -> None:
        store = harness.orchestrator.store
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            tasks = store.list_tasks(conversation_id=conversation)
            if calls["n"] == 1:
                return task_reply("Update the documentation")
            return _cancel_reply(tasks[0].task_id, "the user withdrew it")

        harness.set_supervisor()
        harness.runtimes["supervisor"].handler = handler
        first = harness.say(conversation, "Update the documentation")
        harness.say(conversation, "Don't modify the documentation after all")
        task = store.require_task(first["task_id"])
        assert task.state == "cancelled"
        assert len(store.list_tasks(conversation_id=conversation)) == 1

    def test_an_ambiguous_reference_is_not_guessed(
        self, harness: Harness, conversation: str
    ) -> None:
        store = harness.orchestrator.store
        for title in ("one", "two"):
            store.create_task(title=title, conversation_id=conversation)
        context = build_context(store, conversation)
        resolved = resolve_reference("change that task", context)
        assert resolved is not None
        assert resolved.get("ambiguous")
        assert resolved.get("id") is None

    def test_a_single_reference_resolves_to_that_task(
        self, harness: Harness, conversation: str
    ) -> None:
        store = harness.orchestrator.store
        task = store.create_task(title="only one", conversation_id=conversation)
        resolved = resolve_reference(
            "change that task", build_context(store, conversation)
        )
        assert resolved == {"kind": "task", "id": task.task_id}


class TestConversationIsolation:
    def test_similar_titles_in_two_conversations_stay_separate(
        self, harness: Harness
    ) -> None:
        orchestrator = harness.orchestrator
        first = orchestrator.start_conversation("one", str(harness.project.path))
        second = orchestrator.start_conversation("two", str(harness.project.path))
        harness.set_supervisor()
        harness.runtimes["supervisor"].handler = lambda request: task_reply(
            "Same title"
        )
        orchestrator.say(first["conversation_id"], "make a task")
        orchestrator.say(second["conversation_id"], "make a task")
        harness.drain()
        store = orchestrator.store
        one = store.list_tasks(conversation_id=first["conversation_id"])
        two = store.list_tasks(conversation_id=second["conversation_id"])
        assert len(one) == len(two) == 1
        assert one[0].task_id != two[0].task_id

        store.set_task_state(one[0].task_id, "cancelled")
        assert store.require_task(two[0].task_id).state == "open"

    def test_a_follow_up_cannot_edit_another_conversations_task(
        self, harness: Harness
    ) -> None:
        orchestrator = harness.orchestrator
        first = orchestrator.start_conversation("one", str(harness.project.path))
        second = orchestrator.start_conversation("two", str(harness.project.path))
        store = orchestrator.store
        foreign = store.create_task(
            title="not yours", conversation_id=first["conversation_id"]
        )
        proposal = parse_proposal(
            {
                "operation": "update_task",
                "target_task_id": foreign.task_id,
                "expected_version": foreign.version,
                "changes": {"title": "hijacked"},
            }
        )
        with pytest.raises(OrchestratorError):
            orchestrator.applier.apply(
                proposal,
                conversation_id=second["conversation_id"],
                message_id="msg-foreign",
            )
        assert store.require_task(foreign.task_id).title == "not yours"

    def test_context_survives_a_restart(self, harness: Harness) -> None:
        orchestrator = harness.orchestrator
        conversation = orchestrator.start_conversation(
            "survives", str(harness.project.path)
        )
        task = orchestrator.store.create_task(
            title="persist me", conversation_id=conversation["conversation_id"]
        )
        # A second store on the same file is what a restarted process sees.
        from ultron.orchestrator.store import OrchestratorStore

        reopened = OrchestratorStore(orchestrator.config.db_path)
        try:
            context = build_context(reopened, conversation["conversation_id"])
            assert [item.task_id for item in context.tasks] == [task.task_id]
            assert context.conversation.title == "survives"
        finally:
            reopened.close()
