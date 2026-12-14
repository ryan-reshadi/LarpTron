"""Single policy gate for cloud text-to-speech.

This install is local-first.  A cloud voice is allowed only when the user sets
``ULTRON_ALLOW_CLOUD_TTS=1`` and restarts the process.  Every cloud backend
calls this module before a network request, and the resolver refuses an
explicitly selected cloud backend when the opt-in is missing.

The default local backend is Piper; see ``speech/piper_tts.py``.
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

ENV_VAR = "ULTRON_ALLOW_CLOUD_TTS"

# Backend IDs that send text to a provider.  ``edge`` is the old direct Edge
# TTS path in ``ultron_voice``; it is not a registry backend.
CLOUD_BACKENDS = frozenset({"openai_tts", "cartesia", "elevenlabs", "edge"})

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_warned: set[str] = set()
_lock = threading.Lock()


def cloud_tts_enabled() -> bool:
    """Return True only for an explicit truthy opt-in."""
    return os.environ.get(ENV_VAR, "").strip().lower() in _TRUTHY


class CloudTTSDisabled(RuntimeError):
    """A cloud voice was selected, but the local-only opt-in is off."""

    def __init__(self, backend: str) -> None:
        self.backend = backend
        super().__init__(
            f"Cloud TTS backend '{backend}' is disabled. This install is "
            f"local-only. Set {ENV_VAR}=1 and restart to allow cloud voice, or "
            'set speech.tts_backend = "piper".'
        )


def require_cloud_tts(backend: str) -> None:
    """Raise a clear error before any cloud request when opt-in is off."""
    if not cloud_tts_enabled():
        raise CloudTTSDisabled(backend)


def report_cloud_tts(backend: str) -> None:
    """Log the opt-in status once per backend, without logging text or keys."""
    with _lock:
        if backend in _warned:
            return
        _warned.add(backend)
    logger.warning(
        "Cloud TTS enabled by %s; backend %r may send reply text to a third party.",
        ENV_VAR,
        backend,
    )


__all__ = [
    "CLOUD_BACKENDS",
    "CloudTTSDisabled",
    "ENV_VAR",
    "cloud_tts_enabled",
    "report_cloud_tts",
    "require_cloud_tts",
]
