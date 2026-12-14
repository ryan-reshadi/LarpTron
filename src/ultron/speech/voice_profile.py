"""Configurable local voice profile: settings plus a small numpy DSP chain.

The synthesizer (Piper or Kokoro) runs locally.  This module only shapes the
samples afterwards: pitch, pace compensation, saturation, a metallic resonance,
and a short restrained reverb.  Set every control to zero to get the dry voice
back unchanged.  No network, no model, no cloud.
"""

from __future__ import annotations

import io
import math
import wave
from dataclasses import dataclass

import numpy as np

# Server-side providers are local only by design.  The HUD adds the browser
# (operating-system) voice as a separate client-side option.
LOCAL_PROVIDERS = ("piper", "kokoro")

PROVIDER_LABELS = {
    "piper": "Piper (local neural)",
    "kokoro": "Kokoro (local neural)",
}


@dataclass(frozen=True, slots=True)
class VoiceSettings:
    """One synthesis request.  Bounds are enforced by :meth:`normalized`."""

    provider: str = "piper"
    voice: str = "en_GB-northern_english_male-medium"
    speed: float = 1.0
    pitch: float = -1.5  # semitones; negative is deeper
    effects: float = 0.35  # 0 = dry, 1 = heavy
    reverb: float = 0.12  # 0 = dry, 1 = very wet

    def normalized(self) -> "VoiceSettings":
        """Return a clamped copy, rejecting non-local providers."""
        provider = (self.provider or "piper").strip().lower()
        if provider not in LOCAL_PROVIDERS:
            raise ValueError(
                "Voice provider must be local: " + " or ".join(LOCAL_PROVIDERS)
            )

        def number(value: float, low: float, high: float, default: float) -> float:
            try:
                value = float(value)
            except (TypeError, ValueError):
                return default
            if not math.isfinite(value):
                return default
            return max(low, min(high, value))

        return VoiceSettings(
            provider=provider,
            voice=(self.voice or "").strip()[:128],
            speed=number(self.speed, 0.6, 1.8, 1.0),
            pitch=number(self.pitch, -6.0, 6.0, 0.0),
            effects=number(self.effects, 0.0, 1.0, 0.0),
            reverb=number(self.reverb, 0.0, 1.0, 0.0),
        )

    @property
    def alters_audio(self) -> bool:
        return (
            abs(self.pitch) > 0.001
            or self.effects > 0.001
            or self.reverb > 0.001
        )

    @property
    def pitch_ratio(self) -> float:
        """Playback-pitch multiplier for the requested semitones."""
        return 2.0 ** (self.pitch / 12.0)


def _mono(audio: np.ndarray | bytes | list[float]) -> np.ndarray:
    x = np.asarray(audio, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
    return np.ascontiguousarray(x, dtype=np.float32)


def _lowpass(x: np.ndarray, sr: int, cutoff: float) -> np.ndarray:
    """Zero-phase FFT low-pass with a raised-cosine edge (no scipy needed)."""
    if len(x) < 8 or cutoff <= 0 or cutoff >= sr / 2:
        return x
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(len(x), 1.0 / sr)
    lo = cutoff * 0.8
    response = np.ones_like(freqs)
    band = (freqs >= lo) & (freqs <= cutoff)
    if cutoff > lo:
        response[band] = 0.5 * (
            1.0 + np.cos(np.pi * (freqs[band] - lo) / (cutoff - lo))
        )
    response[freqs > cutoff] = 0.0
    return np.fft.irfft(spec * response, n=len(x)).astype(np.float32)


def _delay(x: np.ndarray, samples: int, gain: float = 1.0) -> np.ndarray:
    if samples <= 0 or samples >= len(x):
        return np.zeros_like(x)
    out = np.zeros_like(x)
    out[samples:] = x[:-samples] * gain
    return out


def _resample(x: np.ndarray, length: int) -> np.ndarray:
    if length <= 0:
        return np.zeros(0, dtype=np.float32)
    if length == len(x):
        return x.copy()
    positions = np.linspace(0.0, len(x) - 1.0, length, dtype=np.float64)
    return np.interp(positions, np.arange(len(x), dtype=np.float64), x).astype(
        np.float32
    )


def pitch_shift(x: np.ndarray, semitones: float) -> np.ndarray:
    """Shift pitch by resampling.  Duration changes; the synthesizer compensates.

    Piper and Kokoro have no native pitch control.  Synthesizing slightly faster
    by ``pitch_ratio`` and stretching the samples back gives a deeper voice at
    the requested pace without a phase vocoder, so consonants stay crisp.
    """
    ratio = 2.0 ** (semitones / 12.0)
    if abs(ratio - 1.0) < 1e-4:
        return x.copy()
    target = int(round(len(x) / ratio))
    return _resample(x, target)


def _reverb(x: np.ndarray, sr: int, amount: float) -> np.ndarray:
    """Three short taps, low-passed: a small metal room, not a cathedral."""
    taps = ((0.037, 0.55), (0.053, 0.34), (0.071, 0.20))
    wet = np.zeros_like(x)
    for seconds, gain in taps:
        wet += _delay(x, int(sr * seconds), gain)
    wet = _lowpass(wet, sr, 3200)
    return x + 0.55 * amount * wet


def apply_voice_profile(
    audio: np.ndarray | bytes | list[float],
    sr: int,
    settings: VoiceSettings,
) -> np.ndarray:
    """Apply the configured Ultron profile.  Zero settings return dry audio."""
    x = _mono(audio)
    if len(x) == 0 or not settings.alters_audio:
        return x

    y = x.astype(np.float32, copy=True)
    k = settings.effects

    if k > 0:
        # Remove rumble, then add a little chest and a hollow metal ring.
        y = y - _lowpass(y, sr, 55)
        y = y + (0.20 * k) * _lowpass(y, sr, 420)
        y = y + (0.18 * k) * _delay(y, int(sr * 0.0085))
        layered = _lowpass(_delay(y, int(sr * 0.021)), sr, 900)
        y = y + (0.14 * k) * layered
        # Mild saturation: harmonics without turning speech into noise.
        drive = 1.0 + 3.5 * k
        saturated = np.tanh(drive * y) / math.tanh(drive)
        y = (1.0 - 0.30 * k) * y + (0.30 * k) * saturated
        # Tame the top end so the added harmonics stay intelligible.
        y = _lowpass(y, sr, 7600)

    if settings.reverb > 0:
        y = _reverb(y, sr, settings.reverb)

    if abs(settings.pitch) > 0.001:
        if settings.pitch_ratio > 1.0:
            y = _lowpass(y, sr, 0.45 * sr / settings.pitch_ratio)
        y = pitch_shift(y, settings.pitch)

    y = y - float(np.mean(y))
    peak = float(np.max(np.abs(y))) if len(y) else 0.0
    if peak > 0.89:
        y *= 0.89 / peak
    # Avoid a click at the start/end of every sentence.
    edge = min(len(y), max(1, int(sr * 0.005)))
    if edge > 1:
        ramp = np.linspace(0.0, 1.0, edge, dtype=np.float32)
        y[:edge] *= ramp
        y[-edge:] *= ramp[::-1]
    return np.ascontiguousarray(y, dtype=np.float32)


def wav_bytes(audio: np.ndarray, sr: int) -> bytes:
    """Write mono 16-bit PCM WAV bytes with the standard library."""
    pcm = np.clip(_mono(audio), -1.0, 1.0)
    pcm = np.round(pcm * 32767.0).astype(np.int16)
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(int(sr))
        handle.writeframes(pcm.tobytes())
    return out.getvalue()


__all__ = [
    "LOCAL_PROVIDERS",
    "PROVIDER_LABELS",
    "VoiceSettings",
    "apply_voice_profile",
    "pitch_shift",
    "wav_bytes",
]
