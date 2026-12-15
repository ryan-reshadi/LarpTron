"""Strict schema and prompt loader for local interpretation output.

The local model proposes one JSON object; this module rejects anything that
does not match the closed contract exactly before domain validation can run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ultron.orchestrator.models import InvalidProposal, OrchestratorError
from ultron.orchestrator.proposals import SCHEMA, Proposal, parse_proposal

PROMPT_PATH = (
    Path(__file__).resolve().parent / "prompts" / "LOCAL_INTERPRETATION_PROMPT.md"
)

MAX_OPERATIONS = 10
MAX_CLARIFICATION_CHARS = 1000
MAX_ANSWER_CHARS = 2000
MAX_OPERATION_KEYS = 8

ALLOWED_DOMAIN_SCHEMA = """\
Output one JSON object. Top-level keys: intent, operations, answer, \
clarification_required, clarification_question.
intent: create_work_item|update_work_item|cancel_work_item|mixed|answer|clarify.
operations: 0-10 objects; [] for answer or clarify; mixed requires >=2 distinct \
operations and no answer.
answer: plain-text answer string for intent answer (1-3 short sentences); null \
for every other intent.
clarification_required: bool. clarification_question: string iff true, else null.
Copy exact ids/versions from context; work item ids start work-.
create_work_item: {"operation":"create_work_item","work_item":{title*, \
runnable*, description?, due_at?, timezone?, priority?, acceptance_criteria?, \
dependencies?, risk?, permissions?, project_path?}}
update_work_item: {"operation":"update_work_item","target_work_item_id",\
"expected_version","changes"}; changes: title, description, runnable, due_at, \
timezone, priority, state, acceptance_criteria, dependencies, project_path. \
Clear an optional field with "" or []; omit unchanged fields.
cancel_work_item: {"operation":"cancel_work_item","target_work_item_id","reason"}
Types: strings unless shown; runnable bool is required on create; due_at \
ISO-8601 with UTC offset; timezone IANA; priority 0-100 (low=30, medium=60, \
high=90); state open|in_progress|blocked|done|cancelled; risk low|medium|high; \
acceptance_criteria/permissions [string]; dependencies [work item ids this item \
waits for]; expected_version int.
"""

INTENTS = frozenset(
    {
        "create_work_item",
        "update_work_item",
        "cancel_work_item",
        "mixed",
        "answer",
        "clarify",
    }
)
MUTATION_INTENTS = frozenset(
    {"create_work_item", "update_work_item", "cancel_work_item", "mixed"}
)
OPERATION_NAMES = frozenset(
    {"create_work_item", "update_work_item", "cancel_work_item"}
)
TOP_LEVEL_KEYS = frozenset(
    {
        "intent",
        "operations",
        "answer",
        "clarification_required",
        "clarification_question",
    }
)
_OPERATION_KEYS: dict[str, frozenset[str]] = {
    "create_work_item": frozenset({"operation", "work_item"}),
    "update_work_item": frozenset(
        {"operation", "target_work_item_id", "expected_version", "changes"}
    ),
    "cancel_work_item": frozenset(
        {"operation", "target_work_item_id", "reason"}
    ),
}
_OPERATION_REQUIRED: dict[str, frozenset[str]] = {
    "create_work_item": frozenset({"operation", "work_item"}),
    "update_work_item": frozenset(
        {"operation", "target_work_item_id", "expected_version", "changes"}
    ),
    "cancel_work_item": frozenset({"operation", "target_work_item_id"}),
}
_TARGET_FIELD = {
    "update_work_item": "target_work_item_id",
    "cancel_work_item": "target_work_item_id",
}


class LocalInterpretationError(OrchestratorError):
    """Base class for local interpretation validation failures."""

    outcome = "validation_failed"


class InvalidModelOutput(LocalInterpretationError):
    """The model reply is not a strict, schema-valid JSON object."""

    outcome = "invalid_model_output"


class ValidationFailed(LocalInterpretationError):
    """The model reply is well-formed but fails deterministic domain checks."""

    outcome = "validation_failed"


@dataclass
class Interpretation:
    intent: str
    operations: list[Proposal] = field(default_factory=list)
    answer: str = ""
    clarification_required: bool = False
    clarification_question: str = ""

    @property
    def operation_names(self) -> list[str]:
        return [proposal.operation.value for proposal in self.operations]


def load_prompt_template(path: str | Path | None = None) -> str:
    """Load the static interpretation prompt from its stable project path."""
    target = Path(path).expanduser() if path else PROMPT_PATH
    try:
        return target.read_text(encoding="utf-8")
    except OSError as exc:
        raise OrchestratorError(
            f"could not load the local interpretation prompt at {target}: {exc}"
        ) from exc


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value!r}")


def parse_strict_json(text: str) -> Mapping[str, Any]:
    """Parse exactly one JSON object. Reject fences, prose and duplicate keys."""
    if not isinstance(text, str) or not text.strip():
        raise InvalidModelOutput("the model returned no text")
    stripped = text.strip()
    if stripped.startswith("```") or not stripped.startswith("{"):
        raise InvalidModelOutput(
            "the model output must be one raw JSON object without fences or prose"
        )
    try:
        parsed = json.loads(
            stripped,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (ValueError, json.JSONDecodeError) as exc:
        raise InvalidModelOutput(
            f"the model output is not one strict JSON object: {exc}"
        ) from exc
    if not isinstance(parsed, Mapping):
        raise InvalidModelOutput("the model output must be a JSON object")
    return parsed


def parse_interpretation(text: str) -> Interpretation:
    """Validate the top-level contract and every operation shape."""
    payload = parse_strict_json(text)
    keys = set(payload)
    unknown = keys - TOP_LEVEL_KEYS
    missing = TOP_LEVEL_KEYS - keys
    if unknown:
        raise InvalidModelOutput(
            f"the model output has unknown top-level keys: {sorted(unknown)}"
        )
    if missing:
        raise InvalidModelOutput(
            f"the model output is missing required keys: {sorted(missing)}"
        )
    intent = payload.get("intent")
    if not isinstance(intent, str) or intent not in INTENTS:
        raise InvalidModelOutput(
            f"intent must be one of {sorted(INTENTS)}, not {intent!r}"
        )
    operations_raw = payload.get("operations")
    if not isinstance(operations_raw, list):
        raise InvalidModelOutput("operations must be an array")
    if len(operations_raw) > MAX_OPERATIONS:
        raise InvalidModelOutput(
            f"operations has more than {MAX_OPERATIONS} items"
        )
    clarification_required = payload.get("clarification_required")
    if not isinstance(clarification_required, bool):
        raise InvalidModelOutput("clarification_required must be a boolean")
    question_raw = payload.get("clarification_question")
    if clarification_required:
        if not isinstance(question_raw, str) or not question_raw.strip():
            raise InvalidModelOutput(
                "clarification_question must be a non-empty string when "
                "clarification is required"
            )
        question = question_raw.strip()
        if len(question) > MAX_CLARIFICATION_CHARS:
            raise InvalidModelOutput(
                "clarification_question is longer than "
                f"{MAX_CLARIFICATION_CHARS} characters"
            )
        if operations_raw:
            raise InvalidModelOutput(
                "a clarification response must contain zero operations"
            )
        if intent != "clarify":
            raise InvalidModelOutput(
                "a clarification response must use intent clarify"
            )
    else:
        if question_raw is not None:
            raise InvalidModelOutput(
                "clarification_question must be null when clarification is "
                "not required"
            )
        question = ""

    if intent == "clarify" and not clarification_required:
        raise InvalidModelOutput(
            "intent clarify requires clarification_required true"
        )
    if intent == "answer":
        if operations_raw:
            raise InvalidModelOutput("an answer response must contain zero operations")
        if clarification_required:
            raise InvalidModelOutput("an answer response cannot ask for clarification")
        answer_raw = payload.get("answer")
        if not isinstance(answer_raw, str) or not answer_raw.strip():
            raise InvalidModelOutput(
                "intent answer requires a non-empty plain-text answer"
            )
        if answer_raw.strip().startswith(("{", "[", "```")):
            raise InvalidModelOutput(
                "answer must be plain text, not JSON or markdown code"
            )
        answer = " ".join(answer_raw.split())[:MAX_ANSWER_CHARS]
    else:
        if payload.get("answer") is not None:
            raise InvalidModelOutput(
                "answer must be null unless intent is answer"
            )
        answer = ""
    if intent in MUTATION_INTENTS and not operations_raw:
        raise InvalidModelOutput(
            f"intent {intent} requires at least one operation"
        )

    proposals: list[Proposal] = []
    seen_operations: set[str] = set()
    seen_targets: set[tuple[str, str]] = set()
    seen_cancels: set[str] = set()
    for index, raw_operation in enumerate(operations_raw):
        if not isinstance(raw_operation, Mapping):
            raise InvalidModelOutput(f"operations[{index}] must be an object")
        operation_name = raw_operation.get("operation")
        if (
            not isinstance(operation_name, str)
            or operation_name not in OPERATION_NAMES
        ):
            raise InvalidModelOutput(
                f"operations[{index}].operation must be one of "
                f"{sorted(OPERATION_NAMES)}, not {operation_name!r}"
            )
        if intent != "mixed" and operation_name != intent:
            raise InvalidModelOutput(
                f"operations[{index}] is {operation_name} but intent is {intent}"
            )
        allowed = _OPERATION_KEYS[operation_name]
        item_keys = set(raw_operation)
        unknown_keys = item_keys - allowed
        missing_keys = _OPERATION_REQUIRED[operation_name] - item_keys
        if unknown_keys:
            raise InvalidModelOutput(
                f"operations[{index}] has unknown keys: {sorted(unknown_keys)}"
            )
        if missing_keys:
            raise InvalidModelOutput(
                f"operations[{index}] is missing required keys: "
                f"{sorted(missing_keys)}"
            )
        canonical = json.dumps(
            dict(raw_operation), sort_keys=True, separators=(",", ":")
        )
        if canonical in seen_operations:
            raise InvalidModelOutput(
                f"operations[{index}] duplicates an earlier operation"
            )
        seen_operations.add(canonical)
        if operation_name in _TARGET_FIELD:
            target_field = _TARGET_FIELD[operation_name]
            target = str(raw_operation.get(target_field) or "")
            target_key = ("work_item", target)
            if target_key in seen_targets:
                raise InvalidModelOutput(
                    f"operations[{index}] repeats target {target!r}; combine "
                    "distinct changes to one work item into one operation"
                )
            seen_targets.add(target_key)
            if operation_name == "cancel_work_item":
                if target in seen_cancels:
                    raise InvalidModelOutput(
                        f"operations[{index}] cancels {target!r} twice"
                    )
                seen_cancels.add(target)
        operation_payload = {"schema": SCHEMA, **dict(raw_operation)}
        try:
            proposal = parse_proposal(operation_payload)
        except InvalidProposal as exc:
            raise InvalidModelOutput(
                f"operations[{index}] is invalid: {exc}"
            ) from exc
        proposals.append(proposal)

    if intent == "mixed" and len(proposals) < 2:
        raise InvalidModelOutput(
            "intent mixed requires at least two distinct operations"
        )
    return Interpretation(
        intent=intent,
        operations=proposals,
        answer=answer,
        clarification_required=clarification_required,
        clarification_question=question,
    )


__all__ = [
    "ALLOWED_DOMAIN_SCHEMA",
    "INTENTS",
    "Interpretation",
    "InvalidModelOutput",
    "LocalInterpretationError",
    "MAX_ANSWER_CHARS",
    "MAX_OPERATIONS",
    "OPERATION_NAMES",
    "PROMPT_PATH",
    "ValidationFailed",
    "load_prompt_template",
    "parse_interpretation",
    "parse_strict_json",
]
