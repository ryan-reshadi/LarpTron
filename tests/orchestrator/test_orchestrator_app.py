"""Tests for the slim OpenUltron server app and local speech endpoints."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.orchestrator.conftest import Harness
from ultron.server.orchestrator_app import create_orchestrator_app
from ultron.speech import local_voice, voice_profile


@pytest.fixture
def client(harness: Harness) -> TestClient:
    app = create_orchestrator_app(
        orchestrator_factory=lambda: harness.orchestrator, start=False
    )
    return TestClient(app)


def test_health_and_workspace(client: TestClient, harness: Harness) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"ok": True, "service": "openultron"}
    workspace = client.get("/api/workspace/default")
    assert workspace.status_code == 200
    assert workspace.json()["project_root"] == harness.orchestrator.config.project_root
    assert "runtime" in workspace.json()


def test_status_uses_canonical_route(client: TestClient) -> None:
    status = client.get("/api/status")
    assert status.status_code == 200
    assert status.json()["runtime"] == "opencode"
    assert status.json()["zero_spend"]["default_state"] == "ZERO_COST_ONLY"


def test_local_voice_info(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        local_voice,
        "voice_info",
        lambda: {
            "default": {"provider": "piper", "voice": "en_GB-test-medium"},
            "providers": [
                {"id": "piper", "available": True, "voices": ["en_GB-test-medium"]}
            ],
        },
    )
    body = client.get("/v1/ultron/voice/info").json()
    assert body["default"]["provider"] == "piper"
    assert body["providers"][0]["available"] is True


def test_local_speak_returns_wav_without_cloud(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        local_voice,
        "settings_from_request",
        lambda **kwargs: SimpleNamespace(
            provider=kwargs.get("provider") or "piper",
            voice=kwargs.get("voice") or "default",
        ),
    )
    def fake_synthesize(text: str, settings: object) -> tuple[list[float], int]:
        seen["text"] = text
        seen["settings"] = settings
        return [0.0], 16000

    monkeypatch.setattr(local_voice, "synthesize", fake_synthesize)
    monkeypatch.setattr(
        voice_profile, "wav_bytes", lambda audio, sr: b"RIFF-test-wav"
    )
    response = client.post(
        "/v1/ultron/speak",
        json={"text": "Hello", "provider": "piper", "voice": "v1"},
    )
    assert response.status_code == 200, response.text
    assert response.content == b"RIFF-test-wav"
    assert response.headers["content-type"].startswith("audio/wav")
    assert response.headers["x-voice-provider"] == "piper"
    assert seen["text"] == "Hello"


def test_local_speak_reports_missing_voice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        local_voice,
        "settings_from_request",
        lambda **kwargs: SimpleNamespace(provider="piper", voice="default"),
    )

    def fail(text: str, settings: object) -> tuple[list[float], int]:
        raise local_voice.VoiceUnavailable("Piper voice not installed", "Download it")

    monkeypatch.setattr(local_voice, "synthesize", fail)
    response = client.post("/v1/ultron/speak", json={"text": "Hello"})
    assert response.status_code == 503
    assert "Piper voice not installed" in response.json()["detail"]


def test_transcribe_uses_local_speech(
    client: TestClient, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, object] = {}

    def fake_transcribe(audio: bytes, format: str = "wav") -> dict[str, object]:
        calls["bytes"] = len(audio)
        calls["format"] = format
        return {
            "text": "hello world",
            "language": "en",
            "duration_seconds": 1.25,
            "backend": "whisper",
        }

    monkeypatch.setattr(harness.orchestrator.speech, "transcribe", fake_transcribe)
    response = client.post(
        "/v1/speech/transcribe",
        files={"file": ("speech.webm", io.BytesIO(b"fake-audio"), "audio/webm")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["text"] == "hello world"
    assert body["language"] == "en"
    assert body["confidence"] is None
    assert body["duration_seconds"] == 1.25
    assert body["backend"] == "whisper"
    assert calls == {"bytes": len(b"fake-audio"), "format": "webm"}


def test_transcribe_rejects_empty_upload(client: TestClient) -> None:
    response = client.post(
        "/v1/speech/transcribe",
        files={"file": ("speech.webm", io.BytesIO(b""), "audio/webm")},
    )
    assert response.status_code == 422


def test_speech_health_reports_local_backends(
    client: TestClient, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harness.orchestrator.speech,
        "status",
        lambda: {"stt": {"available": True, "backend": "whisper", "reason": ""}},
    )
    monkeypatch.setattr(
        local_voice,
        "voice_info",
        lambda: {
            "providers": [
                {
                    "id": "piper",
                    "available": True,
                    "default_voice": "en_GB-test-medium",
                    "reason": "",
                }
            ]
        },
    )
    stt = client.get("/v1/speech/health").json()
    assert stt["available"] is True
    assert stt["backend"] == "whisper"
    tts = client.get("/v1/speech/tts/health").json()
    assert tts["available"] is True
    assert tts["cloud"] is False
    assert tts["voice_id"] == "en_GB-test-medium"


def test_unknown_api_path_is_json_404(client: TestClient) -> None:
    assert client.get("/api/does-not-exist").status_code == 404
    assert client.get("/ui").status_code == 404
