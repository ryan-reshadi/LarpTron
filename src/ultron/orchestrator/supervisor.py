"""Supervisor: remote-model interpretation and planning.

The supervisor proposes; OpenUltron validates and applies. A session is
recorded for every call so the UI can show which model answered. If no
eligible free model exists, the call raises ``ProviderUnavailable`` and the
caller parks the work instead of falling back.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from ultron.orchestrator.context import ConversationContext
from ultron.orchestrator.models import InvalidProposal, OrchestratorError
from ultron.orchestrator.proposals import Proposal, parse_proposal
from ultron.orchestrator.providers import (
    ModelEntry,
    ModelRegistry,
    ProviderUnavailable,
    ZeroSpendPolicy,
    select_model,
)
from ultron.orchestrator.roles import SUPERVISOR, plan_prompt, system_prompt
from ultron.orchestrator.runtime import (
    AgentRuntime,
    CancellationToken,
    Cancelled,
    RuntimeEvent,
    RuntimeRequest,
)

logger = logging.getLogger(__name__)

RuntimeFactory = Callable[[str, ModelEntry, str], AgentRuntime | None]


def extract_json(text: str) -> Mapping[str, Any]:
    """Return the first complete JSON object in a model reply.

    Models wrap JSON in prose or fences often enough that a strict ``loads``
    would reject good answers. The scan is still exact: braces are counted
    outside string literals, and only a complete object is accepted.
    """
    if not isinstance(text, str) or not text.strip():
        raise InvalidProposal("the model returned no text")
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, Mapping):
            return parsed
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(cleaned)):
            char = cleaned[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    candidate = cleaned[start : index + 1]
                    try:
                        parsed = json.loads(candidate)
                    except json.JSONDecodeError:
                        break
                    if isinstance(parsed, Mapping):
                        return parsed
                    break
        start = cleaned.find("{", start + 1)
    raise InvalidProposal("the model reply does not contain a JSON object")


@dataclass
class SupervisionResult:
    proposal: Proposal
    model: str
    text: str
    session_id: str = ""
    elapsed: float = 0.0


class Supervisor:
    """One supervisor role. Its session is separate from every other role."""

    def __init__(
        self,
        store: Any,
        registry: ModelRegistry,
        policy: ZeroSpendPolicy,
        *,
        runtime_factory: RuntimeFactory | None = None,
        max_prompt_chars: int = 24000,
        session_timeout: float = 900.0,
    ) -> None:
        self.store = store
        self.registry = registry
        self.policy = policy
        self.runtime_factory = runtime_factory
        self.max_prompt_chars = max_prompt_chars
        self.session_timeout = session_timeout

    def _interpret_prompt(
        self, context: ConversationContext, text: str, extra: str = ""
    ) -> str:
        rendered = context.render(self.max_prompt_chars)
        parts = [
            "Canonical conversation context:",
            rendered,
            "",
            "The user's new message:",
            text,
        ]
        if extra:
            parts.extend(["", extra])
        return "\n".join(parts)[: self.max_prompt_chars]

    def _run(
        self,
        role: str,
        *,
        system: str,
        prompt: str,
        mission_id: str = "",
        conversation_id: str = "",
        workspace: str = "",
        token: CancellationToken | None = None,
        model: ModelEntry | None = None,
    ) -> tuple[str, str, str]:
        """Run one remote call. Returns (text, external_session_id, model label)."""
        entry = model or select_model(self.registry, self.policy, role)
        self.policy.authorize(entry, purpose=f"{role}.reasoning")
        if self.runtime_factory is None:
            raise ProviderUnavailable(
                "no agent runtime is configured; set ULTRON_ORCHESTRATOR_RUNTIME"
            )
        runtime = self.runtime_factory(role, entry, workspace)
        if runtime is None:
            raise ProviderUnavailable(
                f"the {entry.provider} runtime is not reachable; the request is "
                "parked and will resume when it is available"
            )
        try:
            if not runtime.available():
                raise ProviderUnavailable(
                    f"the {entry.provider} runtime is not reachable; the request "
                    "is parked and will resume when it is available"
                )
            return self._run_with_runtime(
                runtime,
                role,
                entry,
                prompt=prompt,
                system=system,
                mission_id=mission_id,
                conversation_id=conversation_id,
                workspace=workspace,
                token=token,
            )
        finally:
            self._close_runtime(runtime)

    @staticmethod
    def _close_runtime(runtime: Any) -> None:
        close = getattr(runtime, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - closing never hides the outcome
                logger.debug("could not close the runtime", exc_info=True)

    def _run_with_runtime(
        self,
        runtime: AgentRuntime,
        role: str,
        entry: ModelEntry,
        *,
        prompt: str,
        system: str = "",
        mission_id: str = "",
        conversation_id: str = "",
        workspace: str = "",
        token: CancellationToken | None = None,
    ) -> tuple[str, str, str]:
        session = self.store.create_session(
            role=role,
            mission_id=mission_id,
            runtime=runtime.name,
            provider=entry.provider,
            model=entry.model,
            workspace_id=workspace,
        )
        self.store.update_session(session.session_id, state="active")
        request = RuntimeRequest(
            role=role,
            prompt=prompt,
            system_prompt=system,
            mission_id=mission_id,
            conversation_id=conversation_id,
            provider=entry.provider,
            model=entry.model,
            workspace=workspace,
            timeout=self.session_timeout,
            metadata={"session": session.session_id},
        )
        try:
            external_id = runtime.start_session(request)
            request.session_id = external_id
            self.store.update_session(
                session.session_id, external_id=external_id, state="active"
            )
            result = runtime.run(
                request,
                token=token,
                on_event=lambda event: self._on_event(session.session_id, event),
            )
        except Cancelled:
            self.store.update_session(session.session_id, state="cancelled")
            raise
        except ProviderUnavailable:
            self.store.update_session(
                session.session_id, state="failed", error="provider unavailable"
            )
            raise
        except Exception as exc:  # noqa: BLE001 - a runtime failure is data
            self.store.update_session(
                session.session_id, state="failed", error=str(exc)[:2000]
            )
            raise ProviderUnavailable(f"the {entry.provider} session failed: {exc}")
        if not result.ok:
            error = result.error or "the model returned no reply"
            if (token is not None and token.cancelled) or error == "cancelled":
                self.store.update_session(session.session_id, state="cancelled")
                raise Cancelled(error or "the mission was cancelled")
            self.store.update_session(
                session.session_id,
                state="failed",
                error=error[:2000],
            )
            retry_after = float(getattr(result, "retry_after_seconds", 0.0) or 0.0)
            self.registry.mark_unavailable(
                entry,
                error,
                retry_after_seconds=min(retry_after, 86400.0)
                if retry_after > 0
                else 60.0,
            )
            raise ProviderUnavailable(error)
        self.store.update_session(
            session.session_id, state="completed", last_event="reply received"
        )
        return result.text, external_id, entry.label

    def _on_event(self, session_id: str, event: RuntimeEvent) -> None:
        try:
            self.store.update_session(
                session_id, last_event=f"{event.kind}: {event.text[:200]}"
            )
        except OrchestratorError:  # pragma: no cover - a closed store on shutdown
            logger.debug("could not record a runtime event", exc_info=True)

    def interpret(
        self,
        context: ConversationContext,
        text: str,
        *,
        token: CancellationToken | None = None,
    ) -> SupervisionResult:
        started = time.monotonic()
        prompt = self._interpret_prompt(context, text)
        reply, session_id, label = self._run(
            SUPERVISOR,
            system=system_prompt(SUPERVISOR),
            prompt=prompt,
            conversation_id=context.conversation.conversation_id,
            token=token,
        )
        proposal = parse_proposal(extract_json(reply))
        return SupervisionResult(
            proposal=proposal,
            model=label,
            text=reply,
            session_id=session_id,
            elapsed=time.monotonic() - started,
        )

    def plan(
        self,
        goal: str,
        *,
        mission_id: str,
        conversation_id: str = "",
        context_text: str = "",
        token: CancellationToken | None = None,
    ) -> SupervisionResult:
        started = time.monotonic()
        prompt = "\n".join(
            [
                "Goal:",
                goal,
                "",
                "Project context:",
                context_text[: self.max_prompt_chars // 2],
                "",
                "Return the create_mission JSON proposal.",
            ]
        )
        reply, session_id, label = self._run(
            SUPERVISOR,
            system=plan_prompt(),
            prompt=prompt,
            mission_id=mission_id,
            conversation_id=conversation_id,
            token=token,
        )
        proposal = parse_proposal(extract_json(reply))
        return SupervisionResult(
            proposal=proposal,
            model=label,
            text=reply,
            session_id=session_id,
            elapsed=time.monotonic() - started,
        )


def parse_review(text: str) -> dict[str, Any]:
    """Validate a reviewer reply against the closed review schema."""
    payload = extract_json(text)
    verdict = str(payload.get("verdict") or "").lower()
    if verdict not in {"pass", "revise", "escalate"}:
        raise InvalidProposal("review.verdict must be pass, revise or escalate")
    findings_raw = payload.get("findings") or []
    if not isinstance(findings_raw, list) or len(findings_raw) > 50:
        raise InvalidProposal("review.findings must be a list of at most 50 items")
    findings: list[dict[str, Any]] = []
    for index, item in enumerate(findings_raw):
        if not isinstance(item, Mapping):
            raise InvalidProposal(f"review.findings[{index}] must be an object")
        findings.append(
            {
                "issue": str(item.get("issue") or "")[:2000],
                "evidence": str(item.get("evidence") or "")[:2000],
                "severity": str(item.get("severity") or "medium").lower()[:16],
                "required_change": str(item.get("required_change") or "")[:2000],
            }
        )
    if verdict == "pass" and any(item["severity"] == "high" for item in findings):
        raise InvalidProposal("a review with a high severity finding cannot pass")
    executive_summary = str(payload.get("executive_summary") or "").strip()[:300]
    if not executive_summary:
        raise InvalidProposal("review.executive_summary must not be empty")
    return {
        "verdict": verdict,
        "findings": findings,
        "summary": str(payload.get("summary") or "")[:4000],
        "executive_summary": executive_summary,
    }


def schema_description() -> Sequence[str]:
    return ("openultron.proposal.v1", "pass|revise|escalate")


__all__ = [
    "SupervisionResult",
    "Supervisor",
    "RuntimeFactory",
    "extract_json",
    "parse_review",
    "schema_description",
]
