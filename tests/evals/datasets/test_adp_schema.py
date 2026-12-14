"""Schema regression for the Agent Data Collection provider."""

from __future__ import annotations

from ultron.evals.datasets.adp import _extract_problem_reference, _turns_from_row


def test_conversations_role_content_schema_is_parsed() -> None:
    row = {
        "id": "alfworld_0",
        "conversations": [
            {"role": "user", "content": "Find the apple."},
            {"role": "assistant", "content": "The apple is in the fridge."},
        ],
    }

    turns = _turns_from_row(row)
    problem, reference = _extract_problem_reference(turns)

    assert problem == "Find the apple."
    assert reference == "The apple is in the fridge."


def test_sharegpt_from_value_schema_is_parsed() -> None:
    row = {
        "conversations": [
            {"from": "human", "value": "What is 2 + 2?"},
            {"from": "gpt", "value": "4"},
        ]
    }

    turns = _turns_from_row(row)
    problem, reference = _extract_problem_reference(turns)

    assert problem == "What is 2 + 2?"
    assert reference == "4"


def test_normalised_content_schema_still_wins() -> None:
    row = {
        "content": [
            {"source": "user", "class_": "", "content": "old problem"},
            {
                "source": "assistant",
                "class_": "message_action",
                "content": "old answer",
            },
        ],
        "conversations": [{"role": "user", "content": "ignored"}],
    }

    problem, reference = _extract_problem_reference(_turns_from_row(row))

    assert problem == "old problem"
    assert reference == "old answer"
