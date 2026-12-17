"""Run the research model with read access to one temporary evidence file."""

import math
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Timer

import httpx

from ultron.orchestrator.providers import ProviderUnavailable, capability_requirements
from ultron.orchestrator.runtime import (
    RESEARCH_EVIDENCE_FILE,
    CancellationToken,
    OpenCodeRuntime,
    OpenCodeServer,
    RuntimeRequest,
    RuntimeUnavailable,
)


class ResearchUnavailable(ValueError):
    """A short, auditable reason for local fallback."""

    def __init__(self, reason, retry_after=0):
        super().__init__(reason)
        self.retry_after = retry_after


@dataclass(frozen=True)
class ResearchReply:
    text: str
    model: str
    attempts: int


def _unavailable(registry, policy, reason):
    """Report the earliest eligible reset without exposing provider messages."""
    now = time.time()
    resets = []
    for entry in registry.eligible(
        policy=policy, now=math.inf, **capability_requirements("researcher")
    ):
        state = registry.state_of(entry)
        reset = float(state.get("retry_after") or 0)
        if state.get("reason") == "research rate limit" and now < reset < math.inf:
            resets.append(reset)
        else:
            return ResearchUnavailable(reason)
    if resets:
        return ResearchUnavailable("rate_limited", math.ceil(min(resets) - now))
    return ResearchUnavailable(reason)


def research(supervisor, command, system, payload, deadline):
    if supervisor is None or supervisor.runtime_factory is None:
        raise ResearchUnavailable("runtime_unconfigured")
    registry = supervisor.registry.research_registry()
    entries = registry.eligible(
        policy=supervisor.policy, **capability_requirements("researcher")
    )
    if not entries:
        raise _unavailable(registry, supervisor.policy, "no_eligible_model")
    try:
        with tempfile.TemporaryDirectory(prefix="ultron-question-") as workspace:
            (Path(workspace) / RESEARCH_EVIDENCE_FILE).write_text(
                payload, encoding="utf-8"
            )
            remaining = deadline - time.monotonic()
            if remaining < 1:
                raise ResearchUnavailable("deadline")
            with OpenCodeServer(
                command=command,
                workspace=workspace,
                start_timeout=min(5, remaining),
                evidence_only=True,
            ) as server:
                quota = False
                for attempt, entry in enumerate(entries, 1):
                    remaining = deadline - time.monotonic()
                    if remaining < 0.5:
                        break
                    supervisor.policy.authorize(entry, purpose="researcher.reasoning")
                    runtime = OpenCodeRuntime(
                        server.base_url,
                        password=server.password,
                        timeout=remaining,
                        workspace=workspace,
                    )
                    token = CancellationToken()
                    timer = Timer(remaining, token.cancel)
                    timer.start()
                    try:
                        request = RuntimeRequest(
                            role="researcher",
                            provider=entry.provider,
                            model=entry.model,
                            system_prompt=system,
                            prompt=(
                                f"Read {RESEARCH_EVIDENCE_FILE} with the read tool. "
                                "It contains the question and sources in JSON. "
                                "Return only the requested JSON response."
                            ),
                            timeout=remaining,
                        )
                        result = runtime.run(request, token=token)
                        if result.ok:
                            registry.mark_available(entry)
                            return ResearchReply(result.text, entry.label, attempt)
                        message = result.error.lower()
                        quota = any(
                            term in message
                            for term in ("usage limit", "rate limit", "quota", "429")
                        )
                        if not quota:
                            raise ResearchUnavailable("agent_unavailable")
                        registry.mark_unavailable(
                            entry,
                            "research rate limit",
                            retry_after_seconds=result.retry_after_seconds or 60.0,
                        )
                    finally:
                        timer.cancel()
                        runtime.close()
                raise _unavailable(
                    registry, supervisor.policy, "rate_limited" if quota else "deadline"
                )
    except (ProviderUnavailable, RuntimeUnavailable, httpx.HTTPError, OSError) as exc:
        raise ResearchUnavailable("runtime_unavailable") from exc
