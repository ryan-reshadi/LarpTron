"""The local voice profile must be configurable, clean and fully reversible."""

from __future__ import annotations

import io
import wave

import numpy as np
import pytest

from ultron.speech.voice_profile import (
    VoiceSettings,
    apply_voice_profile,
    pitch_shift,
    wav_bytes,
)

SR = 22050


def _tone(hz: float = 220.0, seconds: float = 1.0, sr: int = SR) -> np.ndarray:
    t = np.arange(int(sr * seconds), dtype=np.float32) / sr
    return (0.4 * np.sin(2 * np.pi * hz * t)).astype(np.float32)


def _peak_hz(audio: np.ndarray, sr: int = SR) -> float:
    spectrum = np.abs(np.fft.rfft(audio))
    return float(np.fft.rfftfreq(len(audio), 1.0 / sr)[np.argmax(spectrum)])


def test_defaults_are_local_and_ultron_shaped():
    profile = VoiceSettings().normalized()
    assert profile.provider == "piper"
    assert profile.pitch < 0
    assert 0 < profile.effects < 1
    assert profile.speed == 1.0


def test_non_local_provider_is_rejected():
    with pytest.raises(ValueError, match="local"):
        VoiceSettings(provider="openai_tts").normalized()
    with pytest.raises(ValueError, match="local"):
        VoiceSettings(provider="elevenlabs").normalized()


def test_ranges_are_clamped():
    profile = VoiceSettings(
        speed=99, pitch=-99, effects=9, reverb=-7
    ).normalized()
    assert profile.speed == 1.8
    assert profile.pitch == -6.0
    assert profile.effects == 1.0
    assert profile.reverb == 0.0


def test_zero_profile_is_exactly_the_dry_signal():
    audio = _tone()
    dry = VoiceSettings(pitch=0, effects=0, reverb=0)
    assert np.array_equal(apply_voice_profile(audio, SR, dry), audio)


def test_profile_changes_the_signal_but_stays_clean():
    audio = _tone()
    profile = VoiceSettings(pitch=0, effects=0.6, reverb=0.2)
    shaped = apply_voice_profile(audio, SR, profile)
    assert shaped.shape == audio.shape
    assert not np.allclose(shaped, audio)
    assert np.isfinite(shaped).all()
    assert float(np.max(np.abs(shaped))) <= 0.9001


def test_pitch_shift_lowers_the_measured_frequency():
    audio = _tone(440.0)
    shifted = pitch_shift(audio, -12.0)
    assert len(shifted) == pytest.approx(len(audio) * 2, rel=0.01)
    assert _peak_hz(shifted) == pytest.approx(220.0, abs=4.0)


def test_raised_pitch_is_shorter_and_higher():
    audio = _tone(220.0)
    shifted = pitch_shift(audio, 12.0)
    assert len(shifted) == pytest.approx(len(audio) / 2, rel=0.01)
    assert _peak_hz(shifted) == pytest.approx(440.0, abs=8.0)


def test_peak_is_limited_after_heavy_effects():
    loud = np.clip(_tone() * 4.0, -1.0, 1.0)
    shaped = apply_voice_profile(
        loud, SR, VoiceSettings(pitch=-2, effects=1.0, reverb=0.6)
    )
    assert np.isfinite(shaped).all()
    assert float(np.max(np.abs(shaped))) <= 0.9001


def test_empty_and_tiny_inputs_do_not_crash():
    assert apply_voice_profile(np.zeros(0), SR, VoiceSettings()).shape == (0,)
    tiny = apply_voice_profile(np.zeros(3), SR, VoiceSettings())
    assert tiny.shape == (3,)


def test_wav_bytes_are_mono_pcm16():
    audio = _tone(seconds=0.25)
    data = wav_bytes(audio, SR)
    with wave.open(io.BytesIO(data), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getframerate() == SR
        assert handle.getnframes() == pytest.approx(len(audio), abs=1)
