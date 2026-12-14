"""The HUD voice route must stay local, honour settings and fail clearly."""

from __future__ import annotations

import numpy as np
import pytest

fastapi = pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ultron.speech import local_voice  # noqa: E402
from ultron.speech.voice_profile import VoiceSettings  # noqa: E402


@pytest.fixture
def client():
    from ultron.server.ultron_brain import ultron_router

    app = FastAPI()
    app.include_router(ultron_router)
    return TestClient(app, base_url="http://127.0.0.1:8000")


def test_voice_info_route_lists_only_local_providers(client):
    response = client.get("/v1/ultron/voice/info")

    assert response.status_code == 200
    data = response.json()
    assert [p["id"] for p in data["providers"]] == ["piper", "kokoro"]
    assert "model_dir" in data
    assert "openai" not in response.text.lower()


def test_speak_returns_wav_and_passes_the_profile(client, monkeypatch):
    seen: dict = {}

    def fake_settings(**kwargs):
        seen.update(kwargs)
        return VoiceSettings(
            provider=kwargs.get("provider") or "piper",
            voice=kwargs.get("voice") or "en_GB-alan-medium",
            speed=kwargs.get("speed") or 1.0,
            pitch=0,
            effects=0,
            reverb=0,
        )

    def fake_synthesize(text, settings):
        seen["text"] = text
        seen["settings"] = settings
        return np.zeros(22050, dtype=np.float32), 22050

    monkeypatch.setattr(local_voice, "settings_from_request", fake_settings)
    monkeypatch.setattr(local_voice, "synthesize", fake_synthesize)

    response = client.post(
        "/v1/ultron/speak",
        json={
            "text": "Ultron online.",
            "provider": "piper",
            "voice": "en_GB-alan-medium",
            "speed": 1.1,
            "pitch": -2.0,
            "effects": 0.2,
            "reverb": 0.1,
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["x-voice-provider"] == "piper"
    assert response.headers["x-voice-id"] == "en_GB-alan-medium"
    assert response.headers["x-sample-rate"] == "22050"
    assert response.content.startswith(b"RIFF")
    assert seen["text"] == "Ultron online."
    assert seen["voice"] == "en_GB-alan-medium"
    assert seen["speed"] == 1.1
    assert seen["pitch"] == -2.0


def test_speak_reports_unavailable_voice_with_a_fix(client, monkeypatch):
    def unavailable(text, settings):
        raise local_voice.VoiceUnavailable(
            "No Piper voice model is installed.",
            "Download one with: python -m piper.download_voices ...",
        )

    monkeypatch.setattr(local_voice, "synthesize", unavailable)

    response = client.post("/v1/ultron/speak", json={"text": "Ultron online."})

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "No Piper voice model" in detail
    assert "download_voices" in detail


def test_cloud_tts_provider_is_refused(client):
    response = client.post(
        "/v1/ultron/speak",
        json={"text": "Ultron online.", "provider": "openai_tts"},
    )

    assert response.status_code == 400
    assert "local" in response.json()["detail"]


def test_speak_rejects_empty_and_oversized_text(client):
    assert client.post("/v1/ultron/speak", json={"text": ""}).status_code == 422
    assert (
        client.post("/v1/ultron/speak", json={"text": "a" * 1501}).status_code
        == 422
    )


def test_speak_rejects_out_of_range_profile(client):
    response = client.post(
        "/v1/ultron/speak", json={"text": "Ultron online.", "pitch": 99}
    )
    assert response.status_code == 422


def test_speak_requires_json(client):
    response = client.post(
        "/v1/ultron/speak",
        content="Ultron online.",
        headers={"Content-Type": "text/plain"},
    )
    # Body validation may run before the endpoint's JSON guard; either way the
    # request is refused and never reaches synthesis.
    assert response.status_code in (415, 422)


def test_voice_routes_refuse_a_foreign_host():
    from ultron.server.ultron_brain import ultron_router

    app = FastAPI()
    app.include_router(ultron_router)
    foreign = TestClient(app, base_url="http://rebind.example")

    assert foreign.get("/v1/ultron/voice/info").status_code == 403
