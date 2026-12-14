"""Role session execution shared by supervisor, implementer and reviewer.

One place creates the durable session record, applies the zero-spend policy,
runs the runtime and records the outcome. The roles stay separate because each
call names its own role, prompt and workspace.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping

from ultron.orchestrator.models import SessionState
from ultron.orchestrator.providers import (
    ModelEntry,
    ModelRegistry,
    ProviderUnavailable,
    ZeroSpendPolicy,
    select_model,
)
from ultron.orchestrator.runtime import (
    AgentRuntime,
    CancellationToken,
    Cancelled,
    RuntimeEvent,
    RuntimeRequest,
    RuntimeResult,
    RuntimeUnavailable,
)

logger = logging.getLogger(__name__)


@dataclass
class RoleRun:
    text: str
    session_id: str
    external_id: str
    model: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    events: list[RuntimeEvent] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "session_id": self.session_id,
            "external_id": self.external_id,
            "model": self.model,
            "tool_calls": [dict(item) for item in self.tool_calls],
            "usage": dict(self.usage),
            "events": [event.to_dict() for event in self.events],
        }


class SessionRunner:
    def __init__(
        self,
        store: Any,
        registry: ModelRegistry,
        policy: ZeroSpendPolicy,
        *,
        runtime_factory: Any = None,
        default_timeout: float = 900.0,
    ) -> None:
        self.store = store
        self.registry = registry
        self.policy = policy
        self.runtime_factory = runtime_factory
        self.default_timeout = default_timeout

    def runtime_for(self, role: str, entry: ModelEntry, workspace: str) -> AgentRuntime:
        if self.runtime_factory is None:
            raise ProviderUnavailable(
                "no agent runtime is configured; set "
                "ULTRON_ORCHESTRATOR_RUNTIME=opencode"
            )
        runtime = self.runtime_factory(role, entry, workspace)
        if runtime is None:
            raise ProviderUnavailable(
                f"the runtime for {entry.provider} is not available"
            )
        if not runtime.available():
            raise ProviderUnavailable(
                f"the {entry.provider} runtime at {getattr(runtime, 'base_url', '')}"
                " is not reachable"
            )
        return runtime

    def run(
        self,
        role: str,
        *,
        prompt: str,
        system: str = "",
        mission_id: str = "",
        conversation_id: str = "",
        workspace: str = "",
        token: CancellationToken | None = None,
        model: ModelEntry | None = None,
        purpose: str = "",
        metadata: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> RoleRun:
        entry = model or select_model(self.registry, self.policy, role)
        self.policy.authorize(entry, purpose=purpose or f"{role}.reasoning")
        runtime = self.runtime_for(role, entry, workspace)
        session = self.store.create_session(
            role=role,
            mission_id=mission_id,
            runtime=runtime.name,
            provider=entry.provider,
            model=entry.model,
            workspace_id=workspace,
        )
        self.store.update_session(session.session_id, state=SessionState.ACTIVE.value)
        request = RuntimeRequest(
            role=role,
            prompt=prompt,
            system_prompt=system,
            mission_id=mission_id,
            conversation_id=conversation_id,
            provider=entry.provider,
            model=entry.model,
            workspace=workspace,
            timeout=timeout or self.default_timeout,
            metadata=dict(metadata or {}),
        )

        def _event(event: RuntimeEvent) -> None:
            try:
                self.store.update_session(
                    session.session_id,
                    last_event=f"{event.kind}: {event.text[:200]}",
                )
            except Exception:  # noqa: BLE001 - an event log never blocks a run
                logger.debug("could not record a runtime event", exc_info=True)

        try:
            external_id = runtime.start_session(request)
            request.session_id = external_id
            self.store.update_session(
                session.session_id,
                external_id=external_id,
                state=SessionState.ACTIVE.value,
            )
        except Cancelled:
            self.store.update_session(
                session.session_id, state=SessionState.CANCELLED.value
            )
            raise
        except RuntimeUnavailable as exc:
            self.store.update_session(
                session.session_id, state=SessionState.FAILED.value, error=str(exc)
            )
            raise ProviderUnavailable(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - a runtime failure is reported
            self.store.update_session(
                session.session_id,
                state=SessionState.FAILED.value,
                error=str(exc)[:2000],
            )
            raise ProviderUnavailable(f"the {role} session failed: {exc}") from exc
        try:
            result: RuntimeResult = runtime.run(request, token=token, on_event=_event)
        except Cancelled:
            self.store.update_session(
                session.session_id, state=SessionState.CANCELLED.value
            )
            raise
        except Exception as exc:  # noqa: BLE001
            self.store.update_session(
                session.session_id,
                state=SessionState.FAILED.value,
                error=str(exc)[:2000],
            )
            raise ProviderUnavailable(f"the {role} session failed: {exc}") from exc
        if not result.ok:
            error = result.error or "the model returned no usable reply"
            self.store.update_session(
                session.session_id,
                state=SessionState.FAILED.value,
                error=error[:2000],
            )
            self.registry.mark_unavailable(entry, error)
            raise ProviderUnavailable(error)
        self.store.update_session(
            session.session_id,
            state=SessionState.COMPLETED.value,
            last_event="reply received",
        )
        return RoleRun(
            text=result.text,
            session_id=session.session_id,
            external_id=result.external_session_id or request.session_id,
            model=entry.label,
            tool_calls=list(result.tool_calls),
            usage=dict(result.usage),
            events=list(result.events),
        )


__all__ = ["RoleRun", "SessionRunner", "SessionState"]
