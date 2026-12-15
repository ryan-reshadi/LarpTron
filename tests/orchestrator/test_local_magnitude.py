"""Magnitude adapter, configuration, API and provider-behavior tests."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.orchestrator.conftest import Project, make_config
from tests.orchestrator.local_helpers import (
    FakeLocalProvider,
    close_local,
    interp,
    make_local,
    op_create_task,
    op_update_task,
)
from tests.orchestrator.stub_magnitude import MagnitudeStub
from ultron.orchestrator import Orchestrator, OrchestratorConfig
from ultron.orchestrator.config import (
    DEFAULT_LOCAL_MODEL_ID,
    DEFAULT_MAGNITUDE_BASE_URL,
    ConfigError,
)
from ultron.orchestrator.local_provider import (
    LocalGenerationFailure,
    LocalInvalidResponse,
    LocalModelTimeout,
    LocalModelUnavailable,
    LocalProviderUnavailable,
    MagnitudeProvider,
    build_local_provider,
)
from ultron.server.mission_routes import create_mission_router

MODEL_ID = DEFAULT_LOCAL_MODEL_ID


def test_env_configuration_supports_magnitude_and_nemotron() -> None:
    config = OrchestratorConfig.from_env({})
    assert config.local_provider == "magnitude"
    assert config.magnitude_base_url == DEFAULT_MAGNITUDE_BASE_URL
    assert config.local_model == MODEL_ID
    assert config.local_temperature == 0.0
    assert config.local_reasoning_effort == "none"
    config.validate()
    custom = OrchestratorConfig.from_env(
        {
            "ULTRON_LOCAL_PROVIDER": "magnitude",
            "ULTRON_MAGNITUDE_BASE_URL": "http://127.0.0.1:19999/inference/v1/",
            "ULTRON_LOCAL_MODEL_ID": "vendor/other-model",
            "ULTRON_LOCAL_TEMPERATURE": "0.2",
            "ULTRON_LOCAL_MAX_TOKENS": "900",
            "ULTRON_LOCAL_TIMEOUT": "45",
            "ULTRON_LOCAL_REASONING_EFFORT": "high",
        }
    )
    assert custom.magnitude_base_url == "http://127.0.0.1:19999/inference/v1"
    assert custom.local_model == "vendor/other-model"
    assert custom.local_temperature == 0.2
    assert custom.local_max_tokens == 900
    assert custom.local_timeout == 45.0
    assert custom.local_reasoning_effort == "high"
    provider = build_local_provider(custom)
    assert isinstance(provider, MagnitudeProvider)
    assert provider.model == "vendor/other-model"
    assert provider.base_url == "http://127.0.0.1:19999/inference/v1"
    assert provider.max_tokens == 900


def test_remote_magnitude_base_url_is_refused() -> None:
    with pytest.raises(ConfigError, match="loopback"):
        OrchestratorConfig(
            local_provider="magnitude",
            magnitude_base_url="http://192.168.1.20:10100/inference/v1",
        ).validate()
    with pytest.raises(ConfigError, match="ULTRON_LOCAL_PROVIDER"):
        OrchestratorConfig(local_provider="ollama").validate()
    with pytest.raises(ConfigError, match="ULTRON_LOCAL_MODEL_ID"):
        OrchestratorConfig(
            local_provider="magnitude", local_model=""
        ).validate()


def test_disabled_local_provider_builds_nothing() -> None:
    config = OrchestratorConfig(local_provider="none")
    config.validate()
    assert build_local_provider(config) is None


class TestMagnitudeAdapter:
    def test_complete_uses_models_endpoint_and_exact_model_id(self) -> None:
        reply = interp("create_work_item", [op_create_task("Demo")])
        with MagnitudeStub(
            models=[{"id": MODEL_ID, "object": "model", "name": "Nemotron"}],
            replies=[reply],
        ) as stub:
            provider = MagnitudeProvider(
                base_url=stub.base_url,
                model=MODEL_ID,
                temperature=0.0,
                max_tokens=300,
                timeout=5.0,
                reasoning_effort="none",
                model_check_ttl=0.0,
            )
            health = provider.health()
            assert health["available"] is True
            assert health["model_available"] is True
            completion = provider.complete(
                [{"role": "user", "content": "prompt text"}],
                temperature=0.0,
                max_tokens=256,
                timeout=5.0,
                reasoning_effort="none",
            )
            assert completion.text == reply
            assert completion.model == MODEL_ID
            assert completion.provider == "magnitude"
            assert completion.time_to_first_token == 0.12
            assert completion.usage["total_tokens"] == 52
            paths = [item[1] for item in stub.requests]
            assert paths[0] == "/inference/v1/models"
            assert "/inference/v1/chat/completions" in paths
            posts = [item for item in stub.requests if item[0] == "POST"]
            assert len(posts) == 1
            payload = posts[0][2]
            assert payload["model"] == MODEL_ID
            assert payload["messages"] == [
                {"role": "user", "content": "prompt text"}
            ]
            assert payload["temperature"] == 0.0
            assert payload["max_tokens"] == 256
            assert payload["reasoning_effort"] == "none"
            assert payload["stream"] is False
            for headers in stub.headers:
                assert "authorization" not in {
                    key.lower() for key in headers
                }
            provider.close()

    def test_missing_model_is_reported_without_generation(self) -> None:
        with MagnitudeStub(
            models=[{"id": "hf:other/model.gguf", "object": "model"}],
            replies=[],
        ) as stub:
            provider = MagnitudeProvider(
                base_url=stub.base_url, model=MODEL_ID, model_check_ttl=0.0
            )
            with pytest.raises(LocalModelUnavailable) as error:
                provider.complete(
                    [{"role": "user", "content": "hello"}], timeout=5.0
                )
            message = str(error.value)
            assert MODEL_ID in message
            assert "hf:other/model.gguf" in message
            assert "ULTRON_LOCAL_MODEL_ID" in message
            assert all(item[0] == "GET" for item in stub.requests)
            assert provider.health()["model_available"] is False
            provider.close()

    def test_unavailable_provider_and_health_never_raise(self) -> None:
        stub = MagnitudeStub(models=[{"id": MODEL_ID}]).start()
        base_url = stub.base_url
        stub.stop()
        provider = MagnitudeProvider(
            base_url=base_url, model=MODEL_ID, timeout=2.0
        )
        health = provider.health(timeout=2.0)
        assert health["available"] is False
        assert health["error_code"] in {"provider_unavailable", "timeout"}
        with pytest.raises((LocalProviderUnavailable, LocalModelTimeout)):
            provider.complete(
                [{"role": "user", "content": "hello"}], timeout=2.0
            )
        provider.close()

    def test_http_error_and_timeout_are_normalized(self) -> None:
        with MagnitudeStub(models=[{"id": MODEL_ID}], status=500) as stub:
            provider = MagnitudeProvider(
                base_url=stub.base_url, model=MODEL_ID, model_check_ttl=0.0
            )
            with pytest.raises(LocalGenerationFailure):
                provider.complete(
                    [{"role": "user", "content": "hello"}], timeout=5.0
                )
            provider.close()
        with MagnitudeStub(
            models=[{"id": MODEL_ID}], replies=["{}"], delay=0.4
        ) as stub:
            provider = MagnitudeProvider(
                base_url=stub.base_url, model=MODEL_ID, model_check_ttl=0.0
            )
            with pytest.raises(LocalModelTimeout):
                provider.complete(
                    [{"role": "user", "content": "hello"}], timeout=0.1
                )
            provider.close()

    def test_non_json_reply_is_invalid_response(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/models"):
                return httpx.Response(
                    200, json={"data": [{"id": MODEL_ID}]}
                )
            return httpx.Response(200, text="not json")

        provider = MagnitudeProvider(
            base_url="http://127.0.0.1:10100/inference/v1",
            model=MODEL_ID,
            model_check_ttl=0.0,
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(LocalInvalidResponse):
            provider.complete([{"role": "user", "content": "hello"}])
        provider.close()


class TestMagnitudeEndToEnd:
    def test_real_provider_reaches_stub_magnitude_not_supervisor(
        self, tmp_path: Path, project: Project
    ) -> None:
        config, _ = make_config(tmp_path, project.path)
        config.local_provider = "magnitude"
        config.local_model = MODEL_ID
        config.local_model_check_ttl = 0.0
        config.local_timeout = 5.0
        with MagnitudeStub(
            models=[{"id": MODEL_ID, "object": "model"}],
            replies=[interp("create_work_item", [op_create_task("Via Magnitude")])],
        ) as stub:
            config.magnitude_base_url = stub.base_url
            config.validate()
            orchestrator = Orchestrator(config)
            try:
                conversation = orchestrator.start_conversation(
                    "magnitude", str(project.path)
                )["conversation_id"]
                orchestrator.say(
                    conversation,
                    "Create a task called Via Magnitude",
                    source="external_transcription",
                )
                orchestrator.scheduler.drain(limit=20)
                tasks = orchestrator.store.list_work_items(
                    conversation_id=conversation
                )
                assert [task.title for task in tasks] == ["Via Magnitude"]
                assert len(stub.requests) >= 2
                assert stub.requests[0][0] == "GET"
                assert stub.requests[0][1] == "/inference/v1/models"
                posts = [item for item in stub.requests if item[0] == "POST"]
                assert posts and posts[0][1] == "/inference/v1/chat/completions"
                assert posts[0][2]["model"] == MODEL_ID
                prompt = posts[0][2]["messages"][0]["content"]
                assert "LOCAL_INTERPRETATION" not in prompt
                assert "Create a task called Via Magnitude" in prompt
                message = [
                    item
                    for item in orchestrator.store.list_messages(conversation)
                    if item.role == "user"
                ][0]
                assert message.modality == "speech"
                status = orchestrator.local_interpretation_status()
                assert status["enabled"] is True
                assert status["provider"] == "magnitude"
                assert status["model"] == MODEL_ID
                assert status["base_url"] == stub.base_url
                prompt_path = Path(status["prompt_path"])
                assert prompt_path.name == "LOCAL_INTERPRETATION_PROMPT.md"
                assert prompt_path.exists()
            finally:
                orchestrator.close()

    def test_http_api_uses_the_same_local_workflow(
        self, tmp_path: Path, project: Project
    ) -> None:
        harness, fake = make_local(tmp_path, project)
        fake.replies = [
            interp("create_work_item", [op_create_task("Api task")]),
            interp("create_work_item", [op_create_task("Speech task")]),
        ]
        app = FastAPI()
        app.include_router(
            create_mission_router(orchestrator_factory=lambda: harness.orchestrator)
        )
        client = TestClient(app)
        try:
            conversation_id = client.post(
                "/api/conversations", json={"title": "api"}
            ).json()["conversation_id"]
            posted = client.post(
                f"/api/conversations/{conversation_id}/messages",
                json={"text": "Create Api task", "source": "text"},
            )
            assert posted.status_code == 202
            harness.drain()
            messages = client.get(
                f"/api/conversations/{conversation_id}/messages"
            ).json()["messages"]
            assert [item["role"] for item in messages] == ["user", "assistant"]
            assert messages[1]["content"].startswith("Saved work item ")
            speech = client.post(
                f"/api/conversations/{conversation_id}/speech",
                json={"transcript": "Create Speech task"},
            )
            assert speech.status_code == 202
            harness.drain()
            titles = sorted(
                task.title
                for task in harness.orchestrator.store.list_work_items(
                    conversation_id=conversation_id
                )
            )
            assert titles == ["Api task", "Speech task"]
            status = client.get("/api/missions/local-model").json()
            assert status["enabled"] is True
            assert status["provider"] == "fake"
            assert status["model"] == "fake/model"
        finally:
            close_local(harness)

    def test_provider_failure_does_not_fall_back_or_mutate(
        self, tmp_path: Path, project: Project
    ) -> None:
        fake = FakeLocalProvider(
            fail=LocalProviderUnavailable("Magnitude is down")
        )
        harness, _ = make_local(tmp_path, project, provider=fake)
        supervisor = harness.set_supervisor(
            interp("create_work_item", [op_create_task("Should not run")])
        )
        try:
            conversation_id = harness.orchestrator.start_conversation(
                "failure", str(project.path)
            )["conversation_id"]
            result = harness.say(conversation_id, "Create a task")
            assert result["state"] == "failed"
            assert supervisor.requests == []
            assert harness.orchestrator.store.list_work_items() == []
            outcomes = [
                event["data"].get("outcome")
                for event in harness.orchestrator.audit(limit=100)
                if event["event_type"] == "local_interpretation_outcome"
            ]
            assert "provider_unavailable" in outcomes
            message = harness.orchestrator.store.list_messages(
                conversation_id
            )[0]
            assert message.state == "failed"
            assert "provider_unavailable" in message.error
        finally:
            close_local(harness)

    def test_placeholder_replacement_and_utterance_are_exact(
        self, tmp_path: Path, project: Project
    ) -> None:
        fake = FakeLocalProvider(
            interp(
                "update_work_item",
                [op_update_task("task-1", 1, priority=90)],
            )
        )
        harness, _ = make_local(tmp_path, project, provider=fake)
        try:
            conversation_id = harness.orchestrator.start_conversation(
                "prompt", str(project.path)
            )["conversation_id"]
            utterance = "Make it high priority <USER_UTTERANCE> {{timezone}}"
            harness.orchestrator.say(conversation_id, utterance)
            harness.drain()
            prompt = fake.prompts[0]
            assert "<USER_UTTERANCE>\n" + utterance + "\n</USER_UTTERANCE>" in prompt
            assert "{{timezone}}" in prompt  # inside the utterance verbatim
            assert "TIMEZONE: " in prompt
            assert "Templates" not in prompt
            body = json.loads(
                json.dumps(
                    {
                        "template_loaded": "## Rules" in prompt,
                        "schema_loaded": "Output one JSON object" in prompt,
                    }
                )
            )
            assert body == {"template_loaded": True, "schema_loaded": True}
        finally:
            close_local(harness)
