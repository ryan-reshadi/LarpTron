"""Local-first voice synthesis for the Ultron HUD.

Piper is the primary backend: one small ONNX model per voice, CPU only, no API
key, and no network request during synthesis.  Kokoro is supported when it is
already installed and its model is cached.  There is deliberately no cloud
provider here and no silent fallback: an unavailable voice raises
``VoiceUnavailable`` with a reason and an install hint.

Model files live in ``~/.openjarvis/models/piper`` unless
``ULTRON_TTS_MODEL_DIR`` says otherwise.  Download them explicitly with
``python -m piper.download_voices <voice> --download-dir <dir>``; normal
synthesis never downloads anything.
"""

from __future__ import annotations

import importlib.util
import io
import os
import threading
import wave
from pathlib import Path
from typing import Any

import numpy as np

from ultron.speech import kokoro_assets
from ultron.speech.voice_profile import (
    LOCAL_PROVIDERS,
    PROVIDER_LABELS,
    VoiceSettings,
    apply_voice_profile,
)

DEFAULT_PROVIDER = "piper"
DEFAULT_PIPER_VOICE = "en_GB-northern_english_male-medium"
DEFAULT_KOKORO_VOICE = "bm_george"
DEFAULT_SPEED = 1.0
DEFAULT_PITCH = -1.5
DEFAULT_EFFECTS = 0.35
DEFAULT_REVERB = 0.12
MAX_TEXT = 1500


class VoiceUnavailable(RuntimeError):
    """The requested local voice cannot synthesize, with a user-facing fix."""

    def __init__(self, reason: str, hint: str = "") -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason} {hint}".strip())


def model_dir() -> Path:
    """Folder that holds Piper ``.onnx`` files and their ``.onnx.json`` configs."""
    override = os.environ.get("ULTRON_TTS_MODEL_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".openjarvis" / "models" / "piper"


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def piper_installed() -> bool:
    return _module_available("piper_tts") or _module_available("piper")


def piper_voices(directory: Path | None = None) -> list[str]:
    """Installed Piper voices, sorted.  A voice needs both ONNX and JSON files."""
    root = directory or model_dir()
    try:
        models = sorted(root.glob("*.onnx"))
    except OSError:
        return []
    return [
        path.stem
        for path in models
        if path.with_suffix(path.suffix + ".json").is_file()
    ]


def _piper_status() -> tuple[bool, str, str]:
    if not piper_installed():
        return (
            False,
            "Piper is not installed.",
            "Install it with: uv sync --extra voice-piper",
        )
    voices = piper_voices()
    if not voices:
        return (
            False,
            f"No Piper voice model is installed in {model_dir()}.",
            "Download one with: .venv/Scripts/python.exe -m piper.download_voices "
            f"{DEFAULT_PIPER_VOICE} --download-dir {model_dir()}",
        )
    return True, "", ""


def _kokoro_cache_dir() -> Path:
    home = Path.home()
    candidates = []
    hf_home = os.environ.get("HF_HOME", "").strip()
    if hf_home:
        candidates.append(Path(hf_home) / "hub")
    candidates.append(home / ".cache" / "huggingface" / "hub")
    candidates.append(home / "AppData" / "Local" / "huggingface" / "hub")
    for hub in candidates:
        model = hub / "models--hexgrad--Kokoro-82M"
        if model.is_dir():
            return model
    return candidates[0] / "models--hexgrad--Kokoro-82M"


def _kokoro_status() -> tuple[bool, str, str]:
    if kokoro_assets.model_dir().is_dir():
        if not kokoro_assets.ready():
            return False, "Missing or corrupt Kokoro ONNX assets.", kokoro_assets.HINT
        if not _module_available("kokoro_onnx"):
            return False, "Kokoro ONNX runtime is missing.", kokoro_assets.HINT
        return True, "", ""
    if not _module_available("kokoro"):
        return (
            False,
            "Kokoro is not installed.",
            kokoro_assets.HINT,
        )
    if not _kokoro_cache_dir().is_dir():
        return (
            False,
            "The Kokoro 82M model is not downloaded.",
            "Kokoro downloads its model on first use, which needs a network "
            "connection. Use Piper for a fully offline install.",
        )
    return True, "", ""


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _default_voice(provider: str) -> str:
    if provider == "kokoro":
        return DEFAULT_KOKORO_VOICE
    voices = piper_voices()
    return DEFAULT_PIPER_VOICE if DEFAULT_PIPER_VOICE in voices else (
        voices[0] if voices else DEFAULT_PIPER_VOICE
    )


def default_piper_voice() -> str:
    """Return an installed Piper voice, or the preferred name if none exist."""
    return _default_voice("piper")


def default_settings() -> VoiceSettings:
    """Defaults from the environment, with the provider's installed voice."""
    provider = (os.environ.get("ULTRON_TTS_PROVIDER", DEFAULT_PROVIDER)).strip().lower()
    if provider not in LOCAL_PROVIDERS:
        provider = DEFAULT_PROVIDER
    voice = os.environ.get("ULTRON_TTS_VOICE", "").strip()
    if not voice:
        voice = _default_voice(provider)
    return VoiceSettings(
        provider=provider,
        voice=voice,
        speed=_float_env("ULTRON_TTS_SPEED", DEFAULT_SPEED),
        pitch=_float_env("ULTRON_TTS_PITCH", DEFAULT_PITCH),
        effects=_float_env("ULTRON_TTS_FX", DEFAULT_EFFECTS),
        reverb=_float_env("ULTRON_TTS_REVERB", DEFAULT_REVERB),
    ).normalized()


def settings_from_request(
    *,
    provider: str | None = None,
    voice: str | None = None,
    speed: float | None = None,
    pitch: float | None = None,
    effects: float | None = None,
    reverb: float | None = None,
) -> VoiceSettings:
    """Merge a request onto the defaults.  Non-local providers are refused."""
    base = default_settings()
    choice = (provider or base.provider).strip().lower()
    if choice not in LOCAL_PROVIDERS:
        raise ValueError(
            "Voice provider must be local: " + " or ".join(LOCAL_PROVIDERS)
        )
    if not voice:
        voice = base.voice if choice == base.provider else _default_voice(choice)
    return VoiceSettings(
        provider=choice,
        voice=voice,
        speed=base.speed if speed is None else speed,
        pitch=base.pitch if pitch is None else pitch,
        effects=base.effects if effects is None else effects,
        reverb=base.reverb if reverb is None else reverb,
    ).normalized()


def voice_info() -> dict[str, Any]:
    """Describe local providers only.  Never probes or names a cloud service."""
    piper_ok, piper_reason, piper_hint = _piper_status()
    kokoro_ok, kokoro_reason, kokoro_hint = _kokoro_status()
    piper_list = piper_voices()
    try:
        from ultron.speech.kokoro_tts import KokoroTTSBackend

        kokoro_list = KokoroTTSBackend().available_voices()
    except Exception:  # pragma: no cover - optional dependency
        kokoro_list = [DEFAULT_KOKORO_VOICE]
    profile = default_settings()
    piper_default = profile.voice if profile.provider == "piper" else ""
    if not piper_default:
        piper_default = DEFAULT_PIPER_VOICE if DEFAULT_PIPER_VOICE in piper_list else (
            piper_list[0] if piper_list else DEFAULT_PIPER_VOICE
        )
    return {
        "default": {
            "provider": profile.provider,
            "voice": profile.voice,
            "speed": profile.speed,
            "pitch": profile.pitch,
            "effects": profile.effects,
            "reverb": profile.reverb,
        },
        "model_dir": str(model_dir()),
        "providers": [
            {
                "id": "piper",
                "label": PROVIDER_LABELS["piper"],
                "available": piper_ok,
                "reason": piper_reason,
                "hint": piper_hint,
                "voices": piper_list,
                "default_voice": piper_default,
            },
            {
                "id": "kokoro",
                "label": PROVIDER_LABELS["kokoro"],
                "available": kokoro_ok,
                "reason": kokoro_reason,
                "hint": kokoro_hint,
                "voices": kokoro_list,
                "default_voice": DEFAULT_KOKORO_VOICE,
            },
        ],
    }


def _decode_wav(data: bytes) -> tuple[np.ndarray, int]:
    with wave.open(io.BytesIO(data), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    if width != 2:
        raise VoiceUnavailable(
            "The voice returned audio that is not 16-bit PCM.",
            "Use a Piper voice; Kokoro must write WAV PCM16.",
        )
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return samples.astype(np.float32), rate


class LocalVoiceEngine:
    """Loads local models lazily and shapes their audio with the Ultron profile."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._piper: dict[str, Any] = {}
        self._kokoro: Any | None = None

    def _piper_voice(self, voice: str) -> tuple[Any, Any]:
        directory = model_dir()
        available = piper_voices(directory)
        if voice not in available:
            raise VoiceUnavailable(
                f"Piper voice {voice!r} is not installed.",
                "Installed: " + (", ".join(available) or "none")
                + f". Download with: python -m piper.download_voices {voice} "
                f"--download-dir {directory}",
            )
        if voice in self._piper:
            return self._piper[voice]
        try:
            from piper_tts import PiperVoice, SynthesisConfig
        except ImportError:
            from piper import PiperVoice, SynthesisConfig  # type: ignore[no-redef]
        model = directory / f"{voice}.onnx"
        try:
            loaded = PiperVoice.load(model)
        except Exception as exc:
            raise VoiceUnavailable(
                f"Piper could not load {voice!r}: {exc}",
                "Re-download the voice model, or choose another installed voice.",
            ) from exc
        self._piper[voice] = (loaded, SynthesisConfig)
        return self._piper[voice]

    def _kokoro_backend(self) -> Any:
        try:
            from ultron.speech.kokoro_tts import KokoroTTSBackend
        except ImportError as exc:
            raise VoiceUnavailable(
                "Kokoro is not installed.",
                "Install it with: uv sync --extra voice",
            ) from exc
        if self._kokoro is None:
            self._kokoro = KokoroTTSBackend()
        return self._kokoro

    def synthesize(
        self, text: str, settings: VoiceSettings | None = None
    ) -> tuple[np.ndarray, int]:
        """Synthesize locally and return (float32 mono samples, sample rate)."""
        payload = (text or "").strip()
        if not payload:
            raise ValueError("Missing 'text'")
        if len(payload) > MAX_TEXT:
            raise ValueError(f"Text exceeds {MAX_TEXT} characters")
        chosen = (settings or default_settings()).normalized()
        ratio = chosen.pitch_ratio

        with self._lock:
            if chosen.provider == "piper":
                ok, reason, hint = _piper_status()
                if not ok:
                    raise VoiceUnavailable(reason, hint)
                voice, config_type = self._piper_voice(chosen.voice)
                # Synthesize faster by the pitch ratio; the resample below
                # restores the requested pace, so pitch drops but tempo does not.
                length_scale = min(2.5, max(0.4, ratio / chosen.speed))
                chunks = list(
                    voice.synthesize(
                        payload,
                        config_type(
                            length_scale=length_scale,
                            normalize_audio=True,
                            volume=1.0,
                            sentence_silence=0.0,
                        ),
                    )
                )
                if not chunks:
                    raise VoiceUnavailable(
                        "Piper returned no audio for this text.",
                        "Try a short sentence of plain words.",
                    )
                sr = int(chunks[0].sample_rate)
                audio = np.concatenate(
                    [
                        np.frombuffer(chunk.audio_int16_bytes, dtype=np.int16)
                        for chunk in chunks
                    ]
                ).astype(np.float32) / 32768.0
            elif chosen.provider == "kokoro":
                ok, reason, hint = _kokoro_status()
                if not ok:
                    raise VoiceUnavailable(reason, hint)
                backend = self._kokoro_backend()
                result = backend.synthesize(
                    payload,
                    voice_id=chosen.voice or DEFAULT_KOKORO_VOICE,
                    speed=chosen.speed / ratio,
                    output_format="wav",
                )
                audio, sr = _decode_wav(result.audio)
            else:  # normalized() already rejects this, kept as a hard boundary
                raise ValueError("Only local voice providers are supported")

        shaped = apply_voice_profile(audio, sr, chosen)
        return shaped, sr


_ENGINE = LocalVoiceEngine()


def synthesize(
    text: str, settings: VoiceSettings | None = None
) -> tuple[np.ndarray, int]:
    return _ENGINE.synthesize(text, settings)


__all__ = [
    "DEFAULT_EFFECTS",
    "DEFAULT_KOKORO_VOICE",
    "DEFAULT_PIPER_VOICE",
    "DEFAULT_PITCH",
    "DEFAULT_PROVIDER",
    "DEFAULT_REVERB",
    "DEFAULT_SPEED",
    "LocalVoiceEngine",
    "MAX_TEXT",
    "VoiceUnavailable",
    "default_piper_voice",
    "default_settings",
    "model_dir",
    "piper_installed",
    "piper_voices",
    "settings_from_request",
    "synthesize",
    "voice_info",
]
