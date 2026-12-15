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
    capability_requirements,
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
        max_models: int = 0,
    ) -> RoleRun:
        """Run one role, rotating across eligible free models on failure.

        ``max_models`` caps the rotation when positive; zero tries every
        eligible model, so one model's quota never blocks the role.
        """
        if model is not None:
            candidates = [model]
        else:
            needs = capability_requirements(role)
            eligible = self.registry.eligible(policy=self.policy, **needs)
            candidates = eligible if max_models <= 0 else eligible[:max_models]
            if not candidates:
                # Same error path as before: explains why nothing is eligible.
                select_model(self.registry, self.policy, role)
        last_error = ""
        for index, entry in enumerate(candidates):
            try:
                return self._attempt(
                    role,
                    entry,
                    prompt=prompt,
                    system=system,
                    mission_id=mission_id,
                    conversation_id=conversation_id,
                    workspace=workspace,
                    token=token,
                    purpose=purpose,
                    metadata=metadata,
                    timeout=timeout,
                )
            except ProviderUnavailable as exc:
                if token is not None and token.cancelled:
                    raise
                last_error = str(exc)
                if index + 1 >= len(candidates):
                    raise
                self.store.append_audit(
                    "model_rotated",
                    actor="openultron",
                    subject_type="model",
                    subject_id=entry.label,
                    message=last_error[:300],
                    data={"from": entry.label, "attempt": index + 1},
                )
        raise ProviderUnavailable(last_error or "no eligible model is registered")

    def _attempt(
        self,
        role: str,
        entry: ModelEntry,
        *,
        prompt: str,
        system: str = "",
        mission_id: str = "",
        conversation_id: str = "",
        workspace: str = "",
        token: CancellationToken | None = None,
        purpose: str = "",
        metadata: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> RoleRun:
        self.policy.authorize(entry, purpose=purpose or f"{role}.reasoning")
        runtime = self.runtime_for(role, entry, workspace)
        try:
            return self._run_attempt(
                runtime,
                role,
                entry,
                prompt=prompt,
                system=system,
                mission_id=mission_id,
                conversation_id=conversation_id,
                workspace=workspace,
                token=token,
                metadata=metadata,
                timeout=timeout,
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

    def _run_attempt(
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
        metadata: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> RoleRun:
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
            if (token is not None and token.cancelled) or error == "cancelled":
                self.store.update_session(
                    session.session_id, state=SessionState.CANCELLED.value
                )
                raise Cancelled(error or "the mission was cancelled")
            self.store.update_session(
                session.session_id,
                state=SessionState.FAILED.value,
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
