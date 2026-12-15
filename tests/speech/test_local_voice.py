"""Local voice discovery, clear failures, and real offline Piper synthesis."""

from __future__ import annotations

import socket
from pathlib import Path

import numpy as np
import pytest

from ultron.speech import local_voice
from ultron.speech.voice_profile import VoiceSettings

DEFAULT_MODEL = (
    Path.home()
    / ".openjarvis"
    / "models"
    / "piper"
    / "en_GB-northern_english_male-medium.onnx"
)


@pytest.fixture(autouse=True)
def _clean_voice_env(monkeypatch):
    for name in (
        "ULTRON_TTS_PROVIDER",
        "ULTRON_TTS_VOICE",
        "ULTRON_TTS_SPEED",
        "ULTRON_TTS_PITCH",
        "ULTRON_TTS_FX",
        "ULTRON_TTS_REVERB",
    ):
        monkeypatch.delenv(name, raising=False)


def _fake_voice(directory: Path, name: str) -> str:
    (directory / f"{name}.onnx").write_bytes(b"not a real model")
    (directory / f"{name}.onnx.json").write_text("{}", encoding="utf-8")
    return name


def test_voice_info_lists_local_providers_only(monkeypatch, tmp_path):
    _fake_voice(tmp_path, "en_GB-test-medium")
    monkeypatch.setattr(local_voice, "model_dir", lambda: tmp_path)
    monkeypatch.setattr(local_voice, "piper_installed", lambda: True)

    info = local_voice.voice_info()

    ids = [provider["id"] for provider in info["providers"]]
    assert ids == ["piper", "kokoro"]
    assert "openai" not in str(info).lower()
    assert "edge" not in str(info).lower()
    piper = info["providers"][0]
    assert piper["available"] is True
    assert piper["voices"] == ["en_GB-test-medium"]


def test_missing_piper_model_reports_a_download_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(local_voice, "model_dir", lambda: tmp_path)
    monkeypatch.setattr(local_voice, "piper_installed", lambda: True)

    with pytest.raises(local_voice.VoiceUnavailable) as caught:
        local_voice.synthesize("Ultron online.", VoiceSettings())

    text = str(caught.value)
    assert "No Piper voice model" in text
    assert "piper.download_voices" in text


def test_installed_voice_must_be_known(monkeypatch, tmp_path):
    _fake_voice(tmp_path, "en_GB-test-medium")
    monkeypatch.setattr(local_voice, "model_dir", lambda: tmp_path)
    monkeypatch.setattr(local_voice, "piper_installed", lambda: True)

    with pytest.raises(local_voice.VoiceUnavailable) as caught:
        local_voice.synthesize(
            "Ultron online.", VoiceSettings(voice="../../escape")
        )

    assert "not installed" in str(caught.value)
    assert "en_GB-test-medium" in str(caught.value)


def test_provider_must_be_local():
    with pytest.raises(ValueError, match="local"):
        local_voice.settings_from_request(provider="openai_tts")


def test_corrupt_onnx_assets_fail_locally_with_repair_command(monkeypatch, tmp_path):
    from ultron.speech import kokoro_assets

    monkeypatch.setattr(kokoro_assets, "model_dir", lambda: tmp_path)
    (tmp_path / kokoro_assets.MODEL).write_bytes(b"truncated model")
    with pytest.raises(local_voice.VoiceUnavailable, match="kokoro_assets"):
        local_voice.synthesize(
            "Hello.", VoiceSettings(provider="kokoro", voice="am_michael")
        )


@pytest.mark.parametrize(
    ("voice", "locale"), [("am_michael", "en-us"), ("bm_george", "en-gb")]
)
def test_onnx_voice_locale_speed_and_wav_contract(monkeypatch, tmp_path, voice, locale):
    from ultron.speech import kokoro_assets, kokoro_tts

    class Engine:
        voices = {voice}

        def create(self, text, **kwargs):
            assert text == "Ready."
            assert kwargs == {"voice": voice, "lang": locale, "speed": 1.1}
            return np.zeros(2400, dtype=np.float32), 24000

    monkeypatch.setattr(kokoro_assets, "model_dir", lambda: tmp_path)
    monkeypatch.setattr(kokoro_assets, "ready", lambda: True)
    monkeypatch.setattr(kokoro_tts, "_onnx_engine", lambda directory: Engine())
    backend = kokoro_tts.KokoroTTSBackend()
    result = backend.synthesize("Ready.", voice_id=voice, speed=1.1)
    assert result.audio.startswith(b"RIFF")
    assert result.sample_rate == 24000
    assert result.duration_seconds == 0.1
    with pytest.raises(ValueError, match="Unknown English Kokoro voice"):
        backend.synthesize("Ready.", voice_id="am_missing")


def test_request_merges_onto_environment_defaults(monkeypatch, tmp_path):
    _fake_voice(tmp_path, "en_GB-test-medium")
    monkeypatch.setattr(local_voice, "model_dir", lambda: tmp_path)
    monkeypatch.setenv("ULTRON_TTS_SPEED", "1.2")
    monkeypatch.setenv("ULTRON_TTS_PITCH", "-2.5")

    settings = local_voice.settings_from_request(voice="en_GB-test-medium")

    assert settings.provider == "piper"
    assert settings.speed == 1.2
    assert settings.pitch == -2.5
    assert settings.voice == "en_GB-test-medium"


def test_pitch_is_offset_by_synthesis_speed(monkeypatch, tmp_path):
    """A deeper voice must keep the requested pace; no real model is needed."""
    name = _fake_voice(tmp_path, "en_GB-test-medium")
    monkeypatch.setattr(local_voice, "model_dir", lambda: tmp_path)
    monkeypatch.setattr(local_voice, "piper_installed", lambda: True)
    seen: dict = {}

    class FakeConfig:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            self.length_scale = kwargs.get("length_scale", 1.0)

    class FakeVoice:
        def synthesize(self, text, config):
            chunk = type("Chunk", (), {})()
            chunk.sample_rate = 22050
            samples = int(22050 * config.length_scale)
            chunk.audio_int16_bytes = np.zeros(samples, dtype=np.int16).tobytes()
            yield chunk

    engine = local_voice.LocalVoiceEngine()
    engine._piper[name] = (FakeVoice(), FakeConfig)
    audio, sr = engine.synthesize(
        "Ultron online.",
        VoiceSettings(
            provider="piper",
            voice=name,
            speed=1.0,
            pitch=-1.5,
            effects=0,
            reverb=0,
        ),
    )

    assert sr == 22050
    assert seen["length_scale"] == pytest.approx(2 ** (-1.5 / 12), rel=1e-3)
    # Resampling restores the duration that the faster synthesis shortened.
    assert len(audio) == pytest.approx(22050, rel=0.01)


@pytest.mark.skipif(
    not DEFAULT_MODEL.is_file(), reason="Piper voice model is not installed here"
)
def test_real_piper_synthesis_is_offline(monkeypatch):
    pytest.importorskip("piper_tts")

    def blocked(*_args, **_kwargs):
        raise AssertionError("voice synthesis attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)

    audio, sr = local_voice.synthesize(
        "I am Ultron. All systems are online.", VoiceSettings()
    )

    assert sr == 22050
    assert len(audio) > sr * 0.5
    assert np.isfinite(audio).all()
    assert float(np.max(np.abs(audio))) <= 0.9001
