"""Independent review and deterministic acceptance.

The reviewer is a separate role with its own session and read-only inputs. It
gets the original request, acceptance criteria, the integrated diff and the raw
test output, and must return a structured verdict. OpenUltron, not the reviewer
and not the implementer, decides acceptance.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping

from ultron.orchestrator.models import (
    Mission,
    MissionState,
    OrchestratorError,
    TaskState,
)
from ultron.orchestrator.providers import (
    ModelRegistry,
    ProviderUnavailable,
    ZeroSpendPolicy,
)
from ultron.orchestrator.roles import REVIEWER, system_prompt
from ultron.orchestrator.runtime import CancellationToken, RuntimeRequest
from ultron.orchestrator.supervisor import parse_review

logger = logging.getLogger(__name__)

MAX_DIFF_CHARS = 200000


@dataclass
class ReviewOutcome:
    verdict: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    model: str = ""
    session_id: str = ""

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "findings": [dict(item) for item in self.findings],
            "summary": self.summary,
            "model": self.model,
            "session_id": self.session_id,
        }


@dataclass
class AcceptanceCheck:
    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


class Reviewer:
    """One reviewer session per review. Never edits implementation files."""

    def __init__(
        self,
        store: Any,
        registry: ModelRegistry,
        policy: ZeroSpendPolicy,
        *,
        runtime_factory: Any = None,
        max_prompt_chars: int = 24000,
        session_timeout: float = 900.0,
    ) -> None:
        self.store = store
        self.registry = registry
        self.policy = policy
        self.runtime_factory = runtime_factory
        self.max_prompt_chars = max_prompt_chars
        self.session_timeout = session_timeout

    def _prompt(
        self,
        mission: Mission,
        diff: str,
        evidence: list[Mapping[str, Any]],
        change_summary: str,
    ) -> str:
        tasks = self.store.list_tasks(mission_id=mission.mission_id, limit=100)
        task_lines = (
            "\n".join(f"- {task.task_id} [{task.state}] {task.title}" for task in tasks)
            or "(no tasks)"
        )
        evidence_lines = (
            "\n".join(
                f"- {item.get('command')}: "
                + ("PASS" if item.get("passed") else "FAIL")
                + f" ({item.get('summary', '')})\n"
                + str(item.get("output", ""))[-2000:]
                for item in evidence
            )
            or "(no test evidence was produced)"
        )
        criteria = "\n".join(f"- {item}" for item in mission.acceptance_criteria) or (
            "(no explicit acceptance criteria were recorded)"
        )
        patch = diff or "(no diff was captured)"
        if len(patch) > MAX_DIFF_CHARS:
            patch = patch[:MAX_DIFF_CHARS] + "\n[...diff truncated...]"
        return "\n".join(
            [
                "Original user goal:",
                mission.goal,
                "",
                "Acceptance criteria:",
                criteria,
                "",
                "Mission tasks:",
                task_lines,
                "",
                "Implementer summary:",
                change_summary or "(none)",
                "",
                "Raw test evidence:",
                evidence_lines,
                "",
                "Integrated diff:",
                patch,
                "",
                "Review this change against the goal and criteria. Look for a "
                "counterexample that breaks accepted behavior. Return the review "
                "JSON object only.",
            ]
        )[: self.max_prompt_chars]

    def review(
        self,
        *,
        mission: Mission,
        diff: str,
        evidence: list[Mapping[str, Any]],
        change_summary: str = "",
        token: CancellationToken | None = None,
    ) -> ReviewOutcome:
        from ultron.orchestrator.providers import select_model

        entry = select_model(self.registry, self.policy, REVIEWER)
        self.policy.authorize(entry, purpose="reviewer.review")
        if self.runtime_factory is None:
            raise ProviderUnavailable("no reviewer runtime is configured")
        runtime = self.runtime_factory(REVIEWER, entry, mission.workspace_id)
        if runtime is None or not runtime.available():
            raise ProviderUnavailable(
                f"the {entry.provider} runtime is not reachable for review"
            )
        session = self.store.create_session(
            role=REVIEWER,
            mission_id=mission.mission_id,
            runtime=runtime.name,
            provider=entry.provider,
            model=entry.model,
        )
        self.store.update_session(session.session_id, state="active")
        request = RuntimeRequest(
            role=REVIEWER,
            prompt=self._prompt(mission, diff, evidence, change_summary),
            system_prompt=system_prompt(REVIEWER),
            mission_id=mission.mission_id,
            conversation_id=mission.conversation_id,
            provider=entry.provider,
            model=entry.model,
            timeout=self.session_timeout,
        )
        try:
            external_id = runtime.start_session(request)
            request.session_id = external_id
            self.store.update_session(
                session.session_id, external_id=external_id, state="active"
            )
            result = runtime.run(request, token=token)
        except Exception as exc:  # noqa: BLE001 - reported, never a pass
            self.store.update_session(
                session.session_id, state="failed", error=str(exc)[:2000]
            )
            raise ProviderUnavailable(f"the review session failed: {exc}") from exc
        if not result.ok:
            self.store.update_session(
                session.session_id,
                state="failed",
                error=(result.error or "no reply")[:2000],
            )
            raise ProviderUnavailable(result.error or "the reviewer returned no reply")
        parsed = parse_review(result.text)
        self.store.update_session(session.session_id, state="completed")
        return ReviewOutcome(
            verdict=str(parsed["verdict"]),
            findings=list(parsed["findings"]),
            summary=str(parsed["summary"]),
            model=entry.label,
            session_id=session.session_id,
        )


def acceptance_checks(
    store: Any,
    mission: Mission,
    *,
    change: Any = None,
    review: ReviewOutcome | None = None,
    require_review: bool = True,
) -> list[AcceptanceCheck]:
    """Deterministic acceptance. Every check must pass to accept a mission."""
    tasks = store.list_tasks(mission_id=mission.mission_id, limit=200)
    unfinished = [
        task.task_id
        for task in tasks
        if TaskState(task.state) not in {TaskState.DONE, TaskState.CANCELLED}
    ]
    checks = [
        AcceptanceCheck(
            "tasks_complete",
            not unfinished,
            "unfinished: " + ", ".join(unfinished[:5]) if unfinished else "",
        ),
        AcceptanceCheck(
            "mission_state",
            MissionState(mission.state) is MissionState.ACCEPTANCE_PENDING,
            f"state is {mission.state}",
        ),
    ]
    if change is not None:
        integrated = str(getattr(change, "status", "")) in {
            "integrated",
            "ChangeStatus.INTEGRATED",
        }
        checks.append(
            AcceptanceCheck(
                "change_integrated",
                integrated and bool(getattr(change, "integration_revision", "")),
                f"status {getattr(change, 'status', '')}, "
                f"revision {getattr(change, 'integration_revision', '') or '-'}",
            )
        )
        evidence = list(getattr(getattr(change, "proposal", None), "test_evidence", []))
        failed = [item for item in evidence if item.passed is False]
        checks.append(
            AcceptanceCheck(
                "tests_passed",
                not failed,
                f"{len(evidence)} command(s), {len(failed)} failed",
            )
        )
    else:
        checks.append(
            AcceptanceCheck("change_integrated", False, "no integrated change")
        )
    if require_review:
        checks.append(
            AcceptanceCheck(
                "review_passed",
                bool(review is not None and review.passed),
                review.verdict if review else "no review result",
            )
        )
    criteria_recorded = bool(mission.acceptance_criteria)
    checks.append(
        AcceptanceCheck(
            "criteria_recorded",
            criteria_recorded,
            "" if criteria_recorded else "no acceptance criteria were recorded",
        )
    )
    return checks


def accept(
    store: Any,
    mission: Mission,
    *,
    checks: list[AcceptanceCheck],
    change: Any = None,
    review: ReviewOutcome | None = None,
) -> Mission:
    """Move a mission to ACCEPTED only when every check passed."""
    failed = [check for check in checks if not check.passed]
    if failed:
        raise OrchestratorError(
            "acceptance is blocked by: "
            + "; ".join(f"{check.name} ({check.detail})" for check in failed)
        )
    result = {
        "accepted_at": __import__("time").time(),
        "change_id": getattr(change, "change_id", ""),
        "integration_revision": getattr(change, "integration_revision", ""),
        "review": review.to_dict() if review else {},
        "checks": [check.to_dict() for check in checks],
    }
    accepted = store.transition_mission(
        mission.mission_id,
        MissionState.ACCEPTED,
        result=result,
        reason="all acceptance checks passed",
    )
    store.append_audit(
        "mission_accepted",
        actor="openultron",
        subject_type="mission",
        subject_id=mission.mission_id,
        conversation_id=mission.conversation_id,
        mission_id=mission.mission_id,
        message="accepted",
        data={
            "change_id": result["change_id"],
            "revision": result["integration_revision"],
        },
    )
    return accepted


__all__ = [
    "AcceptanceCheck",
    "ReviewOutcome",
    "Reviewer",
    "accept",
    "acceptance_checks",
]
