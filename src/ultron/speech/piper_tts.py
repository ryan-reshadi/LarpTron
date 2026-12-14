"""Piper backend for the shared TTS registry.

This adapter makes the same local Piper engine used by the HUD available to
chat read-aloud, the CLI voice chat and the text-to-speech tool.  It is a thin
wrapper: ``local_voice`` owns model discovery, caching and WAV conversion.

Chat and CLI use the clean Piper voice (pitch and effects at zero).  The HUD
keeps its separate Ultron-shaped profile.
"""

from __future__ import annotations

import re
from typing import List

from ultron.core.registry import TTSRegistry
from ultron.speech.tts import TTSBackend, TTSResult

DEFAULT_VOICE = "en_GB-northern_english_male-medium"

# SpeechConfig.voice_id used to default to a Kokoro ID.  A saved settings file
# can still contain one; a Kokoro ID is not a Piper model, so treat it as
# "use the installed Piper default" instead of trying to load a missing file.
_KOKORO_VOICE_RE = re.compile(r"^[a-z][fm]_[a-z]+$")


@TTSRegistry.register("piper")
class PiperTTSBackend(TTSBackend):
    """Local neural speech through Piper.  No key and no network."""

    backend_id = "piper"

    def __init__(self) -> None:
        self._last_error = ""

    def last_error(self) -> str:
        """Human-readable reason for the last failed health check."""
        return self._last_error

    @staticmethod
    def _local():
        # Imported lazily so importing the speech package never pulls numpy.
        from ultron.speech import local_voice

        return local_voice

    def health(self) -> bool:
        try:
            local_voice = self._local()
            if not local_voice.piper_installed():
                self._last_error = (
                    "Piper is not installed. Install it with: "
                    "uv sync --extra voice-piper"
                )
                return False
            voices = local_voice.piper_voices()
            if not voices:
                self._last_error = (
                    f"No Piper voice is installed in {local_voice.model_dir()}. "
                    "Download one with: python -m piper.download_voices "
                    f"{DEFAULT_VOICE} --download-dir {local_voice.model_dir()}"
                )
                return False
            self._last_error = ""
            return True
        except Exception as exc:  # keep discovery from crashing on a bad install
            self._last_error = f"Piper health check failed: {exc}"
            return False

    def available_voices(self) -> List[str]:
        try:
            return self._local().piper_voices()
        except Exception:
            return []

    def synthesize(
        self,
        text: str,
        *,
        voice_id: str = "",
        speed: float = 1.0,
        output_format: str = "mp3",
    ) -> TTSResult:
        """Synthesize locally and return a WAV result.

        Piper has no MP3 encoder, so ``format`` is always ``wav``.  Callers
        that honour ``TTSResult.format`` (including the speech tool) save a
        valid ``.wav`` file.
        """
        payload = (text or "").strip()
        if not payload:
            raise ValueError("Missing 'text'")

        local_voice = self._local()
        voices = local_voice.piper_voices()
        if not voices:
            msg = (
                f"No Piper voice is installed in {local_voice.model_dir()}. "
                "Download one with: python -m piper.download_voices "
                f"{DEFAULT_VOICE} --download-dir {local_voice.model_dir()}"
            )
            self._last_error = msg
            raise local_voice.VoiceUnavailable(msg)

        chosen = (voice_id or "").strip()
        if chosen and chosen not in voices:
            if _KOKORO_VOICE_RE.match(chosen):
                # Legacy Kokoro ID from an old config.  Voice IDs are backend
                # specific; use this backend's default instead of erroring.
                chosen = ""
            else:
                msg = (
                    f"Piper voice {chosen!r} is not installed. Installed: "
                    + ", ".join(voices)
                    + f". Download it with: python -m piper.download_voices "
                    f"{chosen} --download-dir {local_voice.model_dir()}"
                )
                self._last_error = msg
                raise local_voice.VoiceUnavailable(msg)

        chosen = chosen or local_voice.default_piper_voice()
        from ultron.speech.voice_profile import VoiceSettings, wav_bytes

        settings = VoiceSettings(
            provider="piper",
            voice=chosen,
            speed=float(speed or 1.0),
            pitch=0.0,
            effects=0.0,
            reverb=0.0,
        ).normalized()
        samples, sample_rate = local_voice.synthesize(payload, settings)
        audio = wav_bytes(samples, sample_rate)
        self._last_error = ""
        return TTSResult(
            audio=audio,
            format="wav",
            duration_seconds=len(samples) / sample_rate if sample_rate else 0.0,
            voice_id=chosen,
            sample_rate=sample_rate,
            metadata={"backend": "piper", "local": True},
        )


__all__ = ["DEFAULT_VOICE", "PiperTTSBackend"]
