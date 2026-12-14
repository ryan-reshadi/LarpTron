"""Voice in and out for the orchestrator.

Speech is local. Audio never leaves the machine: `faster-whisper` transcribes
here, the transcript enters the normal conversation pipeline, and an optional
local TTS backend reads a reply back. Both halves are optional and report
unavailability instead of pretending to work.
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
        self._tts_backend: Any = None
        self._stt_error = ""
        self._tts_error = ""

    # -- availability ---------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "stt": {
                "available": self._transcriber is not None
                or self._backend("stt") is not None,
                "backend": self._backend_name("stt"),
                "reason": self._stt_error,
                "local": True,
            },
            "tts": {
                "available": self._speaker is not None
                or self._backend("tts") is not None,
                "backend": self._backend_name("tts"),
                "reason": self._tts_error,
                "local": True,
            },
        }

    def _backend_name(self, kind: str) -> str:
        if kind == "stt":
            if self._transcriber is not None:
                return "injected"
            backend = self._backend("stt")
            return getattr(backend, "backend_id", "faster-whisper") if backend else ""
        if self._speaker is not None:
            return "injected"
        backend = self._backend("tts")
        return getattr(backend, "backend_id", "kokoro") if backend else ""

    def _backend(self, kind: str) -> Any:
        """Resolve one backend lazily; cache the error when it is missing."""
        if kind == "stt" and self._stt_backend is not None:
            return self._stt_backend
        if kind == "tts" and self._tts_backend is not None:
            return self._tts_backend
        try:
            if kind == "stt":
                from ultron.core.config import load_config
                from ultron.speech._discovery import get_speech_backend

                backend = get_speech_backend(load_config())
                self._stt_backend = backend
                if backend is None:
                    self._stt_error = (
                        "no local speech-to-text backend is available; install "
                        "faster-whisper"
                    )
                return backend
            from ultron.core.config import load_config
            from ultron.speech._tts_discovery import get_tts_backend

            backend = get_tts_backend()
            self._tts_backend = backend
            if backend is None:
                self._tts_error = (
                    "no local text-to-speech backend is available; install piper "
                    "or kokoro"
                )
            return backend
        except Exception as exc:  # noqa: BLE001 - availability must never raise
            if kind == "stt":
                self._stt_error = f"speech-to-text is unavailable: {exc}"
            else:
                self._tts_error = f"text-to-speech is unavailable: {exc}"
            return None

    # -- speech to text -------------------------------------------------
    def transcribe(self, audio: bytes, *, format: str = "wav") -> dict[str, Any]:
        """Transcribe local audio bytes. Raw audio is never persisted."""
        if not audio:
            raise SpeechUnavailable("the recording is empty")
        if self._transcriber is not None:
            result = self._transcriber(audio, format)
        else:
            backend = self._backend("stt")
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
            "backend": self._backend_name("stt"),
        }

    # -- text to speech -------------------------------------------------
    def speak(self, text: str, *, voice_id: str = "") -> dict[str, Any]:
        """Synthesize a local audio file for one reply."""
        if not text.strip():
            raise SpeechUnavailable("there is no text to speak")
        if self._speaker is not None:
            return self._speaker(text, voice_id)
        backend = self._backend("tts")
        if backend is None:
            raise SpeechUnavailable(self._tts_error or "text-to-speech is unavailable")
        try:
            result = backend.synthesize(text[:4000], voice_id=voice_id)
        except Exception as exc:  # noqa: BLE001 - report the reason
            raise SpeechUnavailable(f"synthesis failed: {exc}") from exc
        audio = getattr(result, "audio", b"")
        if not audio:
            raise SpeechUnavailable("the speech backend returned no audio")
        suffix = str(getattr(result, "format", "mp3") or "mp3")
        handle = tempfile.NamedTemporaryFile(
            prefix="ultron-speech-", suffix=f".{suffix}", delete=False
        )
        try:
            handle.write(audio)
        finally:
            handle.close()
        return {
            "path": str(Path(handle.name)),
            "format": suffix,
            "backend": self._backend_name("tts"),
            "duration_seconds": float(getattr(result, "duration_seconds", 0.0) or 0.0),
        }


__all__ = ["SpeechIO", "SpeechUnavailable"]
