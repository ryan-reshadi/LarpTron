"""Strict schema and prompt loader for local interpretation output.

The model proposes one JSON object; this module rejects anything that does not
match the closed contract exactly before domain validation can run.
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

ALLOWED_DOMAIN_SCHEMA = """\
Output one JSON object. Top-level keys: intent, operations, \
clarification_required, clarification_question.
intent: create_task|update_task|cancel_task|create_mission|update_mission|\
mixed|clarify|noop. operations: 0-10 objects; [] for noop or clarify; mixed \
>=2. clarification_required: bool. clarification_question: string iff true, \
else null.
Copy exact ids/versions from context; task ids start task-, mission ids \
mission-.
create_task: {"operation":"create_task","task":{title*, description?, \
due_at?, timezone?, priority?, acceptance_criteria?, dependencies?, risk?, \
permissions?}}
update_task: {"operation":"update_task","target_task_id",\
"expected_version","changes"}; changes: title, description, due_at, timezone, \
priority, state, acceptance_criteria, dependencies; clear optional field with \
"" or []; omit unchanged fields.
cancel_task: {"operation":"cancel_task","target_task_id","reason"}
create_mission: {"operation":"create_mission","mission":{goal*, plan?, \
acceptance_criteria?, project_path?, priority?, risk?, permissions?, \
needs_approval?}}
update_mission: {"operation":"update_mission","target_mission_id",\
"expected_version","changes"}; changes: goal, plan, acceptance_criteria, \
priority.
Types: strings unless shown; due_at ISO-8601 with UTC offset; timezone IANA; \
priority 0-100 (low=30, medium=60, high=90); state open|in_progress|blocked|\
done|cancelled; risk low|medium|high; acceptance_criteria/permissions \
[string]; dependencies [task ids this task waits for], only here and once; \
plan [string or {title, description?}]; needs_approval bool; expected_version \
int.
"""

INTENTS = frozenset(
    {
        "create_task",
        "update_task",
        "cancel_task",
        "create_mission",
        "update_mission",
        "mixed",
        "clarify",
        "noop",
    }
)
MUTATION_INTENTS = INTENTS - {"clarify", "noop"}
OPERATION_NAMES = frozenset(
    {
        "create_task",
        "update_task",
        "cancel_task",
        "create_mission",
        "update_mission",
    }
)
TOP_LEVEL_KEYS = frozenset(
    {"intent", "operations", "clarification_required", "clarification_question"}
)
_OPERATION_KEYS: dict[str, frozenset[str]] = {
    "create_task": frozenset({"operation", "task"}),
    "update_task": frozenset(
        {"operation", "target_task_id", "expected_version", "changes"}
    ),
    "cancel_task": frozenset({"operation", "target_task_id", "reason"}),
    "create_mission": frozenset({"operation", "mission"}),
    "update_mission": frozenset(
        {"operation", "target_mission_id", "expected_version", "changes"}
    ),
}
_OPERATION_REQUIRED: dict[str, frozenset[str]] = {
    "create_task": frozenset({"operation", "task"}),
    "update_task": frozenset(
        {"operation", "target_task_id", "expected_version", "changes"}
    ),
    "cancel_task": frozenset({"operation", "target_task_id"}),
    "create_mission": frozenset({"operation", "mission"}),
    "update_mission": frozenset(
        {"operation", "target_mission_id", "expected_version", "changes"}
    ),
}
_TARGET_FIELD = {
    "update_task": "target_task_id",
    "cancel_task": "target_task_id",
    "update_mission": "target_mission_id",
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
    if intent == "noop" and operations_raw:
        raise InvalidModelOutput("a no-op response must contain zero operations")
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
            target_key = (
                "task" if target_field == "target_task_id" else "mission",
                target,
            )
            if target_key in seen_targets:
                raise InvalidModelOutput(
                    f"operations[{index}] repeats target {target!r}; combine "
                    "distinct changes to one entity into one operation"
                )
            seen_targets.add(target_key)
            if operation_name == "cancel_task":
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
        clarification_required=clarification_required,
        clarification_question=question,
    )


__all__ = [
    "ALLOWED_DOMAIN_SCHEMA",
    "INTENTS",
    "Interpretation",
    "InvalidModelOutput",
    "LocalInterpretationError",
    "MAX_OPERATIONS",
    "OPERATION_NAMES",
    "PROMPT_PATH",
    "ValidationFailed",
    "load_prompt_template",
    "parse_interpretation",
    "parse_strict_json",
]
