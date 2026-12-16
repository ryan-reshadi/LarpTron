"""Run the research model with read access to one temporary evidence file."""

import tempfile
import time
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


def research(supervisor, command, system, payload, deadline):
    if supervisor is None or supervisor.runtime_factory is None:
        raise ResearchUnavailable("runtime_unconfigured")
    registry = supervisor.registry.research_registry()
    entries = registry.eligible(
        policy=supervisor.policy, **capability_requirements("researcher")
    )
    if not entries:
        raise ResearchUnavailable("no_eligible_model")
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
                for entry in entries:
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
                            return result.text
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
                raise ResearchUnavailable("rate_limited" if quota else "deadline")
    except (ProviderUnavailable, RuntimeUnavailable, httpx.HTTPError, OSError) as exc:
        raise ResearchUnavailable("runtime_unavailable") from exc
