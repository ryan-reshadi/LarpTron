"""Voice in and out for the orchestrator.

Speech is local. Audio and reply text never leave the machine:
`faster-whisper` transcribes here, the transcript enters the normal
conversation pipeline, and Piper or Kokoro reads a reply back. Cloud speech
providers are refused even when a cloud API key or old opt-in is present. Both
halves are optional and report unavailability instead of pretending to work.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Callable

from ultron.orchestrator.models import OrchestratorError

Transcriber = Callable[[bytes, str], dict[str, Any]]
Speaker = Callable[[str, str], dict[str, Any]]


class SpeechUnavailable(OrchestratorError):
    """The requested speech direction cannot run on this machine."""


class SpeechIO:
    """Local speech-to-text and text-to-speech with honest availability."""

    def __init__(
        self,
        *,
        transcriber: Transcriber | None = None,
        speaker: Speaker | None = None,
        config: Any = None,
    ) -> None:
        self._transcriber = transcriber
        self._speaker = speaker
        self._config = config
        self._stt_backend: Any = None
        self._stt_checked = False
        self._tts_checked = False
        self._tts_provider = ""
        self._stt_error = ""
        self._tts_error = ""

    # -- availability ---------------------------------------------------
    def status(self) -> dict[str, Any]:
        stt_backend = None if self._transcriber is not None else self._local_stt()
        self._local_tts()
        return {
            "stt": {
                "available": self._transcriber is not None or stt_backend is not None,
                "backend": self._stt_backend_name(stt_backend),
                "reason": self._stt_error,
                "local": True,
            },
            "tts": {
                "available": self._speaker is not None or bool(self._tts_provider),
                "backend": self._tts_backend_name(),
                "reason": self._tts_error,
                "local": True,
            },
        }

    def _stt_backend_name(self, backend: Any = None) -> str:
        if self._transcriber is not None:
            return "injected"
        backend = backend if backend is not None else self._stt_backend
        if backend is None:
            return ""
        return str(getattr(backend, "backend_id", "") or "faster-whisper")

    def _tts_backend_name(self) -> str:
        if self._speaker is not None:
            return "injected"
        return self._tts_provider

    def _local_stt(self) -> Any:
        """Resolve the local faster-whisper backend only; never cloud STT."""
        if self._stt_checked:
            return self._stt_backend
        self._stt_checked = True
        try:
            from ultron.core.config import load_config

            config = load_config()
            speech_cfg = getattr(config, "speech", None)
            requested = str(getattr(speech_cfg, "backend", "auto") or "auto").lower()
            if requested not in {
                "auto",
                "faster-whisper",
                "faster_whisper",
                "whisper",
            }:
                self._stt_error = (
                    f"speech-to-text backend {requested!r} is disabled; only "
                    "local faster-whisper is allowed"
                )
                return None
            import ultron.speech.faster_whisper  # noqa: F401 - registers backend
            from ultron.core.registry import SpeechRegistry

            if not SpeechRegistry.contains("faster-whisper"):
                self._stt_error = (
                    "no local speech-to-text backend is available; install "
                    "faster-whisper"
                )
                return None
            backend_cls = SpeechRegistry.get("faster-whisper")
            backend = backend_cls(
                model_size=getattr(speech_cfg, "model", "base"),
                device=getattr(speech_cfg, "device", "auto"),
                compute_type=getattr(speech_cfg, "compute_type", "float16"),
            )
            if not backend.health():
                reason = ""
                if hasattr(backend, "last_error"):
                    reason = str(backend.last_error() or "")
                self._stt_error = (
                    "local faster-whisper is unavailable"
                    + (f": {reason}" if reason else "; install faster-whisper")
                )
                return None
            self._stt_backend = backend
            self._stt_error = ""
            return backend
        except Exception as exc:  # noqa: BLE001 - availability must never raise
            self._stt_error = f"speech-to-text is unavailable: {exc}"
            return None

    def _local_tts(self) -> str:
        """Resolve an installed local Piper/Kokoro provider, never cloud TTS."""
        if self._tts_checked:
            return self._tts_provider
        self._tts_checked = True
        try:
            from ultron.speech import local_voice

            info = local_voice.voice_info()
            providers = {
                str(entry.get("id")): entry
                for entry in info.get("providers", [])
                if isinstance(entry, dict)
            }
            preferred = str(
                (info.get("default") or {}).get("provider")
                or local_voice.DEFAULT_PROVIDER
            )
            if providers.get(preferred, {}).get("available"):
                self._tts_provider = preferred
            else:
                self._tts_provider = next(
                    (
                        provider_id
                        for provider_id, entry in providers.items()
                        if entry.get("available")
                    ),
                    "",
                )
            if self._tts_provider:
                self._tts_error = ""
            else:
                reason = str(
                    providers.get(preferred, {}).get("reason") or ""
                ).strip()
                self._tts_error = reason or (
                    "no local text-to-speech backend is available; install "
                    "piper or kokoro"
                )
        except Exception as exc:  # noqa: BLE001 - availability must never raise
            self._tts_provider = ""
            self._tts_error = f"text-to-speech is unavailable: {exc}"
        return self._tts_provider

    # -- speech to text -------------------------------------------------
    def transcribe(self, audio: bytes, *, format: str = "wav") -> dict[str, Any]:
        """Transcribe local audio bytes. Raw audio is never persisted."""
        if not audio:
            raise SpeechUnavailable("the recording is empty")
        if self._transcriber is not None:
            result = self._transcriber(audio, format)
        else:
            backend = self._local_stt()
            if backend is None:
                raise SpeechUnavailable(
                    self._stt_error or "speech-to-text is unavailable"
                )
            try:
                result = backend.transcribe(audio, format=format)
            except Exception as exc:  # noqa: BLE001 - report, do not leak audio
                raise SpeechUnavailable(f"transcription failed: {exc}") from exc
            if not isinstance(result, dict):
                result = {
                    "text": getattr(result, "text", ""),
                    "language": getattr(result, "language", ""),
                    "duration_seconds": getattr(result, "duration_seconds", 0.0),
                }
        text = str(result.get("text") or "").strip()
        if not text:
            raise SpeechUnavailable("the recording contained no recognizable speech")
        return {
            "text": text[:32000],
            "language": str(result.get("language") or ""),
            "duration_seconds": float(result.get("duration_seconds") or 0.0),
            "backend": self._stt_backend_name(),
        }

    # -- text to speech -------------------------------------------------
    def speak(self, text: str, *, voice_id: str = "") -> dict[str, Any]:
        """Synthesize a local audio file for one reply."""
        if not text.strip():
            raise SpeechUnavailable("there is no text to speak")
        if self._speaker is not None:
            return self._speaker(text, voice_id)
        provider = self._local_tts()
        if not provider:
            raise SpeechUnavailable(
                self._tts_error or "text-to-speech is unavailable"
            )
        try:
            from ultron.speech import local_voice
            from ultron.speech.voice_profile import wav_bytes

            payload = text[:4000]
            settings = local_voice.settings_from_request(
                provider=provider,
                voice=voice_id or None,
            )
            audio, sr = local_voice.synthesize(payload, settings)
            data = wav_bytes(audio, sr)
        except Exception as exc:  # noqa: BLE001 - report the reason
            raise SpeechUnavailable(f"synthesis failed: {exc}") from exc
        if not data:
            raise SpeechUnavailable("the speech backend returned no audio")
        handle = tempfile.NamedTemporaryFile(
            prefix="ultron-speech-", suffix=".wav", delete=False
        )
        try:
            handle.write(data)
        finally:
            handle.close()
        return {
            "path": str(Path(handle.name)),
            "format": "wav",
            "backend": provider,
            "duration_seconds": float(len(audio) / sr) if sr else 0.0,
        }


__all__ = ["SpeechIO", "SpeechUnavailable"]
