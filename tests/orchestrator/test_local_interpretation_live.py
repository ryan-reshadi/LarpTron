"""Live smoke test against the configured Magnitude + Nemotron model.

Skipped by default so the test suite never depends on a network or model.
Run with ULTRON_RUN_LIVE_TESTS=1 and Magnitude running on loopback.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.orchestrator.conftest import Project, make_config
from ultron.orchestrator import Orchestrator
from ultron.orchestrator.config import (
    DEFAULT_LOCAL_MODEL_ID,
    DEFAULT_MAGNITUDE_BASE_URL,
)
from ultron.orchestrator.local_provider import MagnitudeProvider


@pytest.mark.live
def test_live_magnitude_nemotron_smoke(tmp_path: Path, project: Project) -> None:
    if os.environ.get("ULTRON_RUN_LIVE_TESTS") != "1":
        pytest.skip("set ULTRON_RUN_LIVE_TESTS=1 to run the live Magnitude smoke test")
    model_id = os.environ.get("ULTRON_LOCAL_MODEL_ID") or DEFAULT_LOCAL_MODEL_ID
    base_url = (
        os.environ.get("ULTRON_MAGNITUDE_BASE_URL") or DEFAULT_MAGNITUDE_BASE_URL
    )
    probe = MagnitudeProvider(base_url=base_url, model=model_id, timeout=5.0)
    health = probe.health(timeout=2.0)
    probe.close()
    if not health.get("available"):
        pytest.skip(f"Magnitude is not reachable at {base_url}: {health}")
    if not health.get("model_available"):
        pytest.skip(
            f"model {model_id!r} is not listed by Magnitude at {base_url}; "
            f"available: {health.get('models')}"
        )
    config, _ = make_config(tmp_path, project.path)
    config.local_provider = "magnitude"
    config.magnitude_base_url = base_url
    config.local_model = model_id
    config.local_timeout = 60.0
    config.local_model_check_ttl = 0.0
    config.validate()
    orchestrator = Orchestrator(config)
    try:
        conversation = orchestrator.start_conversation(
            "live", str(project.path)
        )["conversation_id"]
        first = orchestrator.say(
            conversation,
            "Create a task called Buy milk with high priority",
            wait=True,
            timeout=90.0,
        )
        assert first["state"] == "completed", first
        tasks = orchestrator.store.list_work_items(conversation_id=conversation)
        assert len(tasks) == 1, first
        second = orchestrator.say(
            conversation, "Make it due tomorrow at 5 PM", wait=True, timeout=90.0
        )
        assert second["state"] in {"completed", "failed"}, second
        outcomes = [
            event["data"]
            for event in orchestrator.audit(limit=100)
            if event["event_type"] == "local_interpretation_outcome"
        ]
        assert outcomes
        assert outcomes[0]["outcome"] == "applied"
        assert outcomes[0]["provider"] == "magnitude"
        assert outcomes[0]["model"] == model_id
        print(json.dumps(outcomes, indent=2))
    finally:
        orchestrator.close()
