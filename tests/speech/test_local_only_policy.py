"""Local voice is the default; cloud needs an explicit opt-in.

These tests cover the shared resolver, the Piper registry backend and the
legacy Edge path.  They also prove that an explicitly selected cloud backend
fails before any provider request is made.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from ultron.core.config import SpeechConfig
from ultron.speech._tts_discovery import (
    TTS_BACKEND_ORDER,
    get_tts_backend,
    voice_preferences,
)
from ultron.speech.cloud_policy import (
    CLOUD_BACKENDS,
    ENV_VAR,
    CloudTTSDisabled,
)


class _FakeBackend:
    def __init__(self, backend_id: str, healthy: bool) -> None:
        self.backend_id = backend_id
        self._healthy = healthy

    def health(self) -> bool:
        checked.append(self.backend_id)
        return self._healthy


checked: list[str] = []


def _fake_registry(monkeypatch, healthy: set[str]) -> None:
    import ultron.speech  # noqa: F401
    from ultron.core.registry import TTSRegistry

    checked.clear()
    monkeypatch.setattr(TTSRegistry, "contains", lambda key: True)
    monkeypatch.setattr(
        TTSRegistry,
        "get",
        lambda key: (lambda key=key: _FakeBackend(key, key in healthy)),
    )


def test_speech_config_default_is_local_piper():
    config = SpeechConfig()

    assert config.tts_backend == "piper"
    assert config.voice_id == ""
    assert TTS_BACKEND_ORDER[0] == "piper"
    assert voice_preferences(SimpleNamespace(speech=config)) == ("piper", "", 1.0)


def test_default_resolution_selects_piper_first(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    _fake_registry(monkeypatch, {"piper", "kokoro", "openai_tts"})

    backend = get_tts_backend("")

    assert backend is not None
    assert backend.backend_id == "piper"
    assert checked == ["piper"]


def test_cloud_fallback_is_skipped_without_opt_in(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    _fake_registry(monkeypatch, {"openai_tts", "cartesia", "elevenlabs"})

    assert get_tts_backend("") is None
    assert checked == ["piper", "kokoro"]
    assert not CLOUD_BACKENDS.intersection(checked)


@pytest.mark.parametrize("backend", ["openai_tts", "cartesia", "elevenlabs", "openai"])
def test_explicit_cloud_without_opt_in_raises(monkeypatch, backend):
    monkeypatch.delenv(ENV_VAR, raising=False)
    _fake_registry(monkeypatch, {"openai_tts", "cartesia", "elevenlabs"})

    with pytest.raises(CloudTTSDisabled, match=ENV_VAR):
        get_tts_backend(backend)
    assert checked == []


def test_cloud_with_opt_in_is_selected_and_reported(monkeypatch, caplog):
    from ultron.speech import cloud_policy

    monkeypatch.setenv(ENV_VAR, "1")
    monkeypatch.setattr(cloud_policy, "_warned", set())
    _fake_registry(monkeypatch, {"openai_tts"})

    backend = get_tts_backend("openai_tts")

    assert backend is not None
    assert backend.backend_id == "openai_tts"
    assert checked == ["openai_tts"]
    assert "Cloud TTS enabled" in caplog.text


@pytest.mark.parametrize(
    "factory",
    [
        lambda: __import__(
            "ultron.speech.openai_tts", fromlist=["OpenAITTSBackend"]
        ).OpenAITTSBackend(api_key="fake"),
        lambda: __import__(
            "ultron.speech.cartesia_tts", fromlist=["CartesiaTTSBackend"]
        ).CartesiaTTSBackend(api_key="fake"),
        lambda: __import__(
            "ultron.speech.elevenlabs_tts", fromlist=["ElevenLabsTTSBackend"]
        ).ElevenLabsTTSBackend(api_key="fake"),
    ],
)
def test_cloud_backends_refuse_before_network(monkeypatch, factory):
    monkeypatch.delenv(ENV_VAR, raising=False)
    import ultron.speech  # noqa: F401

    backend = factory()
    with pytest.raises(CloudTTSDisabled, match=ENV_VAR):
        backend.synthesize("This must not leave the machine.")


def test_legacy_edge_voice_is_gated(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    from ultron import ultron_voice

    with pytest.raises(CloudTTSDisabled, match=ENV_VAR):
        ultron_voice.synth("This must not leave the machine.")


def test_piper_backend_uses_local_engine(monkeypatch):
    from ultron.speech import local_voice
    from ultron.speech.piper_tts import PiperTTSBackend

    monkeypatch.setattr(local_voice, "piper_installed", lambda: True)
    monkeypatch.setattr(
        local_voice,
        "piper_voices",
        lambda: ["en_GB-northern_english_male-medium", "en_GB-alan-medium"],
    )
    monkeypatch.setattr(
        local_voice, "default_piper_voice", lambda: "en_GB-alan-medium"
    )
    monkeypatch.setattr(
        local_voice,
        "synthesize",
        lambda text, settings: (np.zeros(22050, dtype=np.float32), 22050),
    )

    backend = PiperTTSBackend()
    result = backend.synthesize("A local sentence.", output_format="wav")

    assert backend.health() is True
    assert result.format == "wav"
    assert result.sample_rate == 22050
    assert result.voice_id == "en_GB-alan-medium"
    assert result.audio.startswith(b"RIFF")
    assert result.metadata["local"] is True
    assert result.duration_seconds == pytest.approx(1.0)


def test_piper_backend_reports_missing_voice(monkeypatch):
    from ultron.speech import local_voice
    from ultron.speech.piper_tts import PiperTTSBackend

    monkeypatch.setattr(local_voice, "piper_installed", lambda: True)
    monkeypatch.setattr(local_voice, "piper_voices", lambda: [])

    backend = PiperTTSBackend()
    assert backend.health() is False
    with pytest.raises(local_voice.VoiceUnavailable, match="No Piper voice"):
        backend.synthesize("Hello")


def test_tool_cloud_without_opt_in_returns_a_clear_failure(monkeypatch, tmp_path):
    monkeypatch.delenv(ENV_VAR, raising=False)
    import ultron.speech  # noqa: F401
    from ultron.core.registry import TTSRegistry
    from ultron.speech.openai_tts import OpenAITTSBackend
    from ultron.tools.text_to_speech import TextToSpeechTool

    if not TTSRegistry.contains("openai_tts"):
        TTSRegistry.register_value("openai_tts", OpenAITTSBackend)

    result = TextToSpeechTool().execute(
        text="Do not send this.",
        backend="openai_tts",
        output_dir=str(tmp_path),
    )

    assert result.success is False
    assert ENV_VAR in result.content
