"""Local text-interpretation workflow.

One utterance is interpreted against compact, current context, validated
deterministically, applied transactionally through the existing proposal
applier, and recorded with a distinct user-facing outcome.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from ultron.orchestrator.actions import ProposalApplier, validate_plan_steps
from ultron.orchestrator.local_context import (
    build_local_context,
    clear_pending,
    record_applied,
    record_clarification,
    save_state,
)
from ultron.orchestrator.local_provider import (
    LocalModelCancelled,
    LocalModelError,
    LocalModelProvider,
    LocalModelTimeout,
)
from ultron.orchestrator.local_schema import (
    ALLOWED_DOMAIN_SCHEMA,
    Interpretation,
    LocalInterpretationError,
    ValidationFailed,
    load_prompt_template,
    parse_interpretation,
)
from ultron.orchestrator.models import (
    MISSION_TERMINAL,
    InvalidState,
    MissionState,
    OrchestratorError,
    ProposalOperation,
    TaskState,
    ensure_task_move,
)
from ultron.orchestrator.proposals import Proposal

_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")
_REQUIRED_PLACEHOLDERS = frozenset(
    {
        "current_datetime",
        "timezone",
        "active_entity",
        "recent_entities",
        "pending_clarification",
        "relevant_entities",
        "recent_messages",
        "recent_completions",
        "allowed_domain_schema",
        "user_utterance",
    }
)


def _compact_timezone(value: str) -> str:
    words = str(value or "").split()
    if len(words) > 1 and all(word[:1].isalpha() for word in words):
        initials = "".join(word[0] for word in words).upper()
        if len(initials) <= 5:
            return initials
    return value


def _prompt_values(
    context: Any, *, utterance: str, schema: str
) -> dict[str, str]:
    compact = bool(getattr(context, "compact", False))
    timezone_value = str(context.timezone)
    if compact:
        timezone_value = _compact_timezone(timezone_value)
    return {
        "current_datetime": str(context.current_datetime),
        "timezone": timezone_value,
        "active_entity": context.render_active(),
        "recent_entities": context.render_recent(),
        "pending_clarification": context.render_pending(),
        "relevant_entities": context.render_relevant(),
        "recent_messages": context.render_recent_messages(),
        "recent_completions": context.render_recent_completions(),
        "allowed_domain_schema": schema,
        "user_utterance": str(utterance),
    }


def _render_compact_prompt(template: str, values: Mapping[str, str]) -> str:
    marker = "</USER_UTTERANCE>"
    head, separator, _ = template.partition(marker)
    if not separator:
        raise OrchestratorError(
            "the interpretation prompt must contain </USER_UTTERANCE> for "
            "compact mode"
        )
    lines = [
        _PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], head + marker)
    ]
    pending = values["pending_clarification"]
    if pending and pending != "none":
        lines.extend(("PENDING_CLARIFICATION:", pending))
    context_parts = [
        values[name]
        for name in (
            "recent_entities",
            "relevant_entities",
            "recent_messages",
            "recent_completions",
        )
        if values[name] and values[name] not in {"none", "(none)"}
    ]
    if context_parts:
        lines.append(" ".join(context_parts))
    active = values["active_entity"]
    if active and active != "none":
        lines.append(f"ACTIVE: {active}")
    lines.append(f"NOW:{values['current_datetime']} {values['timezone']}")
    return "\n".join(lines)


def _render_prompt(
    template: str,
    *,
    context: Any,
    utterance: str,
    schema: str = ALLOWED_DOMAIN_SCHEMA,
) -> tuple[str, dict[str, str]]:
    compact = bool(getattr(context, "compact", False))
    values = _prompt_values(context, utterance=utterance, schema=schema)
    found = set(_PLACEHOLDER_RE.findall(template))
    unknown = found - set(values)
    if unknown:
        raise OrchestratorError(
            f"the interpretation prompt has unknown placeholders: {sorted(unknown)}"
        )
    missing = _REQUIRED_PLACEHOLDERS - found
    if missing:
        raise OrchestratorError(
            f"the interpretation prompt is missing placeholders: {sorted(missing)}"
        )
    if compact:
        return _render_compact_prompt(template, values), values
    rendered = _PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], template)
    return rendered, values


def render_interpretation_prompt(
    template: str,
    *,
    context: Any,
    utterance: str,
    schema: str = ALLOWED_DOMAIN_SCHEMA,
) -> str:
    """Inject only the bounded dynamic context into the static template."""
    prompt, _ = _render_prompt(
        template, context=context, utterance=utterance, schema=schema
    )
    return prompt


@dataclass
class ValidatedPlan:
    proposals: list[Proposal] = field(default_factory=list)
    no_op: bool = False
    no_op_reply: str = ""


class LocalInterpreter:
    """Provider-neutral interpretation service for one orchestrator store."""

    def __init__(
        self,
        store: Any,
        config: Any,
        *,
        provider: LocalModelProvider | None = None,
        applier: ProposalApplier | None = None,
        prompt_path: str = "",
    ) -> None:
        self.store = store
        self.config = config
        self.provider = provider
        configured_path = prompt_path or getattr(config, "local_prompt_path", "") or ""
        from pathlib import Path

        from ultron.orchestrator.local_schema import PROMPT_PATH

        target = Path(configured_path).expanduser() if configured_path else PROMPT_PATH
        self.template = load_prompt_template(target)
        self.prompt_path = str(target)
        self.applier = applier or ProposalApplier(store, config)
        self._last: dict[str, Any] = {}

    @property
    def enabled(self) -> bool:
        return self.provider is not None

    @property
    def provider_name(self) -> str:
        return getattr(self.provider, "name", "") if self.provider else ""

    @property
    def model_id(self) -> str:
        return getattr(self.provider, "model", "") if self.provider else ""

    def status(self, *, probe: bool = False) -> dict[str, Any]:
        provider = self.provider
        status: dict[str, Any] = {
            "enabled": self.enabled,
            "provider": provider.name if provider else getattr(
                self.config, "local_provider", "none"
            ),
            "model": provider.model if provider else getattr(
                self.config, "local_model", ""
            ),
            "base_url": provider.base_url if provider else getattr(
                self.config, "magnitude_base_url", ""
            ),
            "prompt_path": self.prompt_path,
            "temperature": getattr(self.config, "local_temperature", 0.0),
            "max_tokens": getattr(self.config, "local_max_tokens", 0),
            "timeout": getattr(self.config, "local_timeout", 0.0),
            "reasoning_effort": getattr(
                self.config, "local_reasoning_effort", ""
            ),
            "last": dict(self._last),
        }
        if probe and provider is not None:
            status["health"] = provider.health(timeout=2.0)
        return status

    def _audit(
        self,
        outcome: "LocalInterpretationOutcome",
        *,
        actor: str,
        error: str = "",
    ) -> None:
        data = {
            "outcome": outcome.outcome,
            "intent": outcome.intent,
            "operations": list(outcome.operations),
            "provider": outcome.provider,
            "model": outcome.model,
            "elapsed": outcome.elapsed,
            "usage": dict(outcome.usage),
            "time_to_first_token": outcome.time_to_first_token,
            "prompt_chars": dict(outcome.prompt_chars),
        }
        if error:
            data["error"] = error[:2000]
        self.store.append_audit(
            "local_interpretation_outcome",
            actor=actor,
            subject_type="message",
            subject_id=outcome.message_id,
            conversation_id=outcome.conversation_id,
            message=error[:2000] or f"local interpretation: {outcome.outcome}",
            data=data,
        )

    def _finish(
        self, result: "LocalInterpretationOutcome", *, actor: str, error: str = ""
    ) -> "LocalInterpretationOutcome":
        self._last = result.to_dict()
        try:
            self._audit(result, actor=actor, error=error)
        except Exception:  # noqa: BLE001 - an audit failure must not crash a lane
            pass
        return result

    def interpret(
        self,
        conversation_id: str,
        message_id: str,
        text: str,
        *,
        request_id: str = "",
        cancel_token: Any = None,
        now: datetime | None = None,
        timezone_name: str = "",
    ) -> "LocalInterpretationOutcome":
        started = time.monotonic()
        provider = self.provider
        if provider is None:
            result = LocalInterpretationOutcome(
                outcome="provider_unavailable",
                reply="The local model layer is disabled or has no provider.",
                conversation_id=conversation_id,
                message_id=message_id,
                elapsed=time.monotonic() - started,
            )
            return self._finish(
                result,
                actor="policy",
                error="no local model provider is configured",
            )
        self.store.require_conversation(conversation_id)
        max_recent = int(getattr(self.config, "local_max_recent_entities", 5))
        max_relevant = int(getattr(self.config, "local_max_relevant_entities", 10))
        try:
            context = build_local_context(
                self.store,
                conversation_id,
                text,
                max_recent=max_recent,
                max_relevant=max_relevant,
                now=now,
                timezone_name=timezone_name,
                compact=bool(
                    getattr(self.config, "local_compact_context", False)
                ),
            )
            prompt, prompt_values = _render_prompt(
                self.template, context=context, utterance=text
            )
        except OrchestratorError as exc:
            result = LocalInterpretationOutcome(
                outcome="validation_failed",
                reply=f"I could not build the interpretation context: {exc}",
                conversation_id=conversation_id,
                message_id=message_id,
                provider=provider.name,
                model=provider.model,
                elapsed=time.monotonic() - started,
            )
            return self._finish(result, actor="openultron", error=str(exc))
        self.last_prompt = prompt
        dynamic_chars = sum(
            len(prompt_values[name])
            for name in (
                "current_datetime",
                "timezone",
                "active_entity",
                "recent_entities",
                "pending_clarification",
                "relevant_entities",
                "recent_messages",
                "recent_completions",
            )
        )
        utterance_chars = len(prompt_values["user_utterance"])
        schema_chars = len(prompt_values["allowed_domain_schema"])
        template_chars = max(
            0, len(prompt) - schema_chars - dynamic_chars - utterance_chars
        )
        prompt_chars = {
            "template": template_chars,
            "domain_schema": schema_chars,
            "conversation_context": dynamic_chars,
            "conversation_history": 0,
            "user_utterance": utterance_chars,
            "total": len(prompt),
        }
        try:
            completion = provider.complete(
                [{"role": "user", "content": prompt}],
                temperature=float(getattr(self.config, "local_temperature", 0.0)),
                max_tokens=int(getattr(self.config, "local_max_tokens", 600)),
                timeout=float(getattr(self.config, "local_timeout", 30.0)),
                reasoning_effort=str(
                    getattr(self.config, "local_reasoning_effort", "") or ""
                ),
                cancel_token=cancel_token,
            )
        except LocalModelError as exc:
            outcome_name = extra_outcome(exc)
            reply = f"The local model could not interpret that: {exc}"
            result = LocalInterpretationOutcome(
                outcome=outcome_name,
                reply=reply,
                conversation_id=conversation_id,
                message_id=message_id,
                provider=provider.name,
                model=provider.model,
                elapsed=time.monotonic() - started,
                prompt_chars=prompt_chars,
                error=str(exc),
            )
            return self._finish(result, actor="openultron", error=str(exc))
        except Exception as exc:  # noqa: BLE001 - provider bugs become data
            result = LocalInterpretationOutcome(
                outcome="generation_failure",
                reply=f"The local model failed while interpreting that: {exc}",
                conversation_id=conversation_id,
                message_id=message_id,
                provider=provider.name,
                model=provider.model,
                elapsed=time.monotonic() - started,
                prompt_chars=prompt_chars,
                error=str(exc),
            )
            return self._finish(result, actor="openultron", error=str(exc))

        base = {
            "conversation_id": conversation_id,
            "message_id": message_id,
            "provider": completion.provider or provider.name,
            "model": completion.model or provider.model,
            "elapsed": time.monotonic() - started,
            "usage": dict(completion.usage),
            "time_to_first_token": completion.time_to_first_token,
            "prompt_chars": prompt_chars,
        }
        try:
            interpretation = parse_interpretation(completion.text)
        except LocalInterpretationError as exc:
            result = LocalInterpretationOutcome(
                outcome=exc.outcome,
                reply=f"I could not use the model's answer safely: {exc}",
                error=str(exc),
                **base,
            )
            return self._finish(result, actor=f"model:{base['model']}", error=str(exc))

        if interpretation.clarification_required:
            state = context.state
            record_clarification(
                state,
                question=interpretation.clarification_question,
                original_utterance=text,
                candidates=context.relevant_refs,
                message_id=message_id,
            )
            save_state(self.store, conversation_id, state)
            result = LocalInterpretationOutcome(
                outcome="clarification_required",
                reply=interpretation.clarification_question,
                intent=interpretation.intent,
                **base,
            )
            return self._finish(result, actor=f"model:{base['model']}")

        if interpretation.intent == "answer":
            result = LocalInterpretationOutcome(
                outcome="answered",
                reply=interpretation.answer,
                intent="answer",
                **base,
            )
            return self._finish(result, actor=f"model:{base['model']}")

        try:
            plan = self.validate_plan(
                interpretation,
                conversation_id=conversation_id,
                context=context,
            )
        except ValidationFailed as exc:
            result = LocalInterpretationOutcome(
                outcome="validation_failed",
                reply=f"I could not apply that safely: {exc}",
                intent=interpretation.intent,
                error=str(exc),
                **base,
            )
            return self._finish(
                result, actor=f"model:{base['model']}", error=str(exc)
            )

        if plan.no_op:
            state = context.state
            clear_pending(state)
            save_state(self.store, conversation_id, state)
            result = LocalInterpretationOutcome(
                outcome="no_op",
                reply=plan.no_op_reply or "No change was needed.",
                intent=interpretation.intent,
                operations=interpretation.operation_names,
                **base,
            )
            return self._finish(result, actor=f"model:{base['model']}")

        applied_results: list[Any] = []
        try:
            with self.store.transaction():
                for proposal in plan.proposals:
                    applied = self.applier.apply(
                        proposal,
                        conversation_id=conversation_id,
                        message_id=message_id,
                    )
                    applied_results.append(applied)
                refs: list[dict[str, str]] = []
                for applied in applied_results:
                    if applied.work_item_id:
                        refs.append(
                            {
                                "type": "work_item",
                                "id": applied.work_item_id,
                            }
                        )
                state = context.state
                record_applied(state, refs, max_recent=max_recent)
                clear_pending(state)
                save_state(self.store, conversation_id, state)
        except OrchestratorError as exc:
            result = LocalInterpretationOutcome(
                outcome="validation_failed",
                reply=f"I could not apply that safely: {exc}",
                intent=interpretation.intent,
                operations=interpretation.operation_names,
                error=str(exc),
                **base,
            )
            return self._finish(
                result, actor=f"model:{base['model']}", error=str(exc)
            )
        except Exception as exc:  # noqa: BLE001 - keep state unchanged
            result = LocalInterpretationOutcome(
                outcome="validation_failed",
                reply=f"I could not apply that safely: {exc}",
                intent=interpretation.intent,
                operations=interpretation.operation_names,
                error=str(exc),
                **base,
            )
            return self._finish(
                result, actor=f"model:{base['model']}", error=str(exc)
            )

        task_ids = [item.task_id for item in applied_results if item.task_id]
        mission_ids = [
            item.mission_id for item in applied_results if item.mission_id
        ]
        reply = "\n".join(
            item.reply for item in applied_results if getattr(item, "reply", "")
        ) or "Applied."
        result = LocalInterpretationOutcome(
            outcome="applied",
            reply=reply,
            intent=interpretation.intent,
            operations=interpretation.operation_names,
            task_ids=task_ids,
            mission_ids=mission_ids,
            applied=[item.to_dict() for item in applied_results],
            **base,
        )
        return self._finish(result, actor=f"model:{base['model']}")

    # -- deterministic validation --------------------------------------
    def validate_plan(
        self,
        interpretation: Interpretation,
        *,
        conversation_id: str,
        context: Any = None,
    ) -> ValidatedPlan:
        if interpretation.clarification_required:
            raise ValidationFailed(
                "a clarification response cannot contain operations"
            )
        if interpretation.intent == "answer":
            raise ValidationFailed("an answer response cannot contain operations")
        proposals: list[Proposal] = []
        already_satisfied: list[Proposal] = []
        no_op_messages: list[str] = []
        for proposal in interpretation.operations:
            satisfied_reply = self._validate_work_item_proposal(
                proposal, conversation_id=conversation_id
            )
            if satisfied_reply:
                already_satisfied.append(proposal)
                no_op_messages.append(satisfied_reply)
            else:
                proposals.append(proposal)
        if already_satisfied and proposals:
            raise ValidationFailed(
                "the response mixes an already-satisfied operation with new "
                "changes"
            )
        if already_satisfied and not proposals:
            return ValidatedPlan(
                no_op=True,
                no_op_reply=" ".join(no_op_messages) or "No change was needed.",
            )
        return ValidatedPlan(proposals=proposals)

    def _validate_work_item_proposal(
        self, proposal: Proposal, *, conversation_id: str
    ) -> str:
        """Return a no-op reply when already satisfied; raise when invalid."""
        operation = proposal.operation
        if operation is ProposalOperation.CREATE_WORK_ITEM:
            draft = proposal.work_item
            if draft is None:
                raise ValidationFailed("create_work_item needs a work_item object")
            try:
                self.applier._validate_work_dependencies(
                    draft.dependencies, conversation_id
                )
                if draft.runnable or draft.project_path.strip():
                    self.applier._project_path(
                        draft.project_path,
                        conversation_id,
                        require_git=draft.runnable,
                    )
            except (InvalidState, OrchestratorError) as exc:
                raise ValidationFailed(str(exc)) from exc
            return ""
        if operation is ProposalOperation.UPDATE_WORK_ITEM:
            item = self.store.get_work_item(proposal.target_work_item_id)
            if item is None:
                raise ValidationFailed(
                    f"work item {proposal.target_work_item_id} does not exist"
                )
            if item.conversation_id and item.conversation_id != conversation_id:
                raise ValidationFailed(
                    f"work item {item.work_item_id} belongs to another conversation"
                )
            if item.state == TaskState.CANCELLED.value:
                raise ValidationFailed(f"work item {item.work_item_id} is cancelled")
            if proposal.expected_version != item.version:
                raise ValidationFailed(
                    f"work item {item.work_item_id} is at version {item.version}, "
                    f"not {proposal.expected_version}"
                )
            changes = dict(proposal.work_item_changes)
            if not changes:
                raise ValidationFailed("update_work_item needs at least one change")
            if "state" in changes:
                try:
                    ensure_task_move(
                        TaskState(item.state), TaskState(changes["state"])
                    )
                except InvalidState as exc:
                    raise ValidationFailed(str(exc)) from exc
            if "dependencies" in changes:
                try:
                    self.applier._validate_work_dependencies(
                        changes["dependencies"], conversation_id
                    )
                    self.applier._check_work_cycle(
                        item.work_item_id, changes["dependencies"]
                    )
                except (InvalidState, OrchestratorError) as exc:
                    raise ValidationFailed(str(exc)) from exc
            wants_runnable = bool(changes.get("runnable", item.runnable))
            if wants_runnable or "project_path" in changes:
                project_path = str(
                    changes.get("project_path", item.project_path) or ""
                ).strip()
                try:
                    if wants_runnable or project_path:
                        self.applier._project_path(
                            project_path,
                            conversation_id,
                            require_git=wants_runnable,
                        )
                except OrchestratorError as exc:
                    raise ValidationFailed(str(exc)) from exc
            equal_fields: list[str] = []
            for name, value in changes.items():
                current = getattr(item, name, None)
                if name == "project_path":
                    current = str(current or "")
                    wanted = str(value or "")
                else:
                    wanted = value
                if name == "runnable":
                    current = bool(current)
                    wanted = bool(wanted)
                if _values_equal(current, wanted):
                    equal_fields.append(name)
            if len(equal_fields) == len(changes):
                return (
                    f"No change was needed: work item {item.work_item_id} already "
                    f"has {', '.join(sorted(changes))} set as requested."
                )
            if equal_fields:
                raise ValidationFailed(
                    "update_work_item repeats unchanged fields: "
                    f"{sorted(equal_fields)}"
                )
            return ""
        if operation is ProposalOperation.CANCEL_WORK_ITEM:
            item = self.store.get_work_item(proposal.target_work_item_id)
            if item is None:
                raise ValidationFailed(
                    f"work item {proposal.target_work_item_id} does not exist"
                )
            if item.conversation_id and item.conversation_id != conversation_id:
                raise ValidationFailed(
                    f"work item {item.work_item_id} belongs to another conversation"
                )
            if item.state == TaskState.CANCELLED.value:
                return f"Work item {item.work_item_id} is already cancelled."
            try:
                ensure_task_move(TaskState(item.state), TaskState.CANCELLED)
            except InvalidState as exc:
                raise ValidationFailed(str(exc)) from exc
            return ""
        raise ValidationFailed(f"unsupported operation {operation.value}")

    def _validate_proposal(
        self, proposal: Proposal, *, conversation_id: str
    ) -> str:
        """Return a no-op message when already satisfied; raise when invalid."""
        operation = proposal.operation
        if operation is ProposalOperation.CREATE_TASK:
            draft = proposal.task
            if draft is None:
                raise ValidationFailed("create_task needs a task object")
            try:
                self.applier._validate_dependencies(
                    draft.dependencies, conversation_id
                )
            except (InvalidState, OrchestratorError) as exc:
                raise ValidationFailed(str(exc)) from exc
            return ""
        if operation is ProposalOperation.UPDATE_TASK:
            task = self.store.get_task(proposal.target_task_id)
            if task is None:
                raise ValidationFailed(
                    f"task {proposal.target_task_id} does not exist"
                )
            if task.conversation_id and task.conversation_id != conversation_id:
                raise ValidationFailed(
                    f"task {task.task_id} belongs to another conversation"
                )
            if task.state == TaskState.CANCELLED.value:
                raise ValidationFailed(f"task {task.task_id} is cancelled")
            if proposal.expected_version != task.version:
                raise ValidationFailed(
                    f"task {task.task_id} is at version {task.version}, "
                    f"not {proposal.expected_version}"
                )
            changes = dict(proposal.task_changes)
            if not changes:
                raise ValidationFailed("update_task needs at least one change")
            if "state" in changes:
                try:
                    ensure_task_move(TaskState(task.state), TaskState(changes["state"]))
                except InvalidState as exc:
                    raise ValidationFailed(str(exc)) from exc
            if "dependencies" in changes:
                try:
                    self.applier._validate_dependencies(
                        changes["dependencies"], conversation_id
                    )
                    self.applier._check_cycle(task.task_id, changes["dependencies"])
                except (InvalidState, OrchestratorError) as exc:
                    raise ValidationFailed(str(exc)) from exc
            equal_fields: list[str] = []
            for name, value in changes.items():
                current = getattr(task, name, None)
                if _values_equal(current, value):
                    equal_fields.append(name)
            if len(equal_fields) == len(changes):
                return (
                    f"No change was needed: task {task.task_id} already has "
                    f"{', '.join(sorted(changes))} set as requested."
                )
            if equal_fields:
                raise ValidationFailed(
                    f"update_task repeats unchanged fields: {sorted(equal_fields)}"
                )
            return ""
        if operation is ProposalOperation.CANCEL_TASK:
            task = self.store.get_task(proposal.target_task_id)
            if task is None:
                raise ValidationFailed(
                    f"task {proposal.target_task_id} does not exist"
                )
            if task.conversation_id and task.conversation_id != conversation_id:
                raise ValidationFailed(
                    f"task {task.task_id} belongs to another conversation"
                )
            if task.state == TaskState.CANCELLED.value:
                return f"Task {task.task_id} is already cancelled."
            try:
                ensure_task_move(TaskState(task.state), TaskState.CANCELLED)
            except InvalidState as exc:
                raise ValidationFailed(str(exc)) from exc
            return ""
        if operation is ProposalOperation.CREATE_MISSION:
            draft = proposal.mission
            if draft is None:
                raise ValidationFailed("create_mission needs a mission object")
            try:
                self.applier._project_path(draft.project_path, conversation_id)
                validate_plan_steps([step.to_dict() for step in draft.plan])
            except OrchestratorError as exc:
                raise ValidationFailed(str(exc)) from exc
            return ""
        if operation is ProposalOperation.UPDATE_MISSION:
            mission = self.store.get_mission(proposal.target_mission_id)
            if mission is None:
                raise ValidationFailed(
                    f"mission {proposal.target_mission_id} does not exist"
                )
            if mission.conversation_id and mission.conversation_id != conversation_id:
                raise ValidationFailed("mission belongs to another conversation")
            if MissionState(mission.state) in MISSION_TERMINAL:
                raise ValidationFailed(
                    f"mission {mission.mission_id} is {mission.state}"
                )
            if (
                proposal.expected_version is not None
                and proposal.expected_version != mission.revision
            ):
                raise ValidationFailed(
                    f"mission {mission.mission_id} is at revision "
                    f"{mission.revision}, not {proposal.expected_version}"
                )
            changes = dict(proposal.mission_changes)
            if not changes:
                raise ValidationFailed("update_mission needs at least one change")
            scope = {"goal", "plan", "acceptance_criteria"}
            if scope & set(changes):
                if mission.metadata.get("approval"):
                    raise ValidationFailed(
                        f"mission {mission.mission_id} was approved with a "
                        "different scope; create a new mission for a changed "
                        "goal or plan"
                    )
                if MissionState(mission.state) not in {
                    MissionState.CREATED,
                    MissionState.READY,
                    MissionState.PLANNING,
                    MissionState.AWAITING_USER_APPROVAL,
                }:
                    raise ValidationFailed(
                        f"mission {mission.mission_id} is {mission.state}; its "
                        "scope cannot change after the work started"
                    )
            if "plan" in changes:
                try:
                    validate_plan_steps(changes["plan"])
                except OrchestratorError as exc:
                    raise ValidationFailed(str(exc)) from exc
            equal_fields = []
            for name, value in changes.items():
                current = getattr(mission, name, None)
                if name == "plan":
                    current = [
                        item.get("title") if isinstance(item, Mapping) else item
                        for item in (current or [])
                    ]
                    wanted = [
                        item.get("title") if isinstance(item, Mapping) else item
                        for item in (value or [])
                    ]
                    if _values_equal(current, wanted):
                        equal_fields.append(name)
                elif _values_equal(current, value):
                    equal_fields.append(name)
            if len(equal_fields) == len(changes):
                return (
                    f"No change was needed: mission {mission.mission_id} "
                    f"already has {', '.join(sorted(changes))} set as requested."
                )
            if equal_fields:
                raise ValidationFailed(
                    f"update_mission repeats unchanged fields: "
                    f"{sorted(equal_fields)}"
                )
            return ""
        raise ValidationFailed(f"unsupported operation {operation.value}")


def _values_equal(current: Any, wanted: Any) -> bool:
    if isinstance(current, list) or isinstance(wanted, list):
        return list(current or []) == list(wanted or [])
    if current in (None, "") and wanted in (None, ""):
        return True
    return current == wanted


def extra_outcome(exc: LocalModelError) -> str:
    if isinstance(exc, LocalModelCancelled):
        return "cancelled"
    if isinstance(exc, LocalModelTimeout):
        return "timeout"
    code = str(getattr(exc, "code", "") or "generation_failure")
    if code in {
        "provider_unavailable",
        "model_unavailable",
        "timeout",
        "invalid_response",
        "generation_failure",
        "cancelled",
    }:
        return code
    return "generation_failure"


@dataclass
class LocalInterpretationOutcome:
    outcome: str
    reply: str
    conversation_id: str = ""
    message_id: str = ""
    intent: str = ""
    operations: list[str] = field(default_factory=list)
    task_ids: list[str] = field(default_factory=list)
    mission_ids: list[str] = field(default_factory=list)
    applied: list[dict[str, Any]] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    elapsed: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)
    time_to_first_token: float | None = None
    prompt_chars: dict[str, int] = field(default_factory=dict)
    error: str = ""

    @property
    def work_item_ids(self) -> list[str]:
        return list(self.task_ids)

    @property
    def run_ids(self) -> list[str]:
        return list(self.mission_ids)

    @property
    def is_failure(self) -> bool:
        return self.outcome in {
            "invalid_model_output",
            "validation_failed",
            "provider_unavailable",
            "model_unavailable",
            "timeout",
            "invalid_response",
            "generation_failure",
            "cancelled",
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "reply": self.reply,
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "intent": self.intent,
            "operations": list(self.operations),
            "work_item_ids": list(self.task_ids),
            "run_ids": list(self.mission_ids),
            "task_ids": list(self.task_ids),
            "mission_ids": list(self.mission_ids),
            "applied": [dict(item) for item in self.applied],
            "provider": self.provider,
            "model": self.model,
            "elapsed": self.elapsed,
            "usage": dict(self.usage),
            "time_to_first_token": self.time_to_first_token,
            "prompt_chars": dict(self.prompt_chars),
            "error": self.error,
        }


__all__ = [
    "LocalInterpretationOutcome",
    "LocalInterpreter",
    "ValidatedPlan",
    "extra_outcome",
    "render_interpretation_prompt",
]
