"""Fixtures for the orchestrator tests: a real Git project, a fake runtime and
a fully wired orchestrator with no network access and no model provider.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import pytest

from ultron.orchestrator import Orchestrator, OrchestratorConfig
from ultron.orchestrator.providers import ModelEntry, ModelRegistry
from ultron.orchestrator.runtime import AgentRuntime, RuntimeEvent, RuntimeResult

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Ultron Test",
    "GIT_AUTHOR_EMAIL": "ultron-test@example.invalid",
    "GIT_COMMITTER_NAME": "Ultron Test",
    "GIT_COMMITTER_EMAIL": "ultron-test@example.invalid",
}


def git(path: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
        env={**dict(__import__("os").environ), **GIT_ENV},
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {completed.stderr}")
    return completed.stdout.strip()


class Project:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.name", "Ultron Test")
        git(path, "config", "user.email", "ultron-test@example.invalid")
        git(path, "config", "commit.gpgsign", "false")
        git(path, "config", "core.autocrlf", "false")
        (path / ".gitattributes").write_bytes(b"* text=auto eol=lf\n")
        self.write("README.md", "demo project\n")
        self.commit("initial")

    def write(self, rel: str, text: str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def read(self, rel: str) -> str:
        return (self.path / rel).read_text(encoding="utf-8")

    def exists(self, rel: str) -> bool:
        return (self.path / rel).exists()

    def files(self) -> list[str]:
        return git(self.path, "ls-files").splitlines()

    def commit(self, message: str = "commit") -> str:
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", message)
        return self.head()

    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD")

    def is_clean(self) -> bool:
        return git(self.path, "status", "--porcelain") == ""


class RoleRuntime(AgentRuntime):
    """A deterministic runtime. Each role calls a handler that returns text."""

    name = "fake"

    def __init__(self, role: str, handler: Callable[[Any], str]) -> None:
        self.role = role
        self.handler = handler
        self.requests: list[Any] = []
        self.sessions: list[str] = []
        self.cancels: list[str] = []

    def available(self) -> bool:
        return True

    def start_session(self, request: Any) -> str:
        session = f"ext-{self.role}-{len(self.sessions) + 1}"
        self.sessions.append(session)
        return session

    def run(self, request, token=None, on_event=None) -> RuntimeResult:
        self.requests.append(request)
        if token is not None and token.cancelled:
            return RuntimeResult(ok=False, error="cancelled")
        if on_event is not None:
            on_event(RuntimeEvent(kind="started", text=self.role))
        text = self.handler(request)
        return RuntimeResult(
            ok=True,
            text=text,
            external_session_id=request.session_id or f"ext-{self.role}",
        )

    def cancel(self, external_id: str) -> bool:
        self.cancels.append(external_id)
        return True


def json_reply(payload: dict[str, Any]) -> str:
    return json.dumps(payload)


PROPOSAL_SCHEMA = "openultron.proposal.v1"


def task_reply(title: str, **task: Any) -> str:
    return json_reply(
        {
            "schema": PROPOSAL_SCHEMA,
            "operation": "create_task",
            "task": {"title": title, **task},
        }
    )


def mission_reply(goal: str, plan: list[str], criteria: list[str] | None = None) -> str:
    return json_reply(
        {
            "schema": PROPOSAL_SCHEMA,
            "operation": "create_mission",
            "mission": {
                "goal": goal,
                "plan": [{"title": item} for item in plan],
                "acceptance_criteria": criteria or ["the change is in the project"],
            },
        }
    )


def update_reply(task_id: str, version: int, **changes: Any) -> str:
    return json_reply(
        {
            "schema": PROPOSAL_SCHEMA,
            "operation": "update_task",
            "target_task_id": task_id,
            "expected_version": version,
            "changes": changes,
        }
    )


def review_reply(
    verdict: str = "pass",
    findings: list[dict[str, Any]] | None = None,
    executive_summary: str | None = None,
) -> str:
    return json_reply(
        {
            "verdict": verdict,
            "findings": findings or [],
            "summary": f"review {verdict}",
            "executive_summary": executive_summary
            or f"The change was reviewed and the verdict is {verdict}.",
        }
    )


@dataclass
class Harness:
    orchestrator: Orchestrator
    project: Project
    runtimes: dict[str, RoleRuntime] = field(default_factory=dict)
    replies: dict[str, list[str]] = field(default_factory=dict)

    def factory(self, role: str, entry: Any, workspace: str) -> AgentRuntime:
        runtime = self.runtimes.get(role)
        if runtime is None:
            raise AssertionError(f"no runtime registered for {role}")
        return runtime

    def set_supervisor(self, *replies: str) -> RoleRuntime:
        queue = list(replies)

        def handler(request: Any) -> str:
            if queue:
                return queue.pop(0)
            raise AssertionError(
                "the supervisor was asked more times than the test scripted; "
                f"prompt tail: {request.prompt[-300:]}"
            )

        runtime = RoleRuntime("supervisor", handler)
        self.runtimes["supervisor"] = runtime
        return runtime

    def set_reviewer(self, *replies: str) -> RoleRuntime:
        queue = list(replies)

        def handler(request: Any) -> str:
            if queue:
                return queue.pop(0)
            return review_reply("pass")

        runtime = RoleRuntime("reviewer", handler)
        self.runtimes["reviewer"] = runtime
        return runtime

    def set_implementer(self, handler: Callable[[Any], str]) -> RoleRuntime:
        runtime = RoleRuntime("implementer", handler)
        self.runtimes["implementer"] = runtime
        return runtime

    def drain(self, limit: int = 200) -> list[dict[str, Any]]:
        processed: list[dict[str, Any]] = []
        for _ in range(10):
            batch = self.orchestrator.scheduler.drain(limit=limit)
            processed.extend(batch)
            if not batch:
                break
        return processed

    def say(self, conversation_id: str, text: str, **kwargs: Any) -> dict[str, Any]:
        result = self.orchestrator.say(conversation_id, text, **kwargs)
        self.drain()
        message = self.orchestrator.store.get_message(result["message"]["message_id"])
        if message is not None:
            result["state"] = message.state
            result["task_id"] = message.task_ids[0] if message.task_ids else ""
            result["mission_id"] = message.mission_ids[0] if message.mission_ids else ""
            result["work_item_id"] = result["task_id"]
            result["run_id"] = result["mission_id"]
        result["reply"] = self.orchestrator.conversations.last_reply(conversation_id)
        return result

    def wait_for(self, predicate: Callable[[], bool], timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def mission_states(self) -> list[str]:
        return [mission.state for mission in self.orchestrator.missions.list(limit=50)]


def make_config(tmp_path: Path, project: Path) -> tuple[OrchestratorConfig, Path]:
    models = tmp_path / "models.json"
    models.write_text(
        json.dumps(
            {
                "models": [
                    ModelEntry(
                        provider="opencode",
                        model="free-model-1",
                        cost_class="free",
                        tools=True,
                        streaming=True,
                        context_size=200000,
                        source="test",
                    ).to_dict()
                ]
            }
        ),
        encoding="utf-8",
    )
    config = OrchestratorConfig(
        db_path=str(tmp_path / "orchestrator.db"),
        workspace_root=str(tmp_path / "workspaces"),
        project_root=str(tmp_path),
        models_path=str(models),
        runtime="opencode",
        project_checks=[f'"{sys.executable}" -c "pass"'],
        require_review=True,
        lane_poll_seconds=0.02,
        session_timeout=30.0,
        max_conflict_revisions=2,
    )
    config.validate()
    return config, models


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path / "project")


@pytest.fixture
def harness(tmp_path: Path, project: Project) -> Harness:
    config, _ = make_config(tmp_path, project.path)
    orchestrator = Orchestrator(config)
    test_harness = Harness(orchestrator=orchestrator, project=project)
    orchestrator.runtime_factory = test_harness.factory
    orchestrator.sessions.runtime_factory = test_harness.factory
    orchestrator.supervisor.runtime_factory = test_harness.factory
    orchestrator.reviewer.runtime_factory = test_harness.factory
    if orchestrator.cim.reviewer is not None:
        orchestrator.cim.reviewer.reviewer = orchestrator.reviewer
    try:
        yield test_harness
    finally:
        orchestrator.stop(timeout=5.0)
        cim_store = getattr(orchestrator.cim, "store", None)
        if cim_store is not None:
            cim_store.close()
        orchestrator.store.close()


@pytest.fixture
def conversation(harness: Harness) -> str:
    created = harness.orchestrator.start_conversation("test", str(harness.project.path))
    return created["conversation_id"]


@pytest.fixture
def store(harness: Harness):
    return harness.orchestrator.store


@pytest.fixture
def registry() -> ModelRegistry:
    return ModelRegistry(
        [
            ModelEntry(
                provider="opencode",
                model="free-model-1",
                cost_class="free",
                tools=True,
                streaming=True,
                source="test",
            )
        ]
    )
