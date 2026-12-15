"""Helpers for local interpretation tests: a fake provider and harness."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from tests.orchestrator.conftest import Harness, Project, make_config
from ultron.orchestrator import Orchestrator
from ultron.orchestrator.local_provider import LocalCompletion, LocalModelProvider


class FakeLocalProvider(LocalModelProvider):
    """Deterministic provider used to test the workflow without a network."""

    name = "fake"

    def __init__(
        self,
        *replies: str,
        responder: Callable[[str, int], str] | None = None,
        fail: (
            BaseException | Callable[["FakeLocalProvider"], BaseException] | None
        ) = None,
        model: str = "fake/model",
        delay: float = 0.0,
    ) -> None:
        self.replies = list(replies)
        self.responder = responder
        self.fail = fail
        self.model = model
        self.base_url = "http://127.0.0.1:10100/inference/v1"
        self.delay = delay
        self.prompts: list[str] = []
        self.messages: list[list[dict[str, str]]] = []
        self.kwargs: list[dict[str, Any]] = []
        self.calls = 0

    def list_models(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        return [{"id": self.model, "object": "model"}]

    def complete(
        self,
        messages: Any,
        *,
        temperature: float = 0.0,
        max_tokens: int = 600,
        timeout: float = 30.0,
        reasoning_effort: str = "",
        cancel_token: Any = None,
    ) -> LocalCompletion:
        self.calls += 1
        prompt = str(messages[0].get("content") or "")
        self.prompts.append(prompt)
        self.messages.append([dict(item) for item in messages])
        self.kwargs.append(
            {
                "temperature": temperature,
                "max_tokens": max_tokens,
                "timeout": timeout,
                "reasoning_effort": reasoning_effort,
            }
        )
        if self.delay:
            time.sleep(self.delay)
        if self.fail is not None:
            error = self.fail(self) if callable(self.fail) else self.fail
            raise error
        if self.responder is not None:
            text = self.responder(prompt, self.calls)
        elif self.replies:
            text = self.replies.pop(0)
        else:
            raise AssertionError(
                f"no reply scripted for local model call {self.calls}"
            )
        return LocalCompletion(
            text=text,
            provider=self.name,
            model=self.model,
            usage={"prompt_tokens": 100, "completion_tokens": 20},
            elapsed=0.01,
            time_to_first_token=0.05,
        )


def interp(
    intent: str,
    operations: list[dict[str, Any]] | None = None,
    *,
    answer: str | None = None,
    clarification_required: bool = False,
    clarification_question: str | None = None,
) -> str:
    return json.dumps(
        {
            "intent": intent,
            "operations": list(operations or []),
            "answer": answer,
            "clarification_required": clarification_required,
            "clarification_question": clarification_question,
        }
    )


def op_create_work_item(
    title: str, *, runnable: bool = False, **fields: Any
) -> dict[str, Any]:
    return {
        "operation": "create_work_item",
        "work_item": {"title": title, "runnable": runnable, **fields},
    }


def op_update_work_item(
    work_item_id: str, expected_version: int, **changes: Any
) -> dict[str, Any]:
    return {
        "operation": "update_work_item",
        "target_work_item_id": work_item_id,
        "expected_version": expected_version,
        "changes": changes,
    }


def op_cancel_work_item(work_item_id: str, reason: str = "") -> dict[str, Any]:
    return {
        "operation": "cancel_work_item",
        "target_work_item_id": work_item_id,
        "reason": reason,
    }


# Legacy helper names used by existing tests; Work Item is the only object type.
def op_create_task(title: str, **fields: Any) -> dict[str, Any]:
    fields.setdefault("runnable", False)
    return op_create_work_item(title, **fields)


def op_update_task(
    task_id: str, expected_version: int, **changes: Any
) -> dict[str, Any]:
    return op_update_work_item(task_id, expected_version, **changes)


def op_cancel_task(task_id: str, reason: str = "") -> dict[str, Any]:
    return op_cancel_work_item(task_id, reason)


def make_local(
    tmp_path: Path,
    project: Project,
    provider: FakeLocalProvider | None = None,
    **config_overrides: Any,
) -> tuple[Harness, FakeLocalProvider]:
    config, _ = make_config(tmp_path, project.path)
    config.local_provider = "magnitude"
    config.local_model = "test/model"
    config.local_temperature = 0.0
    config.local_max_tokens = 400
    config.local_timeout = 5.0
    config.local_reasoning_effort = "none"
    config.local_model_check_ttl = 0.0
    for name, value in config_overrides.items():
        setattr(config, name, value)
    config.validate()
    fake = provider or FakeLocalProvider()
    orchestrator = Orchestrator(config, local_provider=fake)
    harness = Harness(orchestrator=orchestrator, project=project)
    orchestrator.runtime_factory = harness.factory
    orchestrator.sessions.runtime_factory = harness.factory
    orchestrator.supervisor.runtime_factory = harness.factory
    orchestrator.reviewer.runtime_factory = harness.factory
    if orchestrator.cim.reviewer is not None:
        orchestrator.cim.reviewer.reviewer = orchestrator.reviewer
    return harness, fake


def close_local(harness: Harness) -> None:
    orchestrator = harness.orchestrator
    try:
        orchestrator.stop(timeout=5.0)
    finally:
        try:
            if orchestrator.local_provider is not None:
                orchestrator.local_provider.close()
        finally:
            cim_store = getattr(orchestrator.cim, "store", None)
            if cim_store is not None:
                cim_store.close()
            orchestrator.store.close()


__all__ = [
    "FakeLocalProvider",
    "close_local",
    "interp",
    "make_local",
    "op_cancel_task",
    "op_cancel_work_item",
    "op_create_task",
    "op_create_work_item",
    "op_update_task",
    "op_update_work_item",
]
