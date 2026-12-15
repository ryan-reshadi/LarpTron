"""End-to-end local interpretation tests: semantics, validation and context."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.orchestrator.conftest import Harness, Project
from tests.orchestrator.local_helpers import (
    close_local,
    interp,
    make_local,
    op_cancel_task,
    op_create_task,
    op_update_task,
)
from ultron.orchestrator.local_context import (
    STATE_KEY,
    build_local_context,
    load_state,
)
from ultron.orchestrator.local_provider import (
    LocalGenerationFailure,
    LocalModelTimeout,
    LocalProviderUnavailable,
)
from ultron.orchestrator.local_schema import (
    InvalidModelOutput,
    parse_interpretation,
)
from ultron.orchestrator.store import OrchestratorStore


@pytest.fixture
def local(tmp_path: Path, project: Project):
    harness, fake = make_local(tmp_path, project)
    try:
        yield harness, fake
    finally:
        close_local(harness)


@pytest.fixture
def conversation(local, project: Project) -> str:
    harness, _ = local
    return harness.orchestrator.start_conversation(
        "local", str(project.path)
    )["conversation_id"]


def audit_outcomes(harness: Harness) -> list[str]:
    return [
        str(event.get("data", {}).get("outcome") or "")
        for event in harness.orchestrator.audit(limit=200)
        if event["event_type"] == "local_interpretation_outcome"
    ]


class TestInputBoundary:
    def test_typed_and_external_transcription_share_one_path(
        self, local, conversation: str, project: Project
    ) -> None:
        harness, fake = local
        fake.replies = [
            interp("create_task", [op_create_task("Typed task")]),
            interp("create_task", [op_create_task("Spoken task")]),
        ]
        typed = harness.say(conversation, "Create a task called Typed task")
        assert typed["state"] == "completed"
        submitted = harness.orchestrator.conversations.submit_speech(
            conversation, "Create a task called Spoken task"
        )
        assert submitted.queued is True
        harness.drain()
        tasks = harness.orchestrator.store.list_tasks(
            conversation_id=conversation
        )
        assert sorted(task.title for task in tasks) == [
            "Spoken task",
            "Typed task",
        ]
        messages = harness.orchestrator.store.list_messages(conversation)
        user_messages = [item for item in messages if item.role == "user"]
        assert [item.modality for item in user_messages] == ["typed", "speech"]
        assert fake.calls == 2
        assert "Typed task" in fake.prompts[0]
        assert "Spoken task" in fake.prompts[1]
        assert "wav" not in fake.prompts[1].lower()

    def test_source_metadata_is_recorded_without_rewriting_text(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        fake.replies = [interp("create_task", [op_create_task("Keep text")])]
        raw = "  Create   a task called Keep text  \n"
        harness.orchestrator.say(conversation, raw, source="text")
        harness.drain()
        message = [
            item
            for item in harness.orchestrator.store.list_messages(conversation)
            if item.role == "user"
        ][0]
        assert message.content == raw
        assert message.modality == "typed"
        assert raw in fake.prompts[0]
        routed = [
            item
            for item in harness.orchestrator.audit(limit=50)
            if item["event_type"] == "message_routed"
        ]
        assert routed[-1]["data"]["source"] == "text"

    def test_empty_and_whitespace_input_is_rejected(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        result = harness.say(conversation, "   \n  ")
        assert result["state"] == "failed"
        assert "empty" in result["reply"].lower()
        assert fake.calls == 0
        assert harness.orchestrator.store.list_tasks() == []

    def test_multiple_queued_utterances_are_not_lost(
        self, local, conversation: str, project: Project
    ) -> None:
        harness, fake = local
        fake.replies = [
            interp("create_task", [op_create_task("One")]),
            interp("create_task", [op_create_task("Two")]),
            interp("create_task", [op_create_task("Three")]),
        ]
        orchestrator = harness.orchestrator
        for text in ("one", "two", "three"):
            orchestrator.say(conversation, f"Create {text}")
        harness.drain()
        titles = [
            task.title
            for task in orchestrator.store.list_tasks(conversation_id=conversation)
        ]
        assert sorted(titles) == ["One", "Three", "Two"]
        assert fake.calls == 3


class TestInterpretationSemantics:
    def test_explicit_task_creation(self, local, conversation: str) -> None:
        harness, fake = local
        fake.replies = [
            interp(
                "create_task",
                [
                    op_create_task(
                        "Finish the dashboard",
                        priority=60,
                        acceptance_criteria=["the dashboard loads"],
                    )
                ],
            )
        ]
        result = harness.say(
            conversation, "Create a task to finish the dashboard"
        )
        assert result["state"] == "completed"
        task = harness.orchestrator.store.require_task(result["task_id"])
        assert task.title == "Finish the dashboard"
        assert task.priority == 60
        assert task.acceptance_criteria == ["the dashboard loads"]
        assert task.version == 1
        assert "task_created" in {
            item["event_type"] for item in harness.orchestrator.audit(limit=50)
        }
        assert "applied" in audit_outcomes(harness)

    def test_follow_up_updates_the_active_task(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store

        def responder(prompt: str, index: int) -> str:
            if index == 1:
                return interp("create_task", [op_create_task("Pay bills")])
            task = store.list_tasks(conversation_id=conversation)[0]
            return interp(
                "update_task",
                [op_update_task(task.task_id, task.version, priority=90)],
            )

        fake.responder = responder
        harness.say(conversation, "Create a task to pay bills")
        second = harness.say(conversation, "Make it high priority")
        task = store.require_task(second["task_id"])
        assert task.priority == 90
        assert task.version == 2
        assert len(store.list_tasks(conversation_id=conversation)) == 1
        assert "Pay bills" in fake.prompts[1]
        assert task.task_id in fake.prompts[1]
        assert '"priority":0' in fake.prompts[1]
        assert "high=90" in fake.prompts[1]

    def test_creating_a_second_task_does_not_modify_the_first(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        fake.replies = [
            interp(
                "create_task",
                [
                    op_create_task(
                        "First",
                        priority=90,
                        due_at="2026-12-20T09:00:00-08:00",
                    )
                ],
            ),
            interp("create_task", [op_create_task("Second", priority=30)]),
        ]
        first = harness.say(conversation, "Create first task")
        harness.say(conversation, "Create a second task")
        tasks = harness.orchestrator.store.list_tasks(
            conversation_id=conversation
        )
        assert len(tasks) == 2
        first_task = harness.orchestrator.store.require_task(first["task_id"])
        assert first_task.title == "First"
        assert first_task.priority == 90
        assert first_task.version == 1
        assert first_task.due_at == "2026-12-20T09:00:00-08:00"

    def test_explicit_unassignment_of_optional_field(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store

        def responder(prompt: str, index: int) -> str:
            if index == 1:
                return interp(
                    "create_task",
                    [
                        op_create_task(
                            "Submit report",
                            due_at="2026-12-20T17:00:00-08:00",
                            timezone="America/Los_Angeles",
                        )
                    ],
                )
            task = store.list_tasks(conversation_id=conversation)[0]
            return interp(
                "update_task",
                [op_update_task(task.task_id, task.version, due_at="")],
            )

        fake.responder = responder
        first = harness.say(conversation, "Create report task due Friday")
        created = store.require_task(first["task_id"])
        assert created.due_at
        harness.say(conversation, "Remove the deadline from it")
        task = store.require_task(first["task_id"])
        assert task.due_at == ""
        assert task.version == 2

    def test_explicit_cancellation_of_named_task(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        first = store.create_task(title="Alpha", conversation_id=conversation)
        second = store.create_task(title="Beta", conversation_id=conversation)
        fake.replies = [
            interp("cancel_task", [op_cancel_task(first.task_id, "not needed")])
        ]
        harness.say(conversation, f"Cancel task {first.task_id}")
        assert store.require_task(first.task_id).state == "cancelled"
        assert store.require_task(second.task_id).state == "open"

    def test_ambiguous_reference_asks_clarification_with_no_operations(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        one = store.create_task(title="One", conversation_id=conversation)
        two = store.create_task(title="Two", conversation_id=conversation)
        fake.replies = [
            interp(
                "clarify",
                clarification_required=True,
                clarification_question="Which task do you mean, One or Two?",
            )
        ]
        result = harness.say(conversation, "Make it high priority")
        assert result["state"] == "completed"
        assert result["reply"] == "Which task do you mean, One or Two?"
        assert store.require_task(one.task_id).priority == 0
        assert store.require_task(two.task_id).priority == 0
        state = load_state(store, conversation)
        assert state.pending_clarification is not None
        assert state.pending_clarification["question"].startswith("Which task")
        assert one.task_id in fake.prompts[0]
        assert two.task_id in fake.prompts[0]
        assert "clarification_required" in audit_outcomes(harness)

    def test_clarification_answer_resolves_the_pending_question(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        store.create_task(title="One", conversation_id=conversation)
        two = store.create_task(title="Two", conversation_id=conversation)

        def responder(prompt: str, index: int) -> str:
            if index == 1:
                return interp(
                    "clarify",
                    clarification_required=True,
                    clarification_question="Which task, One or Two?",
                )
            return interp(
                "update_task",
                [op_update_task(two.task_id, two.version, priority=90)],
            )

        fake.responder = responder
        harness.say(conversation, "Make it high priority")
        assert load_state(store, conversation).pending_clarification is not None
        result = harness.say(conversation, "Two")
        assert result["state"] == "completed"
        assert store.require_task(two.task_id).priority == 90
        assert len(store.list_tasks(conversation_id=conversation)) == 2
        assert load_state(store, conversation).pending_clarification is None
        prompt = fake.prompts[1]
        assert "PENDING_CLARIFICATION" in prompt
        assert "Which task, One or Two?" in prompt
        assert "Make it high priority" in prompt
        assert "<USER_UTTERANCE>\nTwo\n</USER_UTTERANCE>" in prompt

    def test_non_actionable_sentence_is_noop(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        fake.replies = [interp("noop")]
        result = harness.say(conversation, "Hello there, nice weather today")
        assert result["state"] == "completed"
        assert harness.orchestrator.store.list_tasks() == []
        assert "no_op" in audit_outcomes(harness)

    def test_two_distinct_explicit_changes_emit_only_those_changes(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        first = store.create_task(title="Alpha", conversation_id=conversation)
        second = store.create_task(title="Beta", conversation_id=conversation)
        fake.replies = [
            interp(
                "mixed",
                [
                    op_update_task(first.task_id, first.version, priority=90),
                    op_update_task(second.task_id, second.version, title="Beta 2"),
                ],
            )
        ]
        result = harness.say(
            conversation,
            f"Make {first.task_id} high priority and rename {second.task_id} to Beta 2",
        )
        assert result["state"] == "completed"
        assert result["task_id"] == first.task_id
        assert store.require_task(first.task_id).priority == 90
        assert store.require_task(second.task_id).title == "Beta 2"
        assert store.require_task(first.task_id).title == "Alpha"
        assert store.require_task(second.task_id).priority == 0
        applied = [
            event["data"]
            for event in harness.orchestrator.audit(limit=100)
            if event["event_type"] == "local_interpretation_outcome"
            and event["data"].get("outcome") == "applied"
        ]
        assert applied[-1]["operations"] == ["update_task", "update_task"]

    def test_repeating_an_already_satisfied_request_is_noop(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store

        def responder(prompt: str, index: int) -> str:
            if index == 1:
                return interp("create_task", [op_create_task("Write tests")])
            task = store.list_tasks(conversation_id=conversation)[0]
            return interp(
                "update_task",
                [op_update_task(task.task_id, task.version, priority=90)],
            )

        fake.responder = responder
        first = harness.say(conversation, "Create a task to write tests")
        harness.say(conversation, "Make it high priority")
        assert store.require_task(first["task_id"]).version == 2
        repeat = harness.say(conversation, "Make it high priority")
        assert repeat["state"] == "completed"
        task = store.require_task(first["task_id"])
        assert task.version == 2
        assert task.priority == 90
        assert "no_op" in audit_outcomes(harness)
        assert "No change was needed" in repeat["reply"]


class TestStructuralAndSafetyValidation:
    @pytest.mark.parametrize(
        "reply",
        [
            "not json at all",
            '```json\n{"intent":"noop","operations":[],'
            '"clarification_required":false,"clarification_question":null}\n```',
            'Here is the answer: {"intent":"noop"}',
            '{"intent":"noop","operations":[]} trailing prose',
        ],
    )
    def test_malformed_json_is_rejected(
        self, local, conversation: str, reply: str
    ) -> None:
        harness, fake = local
        fake.replies = [reply]
        result = harness.say(conversation, "Create a task")
        assert result["state"] == "failed"
        assert harness.orchestrator.store.list_tasks() == []
        assert "invalid_model_output" in audit_outcomes(harness)

    def test_missing_required_keys_are_rejected(self) -> None:
        with pytest.raises(InvalidModelOutput, match="missing required keys"):
            parse_interpretation(
                json.dumps(
                    {
                        "intent": "noop",
                        "operations": [],
                        "clarification_required": False,
                    }
                )
            )

    def test_unknown_keys_are_rejected(self) -> None:
        with pytest.raises(InvalidModelOutput, match="unknown top-level"):
            parse_interpretation(
                json.dumps(
                    {
                        "intent": "noop",
                        "operations": [],
                        "clarification_required": False,
                        "clarification_question": None,
                        "shell": "rm -rf /",
                    }
                )
            )
        with pytest.raises(InvalidModelOutput, match="unknown keys"):
            parse_interpretation(
                interp(
                    "create_task",
                    [
                        {
                            "operation": "create_task",
                            "task": {"title": "x"},
                            "notes": "extra",
                        }
                    ],
                )
            )

    def test_invented_id_is_rejected_and_state_is_unchanged(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        existing = store.create_task(title="Keep me", conversation_id=conversation)
        before = existing.to_dict()
        fake.replies = [
            interp(
                "update_task",
                [op_update_task("task-does-not-exist", 1, priority=90)],
            )
        ]
        result = harness.say(conversation, "Make it high priority")
        assert result["state"] == "failed"
        assert store.require_task(existing.task_id).to_dict() == before
        assert "validation_failed" in audit_outcomes(harness)

    @pytest.mark.parametrize(
        "operations",
        [
            [
                {
                    "operation": "update_task",
                    "target_task_id": "task-1",
                    "expected_version": 1,
                    "changes": {"priority": 150},
                }
            ],
            [
                {
                    "operation": "update_task",
                    "target_task_id": "task-1",
                    "expected_version": 1,
                    "changes": {"state": "teleported"},
                }
            ],
            [
                {
                    "operation": "create_task",
                    "task": {"title": "x", "risk": "extreme"},
                }
            ],
        ],
    )
    def test_invalid_enum_or_type_values_are_rejected(
        self, local, conversation: str, operations: list[dict]
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        task = store.create_task(title="Original", conversation_id=conversation)
        if operations[0].get("target_task_id"):
            operations[0]["target_task_id"] = task.task_id
        fake.replies = [interp(operations[0]["operation"], operations)]
        result = harness.say(conversation, "Change something")
        assert result["state"] == "failed"
        assert store.require_task(task.task_id).title == "Original"
        assert len(store.list_tasks(conversation_id=conversation)) == 1

    def test_duplicate_operations_are_rejected(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        task = store.create_task(title="Original", conversation_id=conversation)
        fake.replies = [
            interp(
                "update_task",
                [
                    op_update_task(task.task_id, task.version, priority=90),
                    op_update_task(task.task_id, task.version, priority=90),
                ],
            )
        ]
        result = harness.say(conversation, "Make it high priority twice")
        assert result["state"] == "failed"
        assert store.require_task(task.task_id).priority == 0
        assert store.require_task(task.task_id).version == 1
        fake.replies = [
            interp(
                "create_task",
                [op_create_task("Same"), op_create_task("Same")],
            )
        ]
        result = harness.say(conversation, "Create same twice")
        assert result["state"] == "failed"
        assert len(store.list_tasks(conversation_id=conversation)) == 1

    def test_clarification_with_mutation_is_rejected(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        fake.replies = [
            interp(
                "clarify",
                [op_create_task("Should not exist")],
                clarification_required=True,
                clarification_question="Which one?",
            )
        ]
        result = harness.say(conversation, "Create something")
        assert result["state"] == "failed"
        assert store.list_tasks() == []
        assert load_state(store, conversation).pending_clarification is None
        assert "invalid_model_output" in audit_outcomes(harness)

    def test_dependency_cycles_and_unknown_dependencies_are_rejected(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        first = store.create_task(title="A", conversation_id=conversation)
        second = store.create_task(title="B", conversation_id=conversation)
        fake.replies = [
            interp(
                "create_task",
                [op_create_task("C", dependencies=["task-missing"])],
            )
        ]
        harness.say(conversation, "Create task C after missing task")
        assert len(store.list_tasks(conversation_id=conversation)) == 2
        fake.replies = [
            interp(
                "update_task",
                [
                    op_update_task(
                        second.task_id,
                        second.version,
                        dependencies=[first.task_id],
                    )
                ],
            )
        ]
        harness.say(conversation, "Make B depend on A")
        assert store.require_task(second.task_id).dependencies == [first.task_id]
        fake.replies = [
            interp(
                "update_task",
                [
                    op_update_task(
                        first.task_id,
                        first.version,
                        dependencies=[second.task_id],
                    )
                ],
            )
        ]
        result = harness.say(conversation, "Make A depend on B")
        assert result["state"] == "failed"
        assert store.require_task(first.task_id).dependencies == []
        assert store.require_task(first.task_id).version == 1

    def test_failed_validation_leaves_state_unchanged(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        task = store.create_task(title="Stable", conversation_id=conversation)
        snapshot = task.to_dict()
        fake.replies = [
            interp(
                "update_task",
                [
                    op_update_task(task.task_id, task.version, priority=90),
                    op_update_task(task.task_id, task.version, title="Bad"),
                ],
            )
        ]
        result = harness.say(conversation, "Change priority and title")
        assert result["state"] == "failed"
        assert store.require_task(task.task_id).to_dict() == snapshot

    def test_approval_and_mission_gates_remain_effective(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        fake.replies = [
            interp(
                "create_mission",
                [
                    {
                        "operation": "create_mission",
                        "mission": {
                            "goal": "Rewrite deployment",
                            "plan": ["Rewrite it"],
                            "acceptance_criteria": ["deploy works"],
                            "risk": "high",
                        },
                    }
                ],
            )
        ]
        result = harness.say(conversation, "Rewrite the deployment")
        assert result["state"] == "completed"
        mission_id = result["mission_id"]
        mission = store.require_mission(mission_id)
        assert mission.state == "awaiting_user_approval"
        audit_types = {
            item["event_type"] for item in harness.orchestrator.audit(limit=100)
        }
        assert "mission_created" in audit_types
        approved = harness.orchestrator.approve(mission_id)
        mission = store.require_mission(mission_id)
        assert mission.metadata.get("approval")
        assert approved["state"] == "ready"
        fake.replies = [
            interp(
                "update_mission",
                [
                    {
                        "operation": "update_mission",
                        "target_mission_id": mission_id,
                        "expected_version": mission.revision,
                        "changes": {"goal": "Something else"},
                    }
                ],
            )
        ]
        failed = harness.say(conversation, "Change the mission goal")
        assert failed["state"] == "failed"
        assert store.require_mission(mission_id).goal == "Rewrite deployment"


class TestOrderingAndIsolation:
    def test_second_utterance_sees_first_committed_state(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store

        def responder(prompt: str, index: int) -> str:
            tasks = store.list_tasks(conversation_id=conversation)
            if index == 1:
                return interp("create_task", [op_create_task("First task")])
            assert tasks, "the second utterance ran before the first committed"
            task = tasks[0]
            return interp(
                "update_task",
                [op_update_task(task.task_id, task.version, priority=90)],
            )

        fake.responder = responder
        orchestrator = harness.orchestrator
        orchestrator.say(conversation, "Create a task called First task")
        orchestrator.say(conversation, "Make it high priority")
        harness.drain()
        tasks = store.list_tasks(conversation_id=conversation)
        assert len(tasks) == 1
        assert tasks[0].priority == 90
        assert tasks[0].version == 2

    def test_slow_response_does_not_let_same_conversation_overtake(
        self, local, conversation: str, project: Project
    ) -> None:
        harness, _ = local
        store = harness.orchestrator.store
        other = harness.orchestrator.start_conversation("other", str(project.path))
        first = store.enqueue(
            lane="interactive",
            kind="interpret_message",
            priority=80,
            payload={"conversation_id": conversation, "message_id": "m1"},
            dedupe_key="interpret:m1",
        )
        second = store.enqueue(
            lane="interactive",
            kind="interpret_message",
            priority=80,
            payload={"conversation_id": conversation, "message_id": "m2"},
            dedupe_key="interpret:m2",
        )
        third = store.enqueue(
            lane="interactive",
            kind="interpret_message",
            priority=80,
            payload={
                "conversation_id": other["conversation_id"],
                "message_id": "m3",
            },
            dedupe_key="interpret:m3",
        )
        claimed_first = store.claim_next("interactive", "worker-1")
        assert claimed_first is not None and claimed_first.id == first.id
        claimed_next = store.claim_next("interactive", "worker-2")
        assert claimed_next is not None and claimed_next.id == third.id
        assert store.claim_next("interactive", "worker-3") is None
        store.finish_queue_item(first.id)
        claimed_second = store.claim_next("interactive", "worker-2")
        assert claimed_second is not None and claimed_second.id == second.id

    def test_conversations_do_not_share_active_or_pending_state(
        self, local, project: Project
    ) -> None:
        harness, fake = local
        orchestrator = harness.orchestrator
        store = orchestrator.store
        one = orchestrator.start_conversation("one", str(project.path))[
            "conversation_id"
        ]
        two = orchestrator.start_conversation("two", str(project.path))[
            "conversation_id"
        ]
        fake.replies = [
            interp("create_task", [op_create_task("Task one")]),
            interp("create_task", [op_create_task("Task two")]),
            interp("noop"),
            interp(
                "clarify",
                clarification_required=True,
                clarification_question="Which task?",
            ),
            interp("noop"),
        ]
        harness.say(one, "Create task one")
        harness.say(two, "Create task two")
        one_task = store.list_tasks(conversation_id=one)[0]
        two_task = store.list_tasks(conversation_id=two)[0]
        # Each conversation's context contains only its own active entity.
        harness.say(two, "Any update?")
        assert two_task.task_id in fake.prompts[2]
        assert one_task.task_id not in fake.prompts[2]
        # Pending clarification in conversation one must not leak to two.
        harness.say(one, "Change it")
        assert load_state(store, one).pending_clarification is not None
        assert load_state(store, two).pending_clarification is None
        harness.say(two, "Hello")
        assert "PENDING_CLARIFICATION:\nnone" in fake.prompts[4]
        assert "Which task?" not in fake.prompts[4]
        assert one_task.task_id not in fake.prompts[4]
        assert two_task.task_id in fake.prompts[4]

    def test_state_survives_reopen(self, local, conversation: str) -> None:
        harness, fake = local
        fake.replies = [
            interp(
                "create_task",
                [op_create_task("Persist active")],
                clarification_required=False,
                clarification_question=None,
            )
        ]
        result = harness.say(conversation, "Create task Persist active")
        reopened = OrchestratorStore(harness.orchestrator.config.db_path)
        try:
            state = load_state(reopened, conversation)
            assert state.active_entity is not None
            assert state.active_entity["id"] == result["task_id"]
            context = build_local_context(
                reopened, conversation, "Make it high priority"
            )
            assert context.active_entity is not None
            assert context.active_entity["task_id"] == result["task_id"]
            assert context.relevant_entities
        finally:
            reopened.close()


class TestProviderOutcomes:
    def test_provider_unavailable_fails_visibly_without_fallback(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        supervisor = harness.set_supervisor(
            interp("create_task", [op_create_task("Fallback task")])
        )
        fake.fail = LocalProviderUnavailable("Magnitude is not reachable")
        result = harness.say(conversation, "Create a task")
        assert result["state"] == "failed"
        assert "not reachable" in result["reply"]
        assert "provider_unavailable" in audit_outcomes(harness)
        assert harness.orchestrator.store.list_tasks() == []
        assert supervisor.requests == []

    def test_model_timeout_and_generation_failure_are_normalized(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        fake.fail = LocalModelTimeout("timed out")
        first = harness.say(conversation, "Create a task")
        assert first["state"] == "failed"
        assert "timeout" in audit_outcomes(harness)
        fake.fail = LocalGenerationFailure("HTTP 500")
        second = harness.say(conversation, "Create another task")
        assert second["state"] == "failed"
        assert "generation_failure" in audit_outcomes(harness)
        assert harness.orchestrator.store.list_tasks() == []

    def test_prompt_contains_compact_context_only(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        for index in range(8):
            store.create_task(
                title=f"Unrelated old task {index}",
                description="secret old description " * 50,
                conversation_id=conversation,
            )
        fake.replies = [interp("noop")]
        harness.say(conversation, "Hello")
        prompt = fake.prompts[0]
        assert "Local Interpretation Prompt Template" in prompt
        assert "CURRENT_DATETIME:" in prompt
        assert "TIMEZONE:" in prompt
        assert "{{allowed_domain_schema}}" not in prompt
        assert "{{user_utterance}}" not in prompt
        assert "Output one JSON object" in prompt
        assert "Unrelated old task 0" not in prompt
        assert "secret old description" not in prompt
        assert "<USER_UTTERANCE>\nHello\n</USER_UTTERANCE>" in prompt
        # The static template file is loaded at runtime and not duplicated.
        assert "You interpret **one new user utterance**" in prompt
        data = [
            event["data"]
            for event in harness.orchestrator.audit(limit=100)
            if event["event_type"] == "local_interpretation_outcome"
        ][-1]
        chars = data["prompt_chars"]
        assert chars["conversation_history"] == 0
        assert chars["domain_schema"] > 0
        assert chars["template"] > 0
        assert chars["user_utterance"] == len("Hello")
        assert chars["total"] == len(prompt)
        assert (
            chars["template"]
            + chars["domain_schema"]
            + chars["conversation_context"]
            + chars["conversation_history"]
            + chars["user_utterance"]
            == chars["total"]
        )

    def test_prompt_includes_active_recent_and_named_entities(
        self, local, conversation: str
    ) -> None:
        harness, fake = local
        store = harness.orchestrator.store
        old = store.create_task(
            title="Unique named task",
            description="important",
            priority=60,
            conversation_id=conversation,
        )
        active = store.create_task(
            title="Recent active", conversation_id=conversation
        )
        store.set_preference(
            conversation,
            STATE_KEY,
            {
                "active_entity": {"type": "task", "id": active.task_id},
                "recent_entities": [
                    {"type": "task", "id": old.task_id},
                    {"type": "task", "id": active.task_id},
                ],
                "pending_clarification": None,
            },
        )
        fake.replies = [interp("noop")]
        harness.say(conversation, "Tell me about Unique named task")
        prompt = fake.prompts[0]
        assert old.task_id in prompt
        assert active.task_id in prompt
        assert '"priority":60' in prompt
        assert "<USER_UTTERANCE>" in prompt

    def test_context_is_bounded_and_deterministic(
        self, local, conversation: str
    ) -> None:
        harness, _ = local
        store = harness.orchestrator.store
        refs = []
        for index in range(12):
            task = store.create_task(
                title=f"Task {index}", conversation_id=conversation
            )
            refs.append({"type": "task", "id": task.task_id})
        store.set_preference(
            conversation,
            STATE_KEY,
            {
                "active_entity": refs[-1],
                "recent_entities": refs,
                "pending_clarification": None,
            },
        )
        from datetime import datetime, timezone

        fixed_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
        first = build_local_context(
            store,
            conversation,
            "Make it high priority",
            max_recent=3,
            max_relevant=4,
            now=fixed_now,
            timezone_name="UTC",
        )
        second = build_local_context(
            store,
            conversation,
            "Make it high priority",
            max_recent=3,
            max_relevant=4,
            now=fixed_now,
            timezone_name="UTC",
        )
        assert first.current_datetime == second.current_datetime
        assert first.relevant_entities == second.relevant_entities
        assert len(first.recent_entities) <= 3
        assert len(first.relevant_entities) <= 4
        assert len(first.relevant_refs) <= 4
        active_rendered = first.render_active()
        assert "Task 11" in active_rendered
        assert "Task 11" not in first.render_recent()
        assert first.render_relevant() == "none"
        assert "Task 0" not in active_rendered
        assert "Task 0" not in first.render_recent()
