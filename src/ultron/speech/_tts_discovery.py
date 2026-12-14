"""Auto-discover available text-to-speech backends.

Local backends are always tried first.  Cloud backends are skipped unless the
user set ``ULTRON_ALLOW_CLOUD_TTS=1``; an explicitly selected cloud backend
without that opt-in raises ``CloudTTSDisabled`` instead of falling back.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from ultron.speech.cloud_policy import (
    CLOUD_BACKENDS,
    CloudTTSDisabled,
    cloud_tts_enabled,
    report_cloud_tts,
)

if TYPE_CHECKING:
    from ultron.core.config import UltronConfig

logger = logging.getLogger(__name__)

# Priority order: local first, then cloud.  The cloud entries are skipped when
# the opt-in is off.  Piper is the default local engine.
TTS_BACKEND_ORDER = ("piper", "kokoro", "openai_tts", "cartesia", "elevenlabs")

# Voice IDs are backend-specific and NOT portable.  An empty entry means the
# backend chooses an installed default (Piper does this).
BACKEND_DEFAULT_VOICE = {
    "piper": "",
    "kokoro": "bm_george",  # British male
    "openai_tts": "onyx",  # deepest OpenAI preset
    "cartesia": "",  # no safe static default; let Cartesia choose
    "elevenlabs": "JBFqnCBsd6RMkjVDRZzb",  # "George", British male
}

_BACKEND_ALIASES = {
    "openai": "openai_tts",
    "piper_tts": "piper",
    "edge_tts": "edge",
}


def normalize_backend_id(value: str) -> str:
    """Return the canonical backend id for a config/request value."""
    key = (value or "").strip().lower()
    return _BACKEND_ALIASES.get(key, key)


def default_voice_for(backend_id: str) -> str:
    """Return the fallback voice ID for *backend_id*, or an empty string."""
    return BACKEND_DEFAULT_VOICE.get(normalize_backend_id(backend_id), "")


def get_tts_backend(
    preferred: str = "",
    *,
    attempted: Optional[set[str]] = None,
) -> Optional[Any]:
    """Return the first healthy local TTS backend, preferring *preferred*.

    A configured cloud backend without ``ULTRON_ALLOW_CLOUD_TTS=1`` raises
    ``CloudTTSDisabled``.  Cloud backends are never a fallback in local-only
    mode.  ``attempted`` is mutated in place so a caller can skip a backend
    that already failed.
    """
    # Import triggers built-in backend registration only when voice output is
    # actually requested.
    import ultron.speech  # noqa: F401
    from ultron.core.registry import TTSRegistry

    wanted = normalize_backend_id(preferred)
    allowed = cloud_tts_enabled()
    if wanted in CLOUD_BACKENDS and not allowed:
        raise CloudTTSDisabled(wanted)

    seen = attempted if attempted is not None else set()
    for key in dict.fromkeys((wanted, *TTS_BACKEND_ORDER)):
        if not key or key in seen:
            continue
        if key in CLOUD_BACKENDS and not allowed:
            continue
        seen.add(key)
        if not TTSRegistry.contains(key):
            continue
        try:
            candidate = TTSRegistry.get(key)()
            if candidate.health():
                if key in CLOUD_BACKENDS:
                    report_cloud_tts(key)
                return candidate
        except Exception:
            logger.debug("TTS backend %s unavailable", key, exc_info=True)
            continue
    return None


def voice_preferences(config: "UltronConfig") -> tuple[str, str, float]:
    """Resolve ``(tts_backend, voice_id, speed)`` from *config*.

    The default is local Piper.  An old config that says ``kokoro`` still gets
    the local fallback; a cloud value is returned unchanged so the resolver can
    refuse it clearly when the opt-in is off.
    """
    speech = getattr(config, "speech", None)
    backend = normalize_backend_id(
        getattr(speech, "tts_backend", "piper") or "piper"
    )
    return (
        backend,
        getattr(speech, "voice_id", "") or "",
        float(getattr(speech, "voice_speed", 1.0)),
    )


__all__ = [
    "BACKEND_DEFAULT_VOICE",
    "TTS_BACKEND_ORDER",
    "default_voice_for",
    "get_tts_backend",
    "normalize_backend_id",
    "voice_preferences",
]
