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
from ultron.orchestrator.notifications import ensure_terminal_notification
from ultron.orchestrator.providers import ModelRegistry, ZeroSpendPolicy
from ultron.orchestrator.roles import REVIEWER, system_prompt
from ultron.orchestrator.runtime import CancellationToken
from ultron.orchestrator.sessions import SessionRunner
from ultron.orchestrator.supervisor import parse_review

logger = logging.getLogger(__name__)

MAX_DIFF_CHARS = 200000


@dataclass
class ReviewOutcome:
    verdict: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    executive_summary: str = ""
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
            "executive_summary": self.executive_summary,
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
                "counterexample that breaks accepted behavior. The diff and test "
                "evidence above are the complete record: do not call any tools, "
                "open files or run commands. Reply in this single message with "
                "the review JSON object only.",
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
        # SessionRunner gives the reviewer the same model rotation and
        # availability marking as every other role: when one free model hits
        # its usage limit, the next eligible model reviews the same diff.
        runner = SessionRunner(
            self.store,
            self.registry,
            self.policy,
            runtime_factory=self.runtime_factory,
            default_timeout=self.session_timeout,
        )
        run = runner.run(
            REVIEWER,
            prompt=self._prompt(mission, diff, evidence, change_summary),
            system=system_prompt(REVIEWER),
            mission_id=mission.mission_id,
            conversation_id=mission.conversation_id,
            workspace=mission.workspace_id,
            token=token,
            purpose="reviewer.review",
            timeout=self.session_timeout,
            max_models=0,
        )
        parsed = parse_review(run.text)
        return ReviewOutcome(
            verdict=str(parsed["verdict"]),
            findings=list(parsed["findings"]),
            summary=str(parsed["summary"]),
            executive_summary=str(parsed["executive_summary"]),
            model=run.model,
            session_id=run.session_id,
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
    ensure_terminal_notification(store, mission.mission_id)
    return accepted


__all__ = [
    "AcceptanceCheck",
    "ReviewOutcome",
    "Reviewer",
    "accept",
    "acceptance_checks",
]
